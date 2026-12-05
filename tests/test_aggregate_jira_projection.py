"""One real pinned SDK transition with signed permit/ACK fixtures; no live Jira."""

import copy
import json
import unittest
from unittest.mock import patch

import test_aggregate_jira_http as base
import test_jira_projection_apply as legacy

from collegium_pipeline import aggregate_recovery
from collegium_pipeline.domain import AdmissionHeld, PolicyError, Task, digest
from collegium_pipeline.jira_projection import preview
from collegium_pipeline.jira_projection_apply import (
    apply,
    completed,
    intents,
    not_started,
    pending,
    reconcile,
)
from collegium_pipeline.recovery import reconcile_broker
from scripts.aggregate import jira_projection, jira_receipts, writes


class JiraProjectionTests(unittest.TestCase):
    fixture = base.JiraHttpTests.fixture
    permit = base.JiraHttpTests.permit
    setup_flow = base.JiraHttpTests.setup_flow
    setup_broker = base.JiraHttpTests.setup_broker
    prepared = base.JiraHttpTests.prepared

    def scenario(self, *, write_retirement=True):
        jira = legacy.Jira()
        task = Task("jira", "123", "org/repo", "Example", "<p>Requirement</p>")
        setup = self.setup_broker

        def capture(*args, **kwargs):
            value = setup(*args, **kwargs)
            self.source_fixture = value[0]
            return value

        with patch.object(self, "setup_broker", side_effect=capture):
            journal, root, _, context, _, _, sdk, requests = self.prepared(
                task=task,
                prepare_write=False,
                write_retirement=write_retirement,
                write_handler=lambda args: jira.call("executeWrite", **args),
            )
        self.journal, self.root, self.context, self.jira, self.sdk, self.requests = (
            journal,
            root,
            context,
            jira,
            sdk,
            requests,
        )
        self.run = {"run_id": root, "state": "queued", "head": None}
        self.policy = {
            "schema_version": "jira-projection/v1",
            "cloud_id": "11111111-1111-1111-1111-111111111111",
            "repository": "org/repo",
            "projects": {
                "1": {
                    "queued": {"from_status_ids": ["10"], "status_id": "20", "transition_id": "31"}
                }
            },
        }
        self.permission = {
            "schema_version": "jira-projection-write/v1",
            "enabled": True,
            "issue_ids": ["123"],
        }
        self.plan = preview(task, self.run, self.policy, jira.issue)
        self.key = digest(self.plan)
        journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS deliveries "
            "(run_id TEXT PRIMARY KEY, document TEXT NOT NULL)"
        )
        journal.connection.execute(
            "INSERT INTO deliveries VALUES(?,?)", (root, json.dumps(self.run))
        )
        self.enterContext(patch.dict("sys.modules", {"lap_mcp": sdk}))

    def call(self):
        return apply(self.journal, self.run, self.policy, self.permission, self.key, self.jira)

    def finish(self):
        for _ in range(32):
            try:
                return self.call()
            except AdmissionHeld:
                continue
        self.fail("No settled original projection")

    def test_one_transition_then_settlement_and_repeat_observes(self):
        self.scenario()
        result = self.finish()
        self.assertEqual(result["status"], "projected")
        self.assertEqual(result["attribution"], "original_response_and_readback")
        self.assertEqual(len(self.jira.posts), 1)
        self.assertEqual(sum(r["method"] == "tools/call" for r in self.requests), 1)
        self.assertEqual(
            sum(e["kind"] == "aggregate_permit_consumed" for e in self.journal.events(self.root)), 1
        )
        self.assertEqual(
            sum(
                k.startswith("write-settle:")
                for k in writes.documents(self.context.flow, self.root)
            ),
            1,
        )
        self.assertEqual(pending(self.journal), [])
        self.assertEqual(self.call()["status"], "already_projected")
        self.assertEqual(len(self.jira.posts), 1)

    def test_warm_projection_completion_keeps_its_typed_operation_after_checkpoint_cut(self):
        self.check_warm_projection_completion()

    def test_warm_projection_done_marker_survives_the_cut_before_its_checkpoint(self):
        self.check_warm_projection_completion(completion=True)

    def check_warm_projection_completion(self, *, completion=False):
        from scripts.aggregate import bindings

        self.scenario()
        record = self.journal.record
        captured = {}

        def cut_after_done(root, kind, data):
            if kind == ("jira_projection_done" if completion else "broker_done"):
                captured["data"] = self.journal.connection.serialize()
                captured["actual"] = {
                    "events": {
                        "last_sequence": self.journal.connection.execute(
                            "SELECT MAX(sequence) FROM events"
                        ).fetchone()[0]
                    },
                    "journal": bindings._client_journal_witness(self.journal),
                }
                if completion:
                    import base64

                    captured["checkpoint"], captured["value"] = (
                        self.source_fixture.source_checkpoints.get()
                    )
                    captured["data"] = base64.b64decode(captured["value"]["journal"])
                    captured["actual"] = bindings._source_journal_custody(
                        captured["data"],
                        self.context.client.policy,
                        self.context.client.binding["authority"]["project_id"],
                    )
                record(root, kind, data)
                raise OSError("cut after projection broker_done")
            return record(root, kind, data)

        with patch.object(self.journal, "record", side_effect=cut_after_done):
            with self.assertRaisesRegex(OSError, "cut after projection"):
                self.finish()
        before = tuple(self.journal.connection.iterdump())
        with patch.object(self.sdk, "connection", return_value=self.jira):
            if completion:
                import tempfile
                from pathlib import Path

                from collegium_pipeline.store import Journal

                with tempfile.TemporaryDirectory() as empty:
                    path = Path(empty) / "snapshot.sqlite3"
                    path.write_bytes(captured["data"])
                    frozen = Journal(path)
                    try:
                        cold = aggregate_recovery._snapshot_observations(
                            self.context.config,
                            frozen,
                            self.context.http,
                            None,
                            captured["actual"]["events"]["last_sequence"],
                            self.context.key,
                            Path(empty) / "artifacts",
                        )
                    finally:
                        frozen.close()
                self.assertEqual(cold, ([], [], set(), {}))
                observed = aggregate_recovery._snapshot_observations(
                    self.context.config,
                    self.journal,
                    self.context.http,
                    None,
                    captured["actual"]["events"]["last_sequence"],
                    self.context.key,
                    self.context.artifacts,
                )
                proof = observed[1]
            else:
                proof = aggregate_recovery._completed_broker_observations(
                    self.context.config,
                    self.journal,
                    self.context.http,
                    None,
                    self.context.key,
                    self.context.artifacts,
                )
        with patch.object(self.sdk, "connection", return_value=self.jira):
            original_identity = aggregate_recovery._observation_digest({"broker": proof})
            self.jira.issue["fields"]["updated"] = "2026-12-01T10:02:00Z"
            repeated_proof = aggregate_recovery._completed_broker_observations(
                self.context.config,
                self.journal,
                self.context.http,
                None,
                self.context.key,
                self.context.artifacts,
            )
            self.assertEqual(
                original_identity,
                aggregate_recovery._observation_digest({"broker": repeated_proof}),
            )
        for _ in range(2):
            self.assertEqual(
                aggregate_recovery._memory_matches(
                    self.journal,
                    captured["data"],
                    captured["actual"],
                    captured.get("checkpoint", "c" * 64),
                    captured.get(
                        "value",
                        {
                            "operation": {"kind": "tick", "run_id": self.root},
                            "identity": self.context.flow.client.writer,
                        },
                    ),
                    [],
                    brokers=proof,
                ),
                [],
            )
        self.assertEqual(tuple(self.journal.connection.iterdump()), before)
        self.assertEqual(len(self.jira.posts), 1)
        from collegium_pipeline.store import Journal

        isolated = Journal(":memory:")
        self.addCleanup(isolated.close)
        self.journal.connection.backup(isolated.connection)
        done = next(
            e
            for e in isolated.events(self.root)
            if e["kind"] == ("jira_projection_done" if completion else "broker_done")
        )
        isolated.connection.execute(
            "UPDATE events SET data=? WHERE sequence=?",
            (
                json.dumps(
                    {
                        **done["data"],
                        **({"attribution": "forged"} if completion else {"operation": "branch"}),
                    }
                ),
                done["sequence"],
            ),
        )
        with self.assertRaisesRegex(PolicyError, "local state differs"):
            aggregate_recovery._memory_matches(
                isolated,
                captured["data"],
                captured["actual"],
                captured.get("checkpoint", "c" * 64),
                captured.get(
                    "value",
                    {
                        "operation": {"kind": "tick", "run_id": self.root},
                        "identity": self.context.flow.client.writer,
                    },
                ),
                [],
                brokers=proof,
            )

        if completion:
            self.assertEqual(self.call()["status"], "already_projected")
            self.assertEqual(len(self.jira.posts), 1)
            self.assertEqual(sum(r["method"] == "tools/call" for r in self.requests), 1)

    def test_completed_projection_observation_identity_survives_unrelated_jira_edits(self):
        self.scenario()
        self.finish()
        before = tuple(self.journal.connection.iterdump())

        def observation():
            proofs = aggregate_recovery._completed_broker_observations(
                self.context.config,
                self.journal,
                self.context.http,
                None,
                self.context.key,
                self.context.artifacts,
            )
            return aggregate_recovery._with_completed_observations(None, proofs)

        with patch.object(self.sdk, "connection", return_value=self.jira):
            original = observation()
            self.jira.issue["fields"]["updated"] = "2026-12-01T10:02:00Z"
            repeated = observation()
            identity = aggregate_recovery._observation_digest(original)
            self.assertEqual(identity, aggregate_recovery._observation_digest(repeated))
            evidence = repeated["broker"][0]["evidence"]
            self.assertEqual(evidence["current"]["updated"], self.jira.issue["fields"]["updated"])
            self.jira.issue["fields"]["status"]["id"] = "30"
            self.jira.issue["fields"]["updated"] = "2026-12-01T10:03:00Z"
            changed_status = observation()
            self.assertEqual(identity, aggregate_recovery._observation_digest(changed_status))
            self.assertEqual(changed_status["broker"][0]["evidence"]["current"]["status_id"], "30")
        self.assertEqual(tuple(self.journal.connection.iterdump()), before)
        self.assertEqual(len(self.jira.posts), 1)

    def test_completed_projection_remains_proven_after_a_later_status_change(self):
        self.scenario()
        self.finish()
        self.jira.issue["fields"]["status"]["id"] = "30"
        self.jira.issue["fields"]["updated"] = "2026-12-01T10:02:00Z"
        before = copy.deepcopy(self.journal.events(self.root))
        with patch.object(self.sdk, "connection", return_value=self.jira):
            for _ in range(2):
                proofs = aggregate_recovery._completed_broker_observations(
                    self.context.config,
                    self.journal,
                    self.context.http,
                    None,
                    self.context.key,
                    self.context.artifacts,
                )
                self.assertEqual(len(proofs), 1)
                proof = proofs[0]["evidence"]
                self.assertEqual(proof["status"], "historically_projected")
                self.assertEqual(proof["observed"]["status_id"], "20")
                self.assertEqual(proof["current"]["status_id"], "30")
        self.assertEqual(self.journal.events(self.root), before)
        self.assertEqual(len(self.jira.posts), 1)
        self.assertEqual(sum(r["method"] == "tools/call" for r in self.requests), 1)

    def test_later_status_without_original_completion_remains_held(self):
        self.scenario()
        record = self.journal.record

        def stop_before_completion(root, kind, data):
            if kind == "jira_projection_done":
                raise OSError("cut before original positive readback record")
            return record(root, kind, data)

        with patch.object(self.journal, "record", side_effect=stop_before_completion):
            with self.assertRaisesRegex(OSError, "cut before"):
                self.finish()
        self.assertFalse(completed(self.journal, intents(self.journal, self.root)[0]))
        self.jira.issue["fields"]["status"]["id"] = "30"
        self.jira.issue["fields"]["updated"] = "2026-12-01T10:02:00Z"
        before = copy.deepcopy(self.journal.events(self.root))
        with (
            patch.object(self.sdk, "connection", return_value=self.jira),
            self.assertRaisesRegex(PolicyError, "External reconciliation remains unresolved"),
        ):
            aggregate_recovery._completed_broker_observations(
                self.context.config,
                self.journal,
                self.context.http,
                None,
                self.context.key,
                self.context.artifacts,
            )
        self.assertEqual(self.journal.events(self.root), before)
        self.assertEqual(len(self.jira.posts), 1)

    def interrupt_after_reply(self):
        original = jira_receipts.verify
        with patch.object(
            jira_receipts,
            "verify",
            side_effect=RuntimeError("fixture interrupted after response checkpoint"),
        ):
            with self.assertRaises(RuntimeError):
                for _ in range(32):
                    try:
                        self.call()
                    except AdmissionHeld:
                        continue
        self.assertEqual(len(self.jira.posts), 1)
        self.assertFalse(any(e["kind"] == "broker_done" for e in self.journal.events(self.root)))
        return original

    def test_original_reply_reconciles_without_controller_then_resumes_once(self):
        self.scenario()
        self.interrupt_after_reply()
        operation = intents(self.journal, self.root)[0]
        self.assertFalse(not_started(self.journal, operation))
        doc = jira_projection.documents(self.journal, self.root, operation["key"])[0]
        target = jira_projection.Projection(self.context.config, self.journal, doc, self.jira)
        semantic = target.operation()
        self.journal.aggregate_native_controller = None
        before = copy.deepcopy(self.journal.events(self.root))
        with patch.object(self.sdk, "connection", return_value=self.jira):
            for _ in range(2):
                self.assertEqual(
                    reconcile_broker(self.context.config, self.journal, None, semantic)["status"],
                    "projected",
                )
                self.assertEqual(
                    reconcile(self.journal, operation, self.jira, config=self.context.config)[
                        "status"
                    ],
                    "projected",
                )
        self.assertEqual(self.journal.events(self.root), before)
        self.journal.aggregate_native_controller = self.context
        self.finish()
        self.assertEqual(len(self.jira.posts), 1)

    def test_target_status_without_original_response_is_not_causal_completion(self):
        self.scenario()
        self.interrupt_after_reply()
        # Synthetic restored checkpoint cut, not a live journal repair.
        self.journal.connection.execute(
            "DELETE FROM events WHERE run_id=? AND kind='jira_http_reply'", (self.root,)
        )
        operation = intents(self.journal, self.root)[0]
        result = reconcile(self.journal, operation, self.jira, config=self.context.config)
        self.assertEqual(result["status"], "reconciling")
        self.assertEqual(result["attribution"], "unproven")
        self.assertEqual(result["reconciliation_writes"], 0)
        for _ in range(2):
            with self.assertRaisesRegex(AdmissionHeld, "original_response"):
                self.call()
        self.assertEqual(completed(self.journal, operation), [])
        self.assertEqual(len(self.jira.posts), 1)


class LegacyProjectionTailTests(unittest.TestCase):
    def test_completed_legacy_projection_tail_matches_source_without_repeating_transition(self):
        self.check_legacy_projection_tail()

    def test_later_unrelated_jira_edit_does_not_strand_legacy_projection(self):
        self.check_legacy_projection_tail(later_edit=True)

    def check_legacy_projection_tail(self, *, later_edit=False):
        import base64
        from dataclasses import asdict
        from types import SimpleNamespace

        import test_aggregate_consumed_cutover as cutover

        from collegium_pipeline.config import config_digest
        from collegium_pipeline.recovery import WriteAhead
        from collegium_pipeline.store import Journal
        from scripts.aggregate import bindings

        fixture = cutover.ConsumedGithubCutoverTests()
        self.addCleanup(fixture.doCleanups)
        f, _ = fixture.github_scenario()
        writer = cutover.ConsumedWorkerCutoverTests.recovery_start(fixture, f)
        profile = copy.deepcopy(f.context.config)
        del profile["aggregate_admission"]
        f.profiles[config_digest(profile)] = profile
        journal = Journal(f.state / "journal.sqlite3")
        self.addCleanup(journal.close)
        jira = legacy.Jira()
        jira.issue["id"] = "987"
        task = Task("jira", "987", profile["repository"], "Example", "<p>Requirement</p>")
        root = journal.admit(task, config_digest(profile))
        run = {"run_id": root, "state": "queued", "head": None}
        f.source_runs[writer["run_id"]]["item"]["event"]["data"] = {
            "action": "ticket",
            "operation": "start",
            "task": asdict(task),
        }
        journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS deliveries (run_id TEXT PRIMARY KEY,document TEXT NOT NULL)"
        )
        journal.connection.execute("INSERT INTO deliveries VALUES(?,?)", (root, json.dumps(run)))
        journal.before_effect = WriteAhead(
            profile, journal, f.state / "artifacts", f.checkpoints, writer, profiles=f.profiles
        ).save
        policy = {
            "schema_version": "jira-projection/v1",
            "repository": profile["repository"],
            "cloud_id": "11111111-1111-1111-1111-111111111111",
            "projects": {
                "1": {
                    "queued": {"from_status_ids": ["10"], "status_id": "20", "transition_id": "31"}
                }
            },
        }
        permission = {
            "schema_version": "jira-projection-write/v1",
            "enabled": True,
            "issue_ids": ["987"],
        }
        plan = preview(task, run, policy, jira.issue)
        self.assertEqual(
            apply(journal, run, policy, permission, digest(plan), jira)["status"], "projected"
        )
        if later_edit:
            jira.issue["fields"]["updated"] = "2026-12-01T10:02:00Z"
        checkpoint, value = f.checkpoints.get()
        data = base64.b64decode(value["journal"])
        actual = bindings._source_journal_custody(
            data, f.context.client.policy, f.context.client.binding["authority"]["project_id"]
        )
        before, jobs = tuple(journal.connection.iterdump()), f.sdk_owner.native_broker.submissions

        def connect(name):
            self.assertEqual(name, "atlassian-rovo")
            return jira

        def compare(selected):
            helpers, contexts = aggregate_recovery._read_helper_tails(
                f.context.config,
                selected,
                f.http,
                f.profiles,
                actual["events"]["last_sequence"],
                f.checkpoints.key,
                f.state / "artifacts",
            )
            return aggregate_recovery._memory_matches(
                selected,
                data,
                actual,
                checkpoint,
                value,
                [],
                read_helpers=helpers,
                contexts=contexts,
            )

        with patch.dict("sys.modules", {"lap_mcp": SimpleNamespace(connection=connect)}):
            for _ in range(2):
                self.assertEqual(compare(journal), [])
                self.assertEqual(tuple(journal.connection.iterdump()), before)
                self.assertEqual(len(jira.posts), 1)
            forged = Journal(":memory:")
            self.addCleanup(forged.close)
            journal.connection.backup(forged.connection)
            event = next(e for e in journal.events(root) if e["kind"] == "jira_projection_done")
            item = copy.deepcopy(event["data"])
            item["observed"]["updated"] = "forged"
            forged.connection.execute(
                "UPDATE events SET data=? WHERE sequence=?", (json.dumps(item), event["sequence"])
            )
            with self.assertRaises(PolicyError):
                compare(forged)
            jira.issue["fields"]["status"]["id"] = "99"
            with self.assertRaises(PolicyError):
                compare(journal)
            jira.issue["fields"]["status"]["id"] = "20"
            self.assertEqual(tuple(journal.connection.iterdump()), before)
            self.assertEqual(f.checkpoints.get(), (checkpoint, value))
            self.assertEqual(f.sdk_owner.native_broker.submissions, jobs)
            self.assertEqual(len(jira.posts), 1)
            native = f.source_runs[writer["run_id"]]
            native["status"] = "failed"
            native["attempts"][0].update(status="failed", ended_at=180)
            f.journal = journal
            current = cutover.ConsumedWorkerCutoverTests.recovery_start(fixture, f, "d")

            def recover():
                return aggregate_recovery.reconcile_if_migrated(
                    f.context.config,
                    f.state,
                    f.http,
                    f.checkpoints.key,
                    f.checkpoints,
                    f.checkpoints.get(),
                    profiles=f.profiles,
                    current_identity=current,
                )

            self.assertEqual(recover()["mode"], "migration_ancestors_reconciled")
            head = f.checkpoints.get()
            self.assertTrue(recover()["duplicate"])
            self.assertEqual(f.checkpoints.get(), head)
            self.assertEqual(len(jira.posts), 1)

"""Mixed frozen profiles, actual native broker transport and signed checkpoints."""

import base64
import copy
import json
import unittest
from contextlib import contextmanager
from dataclasses import asdict
from unittest.mock import patch

import test_aggregate_consumed_cutover as cutover

from collegium_pipeline import aggregate_recovery, cloud_hooks
from collegium_pipeline.aggregate_recovery import _completed_broker_observations
from collegium_pipeline.broker import PRBroker
from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import PolicyError, Task, digest
from collegium_pipeline.native_broker import MARKER, NativeGithubApp, mutation_request
from collegium_pipeline.recovery import WriteAhead
from collegium_pipeline.store import Journal


class MixedLegacyRecoveryTests(unittest.TestCase):
    def check_completed_legacy_action(
        self, *, commit=False, through_legacy=False, pending=False, queue_only=False
    ):
        fixture = cutover.ConsumedGithubCutoverTests()
        self.addCleanup(fixture.doCleanups)
        f, claims = fixture.github_scenario()
        writer = cutover.ConsumedWorkerCutoverTests.recovery_start(fixture, f)
        profile = copy.deepcopy(f.context.config)
        del profile["aggregate_admission"]
        f.profiles[config_digest(profile)] = profile
        journal = Journal(f.state / "journal.sqlite3")
        self.addCleanup(journal.close)
        task = Task("text", "legacy-branch", profile["repository"], "Legacy", "Preserve branch")
        root = journal.admit(task, config_digest(profile))
        f.source_runs[writer["run_id"]]["item"]["event"]["data"] = {
            "action": "ticket",
            "operation": "start",
            "task": asdict(task),
        }
        journal.before_effect = WriteAhead(
            profile, journal, f.state / "artifacts", f.checkpoints, writer, profiles=f.profiles
        ).save
        client = NativeGithubApp(profile, f.http, journal, root)
        broker = PRBroker(profile, journal, client)
        payload = {"ref": "refs/heads/collegium/" + root, "sha": "a" * 40}
        expected = {"branch": "collegium/" + root, "head": "a" * 40}
        kind, action_key = "branch", "branch"
        if commit:
            kind, action_key = "commit", "commit:0"
            changes = {"tests/legacy.py": "value = 1\n", "tests/removed.py": None}
            payload = {
                "branch": {
                    "repositoryNameWithOwner": profile["repository"],
                    "branchName": "collegium/" + root,
                },
                "expectedHeadOid": "a" * 40,
                "message": {"headline": "Legacy service", "body": "Original candidate"},
                "fileChanges": {
                    "additions": [
                        {
                            "path": "tests/legacy.py",
                            "contents": base64.b64encode(
                                changes["tests/legacy.py"].encode()
                            ).decode(),
                        }
                    ],
                    "deletions": [{"path": "tests/removed.py"}],
                },
            }
            expected = {"head": "b" * 40, "parent": "a" * 40, "changes_digest": digest(changes)}
        native = f.sdk_owner.native_broker
        request = mutation_request(profile["repository"], kind, payload)
        queue = {}
        if queue_only:
            path = "/api/automations/" + profile["native_broker"]["automation_id"]
            previous_http = f.http.request.side_effect

            def queued_http(method, url, *args, **kwargs):
                if method == "GET" and url == path + "/runs?limit=100":
                    return {"runs": [{"id": queue["run"], "item_id": queue["item"]}]}, {}
                row, headers = previous_http(method, url, *args, **kwargs)
                if (
                    method == "POST"
                    and url == path + "/run"
                    and native.requests[row["run"]["id"]]["method"] != "GET"
                ):
                    queue.update(run=row["run"]["id"], item="itm_1796253264547000001_abcdefabcdef")
                    return {"run": None, "item": {"id": queue["item"]}}, headers
                if method == "GET" and url == path + "/runs/" + queue.get("run", "absent"):
                    row["item_id"] = row["item"]["id"] = queue["item"]
                return row, headers

            f.http.request.side_effect = queued_http
        record = journal.record

        def cut(rid, kind, value):
            if pending and rid == root and kind == "broker_done":
                raise RuntimeError("cut legacy before broker_done")
            return record(rid, kind, value)

        def perform():
            return broker.action(
                root,
                action_key,
                kind,
                payload,
                lambda: expected if request in native.requests.values() else None,
            )

        if pending:
            if queue_only:
                with patch.object(
                    client.http,
                    "assigned_run",
                    side_effect=RuntimeError("cut legacy before broker_done"),
                ):
                    with self.assertRaisesRegex(RuntimeError, "legacy before broker_done"):
                        perform()
                self.assertFalse(
                    any(
                        e["kind"] == "broker_rpc_started" and e["data"].get("mutation") is True
                        for e in journal.events(root)
                    )
                )
            else:
                with patch.object(journal, "record", side_effect=cut):
                    with self.assertRaisesRegex(RuntimeError, "legacy before broker_done"):
                        perform()
            self.assertFalse(any(e["kind"] == "broker_done" for e in journal.events(root)))
        else:
            self.assertEqual(perform(), expected)
        before = tuple(journal.connection.iterdump())
        submissions, mutations = native.submissions, native.mutations
        original = f.http.request.side_effect
        path = "/api/automations/" + profile["native_broker"]["automation_id"]

        def metadata(method, url, *args, **kwargs):
            if method == "GET" and url == path + "/code?version=1":
                return copy.deepcopy(native.code), {}
            return original(method, url, *args, **kwargs)

        @contextmanager
        def platform_effect(effect):
            previous = f.http.request.side_effect
            f.http.request.side_effect = effect
            try:
                yield
            finally:
                f.http.request.side_effect = previous

        if pending:
            from scripts.aggregate import bindings

            checkpoint, value = f.checkpoints.get()
            data = base64.b64decode(value["journal"])
            actual = bindings._source_journal_custody(
                data, f.context.client.policy, f.context.client.binding["authority"]["project_id"]
            )
            with platform_effect(metadata):
                proofs = _completed_broker_observations(
                    f.context.config,
                    journal,
                    f.http,
                    f.profiles,
                    f.checkpoints.key,
                    f.state / "artifacts",
                )
                for _ in range(2):
                    helpers, contexts = aggregate_recovery._read_helper_tails(
                        f.context.config,
                        journal,
                        f.http,
                        f.profiles,
                        actual["events"]["last_sequence"],
                        f.checkpoints.key,
                        f.state / "artifacts",
                        proofs,
                    )
                    self.assertEqual(
                        aggregate_recovery._memory_matches(
                            journal,
                            data,
                            actual,
                            checkpoint,
                            value,
                            [],
                            brokers=proofs,
                            read_helpers=helpers,
                            contexts=contexts,
                        ),
                        [],
                    )
                self.assertEqual(tuple(journal.connection.iterdump()), before)
                self.assertEqual((native.submissions, native.mutations), (submissions, mutations))
                forged = Journal(":memory:")
                self.addCleanup(forged.close)
                journal.connection.backup(forged.connection)
                intent = next(e for e in forged.events(root) if e["kind"] == "broker_rpc_intent")
                forged.connection.execute(
                    "UPDATE events SET data=? WHERE sequence=?",
                    (json.dumps({**intent["data"], "causal_receipt": True}), intent["sequence"]),
                )
                with self.assertRaisesRegex(PolicyError, "Legacy recovery helper receipt shape"):
                    aggregate_recovery._read_helper_tails(
                        f.context.config,
                        forged,
                        f.http,
                        f.profiles,
                        actual["events"]["last_sequence"],
                        f.checkpoints.key,
                        f.state / "artifacts",
                        proofs,
                    )
                self.assertEqual(perform(), expected)
                if queue_only:
                    self.assertFalse(
                        any(
                            e["kind"] == "broker_rpc_started" and e["data"].get("mutation") is True
                            for e in journal.events(root)
                        )
                    )
            before = tuple(journal.connection.iterdump())

        with platform_effect(metadata):
            for _ in range(2):
                proofs = _completed_broker_observations(
                    f.context.config,
                    journal,
                    f.http,
                    f.profiles,
                    f.checkpoints.key,
                    f.state / "artifacts",
                )
                legacy = [p for p in proofs if p["root"] == root]
                self.assertEqual(len(proofs), 3)
                self.assertEqual(legacy[0]["evidence"]["kind"], "original_legacy_broker")
                self.assertEqual(legacy[0]["evidence"]["result"], expected)
        remote = (
            queue["run"]
            if queue_only
            else next(
                e["data"]["remote_run"]
                for e in journal.events(root)
                if e["kind"] == "broker_rpc_started" and e["data"]["key"] == digest(request)
            )
        )

        def changed_reply(method, url, *args, **kwargs):
            row, headers = metadata(method, url, *args, **kwargs)
            if method == "GET" and url == path + "/runs/" + remote:
                reply = json.loads(row["output_tail"].removeprefix(MARKER))
                reply["request_digest"] = "contradictory-response"
                row["output_tail"] = MARKER + json.dumps(reply)
            return row, headers

        with (
            platform_effect(changed_reply),
            self.assertRaisesRegex(PolicyError, "Legacy recovery native response differs"),
        ):
            _completed_broker_observations(
                f.context.config,
                journal,
                f.http,
                f.profiles,
                f.checkpoints.key,
                f.state / "artifacts",
            )
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(native.submissions, submissions)
        self.assertEqual(native.mutations, mutations)
        self.assertEqual(mutations, 3)
        self.assertEqual(
            [
                tuple(row)
                for row in journal.connection.execute(
                    "SELECT * FROM aggregate_permit_consumptions ORDER BY kind,identity"
                )
            ],
            claims,
        )
        interrupted = f.source_runs[writer["run_id"]]
        interrupted["status"] = "failed"
        interrupted["attempts"][0].update(status="failed", ended_at=180)
        journal.close()
        current = cutover.ConsumedWorkerCutoverTests.recovery_start(fixture, f, "d")

        def reconcile():
            if through_legacy:
                with patch("collegium_pipeline.recovery.Checkpoints", return_value=f.checkpoints):
                    return cloud_hooks.reconcile_controller(
                        profile,
                        f.state,
                        f.http,
                        f.checkpoints.key,
                        profiles=f.profiles,
                        current_identity=current,
                    )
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

        with platform_effect(metadata):
            if through_legacy:
                head = f.checkpoints.head()
                with (
                    patch("collegium_pipeline.recovery.Checkpoints", return_value=f.checkpoints),
                    self.assertRaisesRegex(PolicyError, "one installed aggregate policy"),
                ):
                    cloud_hooks.reconcile_controller(
                        profile,
                        f.state,
                        f.http,
                        f.checkpoints.key,
                        profiles={config_digest(profile): profile},
                        current_identity=current,
                    )
                self.assertEqual(f.checkpoints.head(), head)
            result = reconcile()
            self.assertEqual(result["mode"], "migration_ancestors_reconciled")
            self.assertEqual(len(result["observations"]["broker"]), 3)
            self.assertTrue(
                cloud_hooks.recovered_attempts_accounted(
                    interrupted, f.state, current["automation_id"]
                )
            )
            head = f.checkpoints.head()
            repeated = reconcile()
            self.assertTrue(repeated["duplicate"])
            self.assertEqual(f.checkpoints.head(), head)
        self.assertEqual(native.submissions, submissions)
        self.assertEqual(native.mutations, mutations)

    def test_completed_legacy_branch_and_aggregate_writes_keep_original_native_receipts(self):
        self.check_completed_legacy_action()

    def test_completed_legacy_commit_keeps_its_verified_changes_digest(self):
        self.check_completed_legacy_action(commit=True)

    def test_selecting_legacy_profile_cannot_bypass_shared_migration_recovery(self):
        self.check_completed_legacy_action(through_legacy=True)

    def test_pending_legacy_branch_recovers_without_inventing_completion_or_reposting(self):
        self.check_completed_legacy_action(pending=True)

    def test_pending_legacy_commit_recovers_its_original_candidate_without_reposting(self):
        self.check_completed_legacy_action(commit=True, pending=True)

    def test_queue_only_legacy_branch_recovers_without_synthesizing_a_start(self):
        self.check_completed_legacy_action(pending=True, queue_only=True)

    def test_queue_only_legacy_commit_keeps_original_candidate_without_a_second_write(self):
        self.check_completed_legacy_action(commit=True, pending=True, queue_only=True)

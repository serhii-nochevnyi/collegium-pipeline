"""Pinned SDK pre-socket refusal releases a write; an actual HTTP404 stays uncertain."""

import copy
import json
import tempfile
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_aggregate_jira_http as base

from collegium_pipeline.domain import AdmissionHeld
from scripts.aggregate import consumption, jira_http, settlements, writes
from scripts.aggregate.ledger import Denied


class JiraRetirementTests(unittest.TestCase):
    def fixture(self, *, expired=False):
        f = base.JiraHttpTests()
        self.addCleanup(f.doCleanups)
        setup = f.setup_broker

        def capture(*args, **kwargs):
            value = setup(*args, **kwargs)
            f.source_fixture = value[0]
            return value

        with patch.object(f, "setup_broker", side_effect=capture):
            values = f.prepared(expired=expired)
        context = values[3]
        context.key = "fixture-control-key"
        context.artifacts = Path(self.enterContext(tempfile.TemporaryDirectory()))
        return f, values

    def test_missing_registered_guard_refuses_export_and_projection_before_a_permit(self):
        import test_aggregate_jira_export as export_fx
        import test_aggregate_jira_projection as projection_fx

        from scripts.aggregate import jira_export

        def request_count(journal):
            exists = journal.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='aggregate_client_requests'"
            ).fetchone()
            return (
                journal.connection.execute(
                    "SELECT COUNT(*) FROM aggregate_client_requests"
                ).fetchone()[0]
                if exists
                else 0
            )

        for kind in ("export", "projection"):
            with self.subTest(kind=kind):
                f = (
                    export_fx.JiraExportTests()
                    if kind == "export"
                    else projection_fx.JiraProjectionTests()
                )
                self.addCleanup(f.doCleanups)
                if kind == "export":
                    journal, root, context, sdk, requests, calls, _, _ = f.scenario(
                        write_retirement=False
                    )
                    execute = partial(jira_export.run, f.export, context, sdk=sdk)
                else:
                    f.scenario(write_retirement=False)
                    journal, root, context, requests = f.journal, f.root, f.context, f.requests
                    calls = f.jira.posts
                    execute = f.call
                before = request_count(journal)
                with self.assertRaisesRegex(Denied, "aggregate_write_retirement_guard_missing"):
                    execute()
                self.assertFalse(any(e["kind"] == "broker_intent" for e in journal.events(root)))
                self.assertEqual(len(calls), 0)
                self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 0)
                self.assertEqual(request_count(journal), before)

    def test_before_socket_refusal_retires_once_without_issuing_a_jira_write(self):
        f, (journal, root, posts, context, operation, wanted, sdk, requests) = self.fixture()

        def refuse(_):
            raise Denied("fixture_before_http")

        journal.aggregate_rpc_guard = refuse
        with self.assertRaisesRegex(Denied, "fixture_before_http"):
            f.call(context, operation, wanted, sdk)
        journal.aggregate_rpc_guard = None
        self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 0)
        self.assertEqual(
            sum(e["kind"] == "aggregate_permit_consumed" for e in journal.events(root)), 1
        )
        self.assertFalse(any(e["kind"] == "jira_http_submitted" for e in journal.events(root)))
        before, submissions = copy.deepcopy(journal.events(root)), len(posts)
        journal.aggregate_native_controller = None
        for _ in range(2):
            result = jira_http.refusal(
                context.config, journal, context.http, operation, context.key, context.artifacts
            )
            self.assertTrue(result["not_started"])
            self.assertEqual(result["evidence"]["kind"], "source_jira_before_socket_refusal")
        self.assertEqual(journal.events(root), before)
        self.assertEqual(len(posts), submissions)
        journal.aggregate_native_controller = context
        original = writes.identity(root, operation)
        # A permanent no-write barrier alone does not acknowledge the absence settlement.
        writes.retire_write(context.flow, root, original)
        status = context.flow._command("status")
        context.flow._step(root, "fixture-later-status", status)
        self.assertFalse(jira_http._absence_acknowledged(context, operation))
        with self.assertRaisesRegex(AdmissionHeld, "jira_refusal_settlement_pending"):
            jira_http.settle_refused(context, operation)
        for _ in range(16):
            if context.flow._step(root, "fixture-later-status", status)["state"] == "ready":
                break
        else:
            self.fail("No acknowledged status request")
        saw_receipt_before_ack = False
        for _ in range(16):
            result = writes.flush(context.flow, root)
            step = journal.connection.execute(
                "SELECT document FROM aggregate_admission_steps WHERE root=? AND key=?",
                (root, "write-settle:" + original),
            ).fetchone()
            if step:
                wanted = json.loads(step[0])["request_digest"]
                observed = journal.connection.execute(
                    "SELECT r.state FROM aggregate_client_requests r "
                    "JOIN aggregate_client_observations o USING(request_digest) "
                    "WHERE r.request_digest=?",
                    (wanted,),
                ).fetchone()
                if observed and observed[0] == 1:
                    saw_receipt_before_ack = True
                    self.assertFalse(jira_http._absence_acknowledged(context, operation))
            if result["state"] == "ready":
                break
        self.assertTrue(saw_receipt_before_ack)
        self.assertEqual(result["state"], "ready", result)
        self.assertEqual(
            writes.retirement(journal.connection, root, original)["descriptor"], operation
        )
        sequence = [
            e["sequence"]
            for e in journal.events(root)
            if e["kind"] == "aggregate_write_settlement_ready"
        ][-1]
        approved = context.source_pin["approved_digest"]
        source = {
            **{k: context.client.writer[k] for k in ("project_id", "automation_id")},
            "approved_digest": approved,
            "write_abandonment_guard": {
                "schema_version": "aggregate-write-retirement/v1",
                "approved_digest": approved,
            },
        }
        proof = settlements.checked(
            journal.connection,
            context.flow._command(
                "settle_write",
                action=writes.origin.budget_action(context.client.policy["epoch"], root, original),
                outcome="absent",
            ),
            root,
            sequence,
            source,
            context.http,
        )
        self.assertEqual(proof["kind"], "source_write_permanent_absence")
        before = journal.events(root)
        self.assertEqual(writes.flush(context.flow, root)["state"], "ready")
        self.assertEqual(journal.events(root), before)
        with self.assertRaisesRegex(Denied, "permanently_retired"):
            context.prepare_broker(operation)
        # The exact SDK physical boundary also rejects a saved old caller/permit.
        with context.broker_scope(operation, wanted):
            conn = jira_http.connection(context, operation, wanted, export=f.export, sdk=sdk)
            with self.assertRaisesRegex(Denied, "permanently_retired"):
                conn.call("executeWrite", **operation["payload"]["arguments"])
        self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 0)
        phase = writes.documents(context.flow, root)["write-settle:" + original]
        _, observed = consumption._observed(context.client, root, phase["request_digest"])
        self.assertEqual(observed["request"]["command"]["arguments"]["outcome"], "absent")
        self.assertEqual(json.loads(observed["receipt"])["body"]["result"]["status"], "prepared")

    def test_post_socket_404_cannot_be_retired_or_replayed(self):
        f, (journal, root, posts, context, operation, wanted, sdk, requests) = self.fixture(
            expired=True
        )
        with self.assertRaisesRegex(Denied, "original_submission_requires_reconciliation"):
            f.call(context, operation, wanted, sdk)
        self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 1)
        self.assertFalse(
            any(e["kind"] == "jira_http_prepost_refused" for e in journal.events(root))
        )
        with self.assertRaisesRegex(Denied, "positive_before_socket_refusal"):
            jira_http.refusal(
                context.config, journal, context.http, operation, context.key, context.artifacts
            )
        before = len(posts)
        result = writes.flush(context.flow, root)
        self.assertEqual(result["state"], "held")
        self.assertEqual(result["reason"], "jira_requires_positive_before_socket_refusal")
        self.assertIsNone(
            writes.retirement(journal.connection, root, writes.identity(root, operation))
        )
        self.assertEqual(len(posts), before)
        self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 1)


class PublicJiraRetirementTests(unittest.TestCase):
    def test_public_export_repeat_settles_without_a_manual_flow_tick_or_jira_retry(self):
        import test_aggregate_jira_export as export_fx

        f = export_fx.JiraExportTests()
        self.addCleanup(f.doCleanups)
        journal, root, context, sdk, requests, calls, issues, operation = f.scenario()
        context.key = "fixture-control-key"
        context.artifacts = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def refuse(_):
            raise Denied("fixture_before_http")

        journal.aggregate_rpc_guard = refuse
        with self.assertRaisesRegex(Denied, "fixture_before_http"):
            f.finish(context, sdk)
        journal.aggregate_rpc_guard = None
        self.assertEqual((len(calls), len(issues)), (0, 0))
        # Only the normal public export entry repeats; no writes.flush by the host.
        for _ in range(2):
            with self.assertRaisesRegex(AdmissionHeld, "jira_write_retired_before_socket"):
                f.finish(context, sdk)
        self.assertIsNotNone(
            writes.retirement(journal.connection, root, writes.identity(root, operation))
        )
        self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 0)
        self.assertEqual((len(calls), len(issues)), (0, 0))
        self.assertEqual(f.export.record["state"], "not_started")
        self.assertEqual(f.export.record["issues"]["epic"]["state"], "not_started")
        # The public manual handler preserves that state in its structured held result.
        import contextlib
        import io

        from collegium_pipeline.jira_export import dispatch
        from scripts.aggregate.ledger import digest

        event = {
            "action": "epic",
            "operation": "export-jira",
            "run_id": root,
            "profile": "working",
            "plan_digest": digest(f.export.plan),
        }
        f.export.engine.config = context.config
        output = io.StringIO()
        with (
            patch.dict("sys.modules", {"lap_mcp": sdk}),
            patch.object(sdk, "connection", return_value=f.export.connection),
            patch("collegium_pipeline.decision_handoff.person_run"),
            contextlib.redirect_stdout(output),
        ):
            status = dispatch(
                f.export.engine,
                event,
                f.export.policy,
                journal,
                context.flow.access,
                context.client.native,
            )
        line = next(
            s for s in output.getvalue().splitlines() if s.startswith("COLLEGIUM_EPIC_RESULT=")
        )
        result = json.loads(line.split("=", 1)[1])
        self.assertEqual(status, 2)
        self.assertEqual(result["export"]["state"], "not_started")
        self.assertEqual(result["export"]["issues"]["epic"]["state"], "not_started")
        self.assertEqual(result["admission"]["reason"], "jira_write_retired_before_socket")
        self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 0)

    def test_later_export_refusal_settles_before_rechecking_an_earlier_issue(self):
        import test_aggregate_jira_export as export_fx

        f = export_fx.JiraExportTests()
        self.addCleanup(f.doCleanups)
        journal, root, context, sdk, requests, calls, issues, _ = f.scenario(children=True)
        context.key = "fixture-control-key"
        context.artifacts = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def refuse_second(_):
            if sum(e["kind"] == "jira_http_intent" for e in journal.events(root)) >= 2:
                raise Denied("fixture_later_before_http")

        journal.aggregate_rpc_guard = refuse_second
        with self.assertRaisesRegex(Denied, "fixture_later_before_http"):
            f.finish(context, sdk)
        journal.aggregate_rpc_guard = None
        self.assertEqual((len(calls), len(issues)), (1, 1))
        refused = next(
            e["data"]["identity"]
            for e in journal.events(root)
            if e["kind"] == "jira_http_prepost_refused"
        )
        with patch.object(
            f.export, "issue", side_effect=AssertionError("No earlier Jira readback")
        ):
            for _ in range(2):
                with self.assertRaisesRegex(AdmissionHeld, "jira_write_retired_before_socket"):
                    f.finish(context, sdk)
        self.assertIsNotNone(writes.retirement(journal.connection, root, refused))
        self.assertEqual((len(calls), len(issues)), (1, 1))
        self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 1)


class ReviewJiraRecoveryTests(unittest.TestCase):
    fixture = JiraRetirementTests.fixture

    def refused(self):
        f, values = self.fixture()
        journal, _, _, context, operation, wanted, sdk, _ = values

        def deny(_):
            raise Denied("fixture_before_http")

        journal.aggregate_rpc_guard = deny
        with self.assertRaisesRegex(Denied, "fixture_before_http"):
            f.call(context, operation, wanted, sdk)
        journal.aggregate_rpc_guard = None
        return f, values

    def test_committed_refusal_restores_through_normal_recovery_without_a_jira_call(self):
        from collegium_pipeline.config import config_digest
        from collegium_pipeline.recovery import reconcile_existing, restore_checkpoint
        from collegium_pipeline.store import Journal

        f, (journal, root, _, context, _, _, _, requests) = self.refused()
        source = f.source_fixture
        checkpoints = source.source_checkpoints
        # This is the real signed native-shaped store head, not a local backup.
        _, value = checkpoints.get()
        self.assertEqual(value["operation"], {"kind": "tick", "run_id": root})
        native = context.client.native
        native_path = "/api/automations/" + native["automation_id"] + "/runs/" + native["run_id"]

        def request(method, path, *args, **kwargs):
            self.assertEqual(method, "GET")
            data, headers = context.http.request(method, path, *args, **kwargs)
            if path == native_path:
                data = copy.deepcopy(data)
                data.update(
                    status="failed", started_at=1, item={"event": {"data": {"action": "deliver"}}}
                )
                data["attempts"][0]["status"] = "failed"
            return data, headers

        access = SimpleNamespace(
            origin=context.http.origin, headers=context.http.headers, request=request
        )
        profiles_map = {
            config_digest(context.config): context.config,
            config_digest(source.source_config): source.source_config,
        }
        for retired in (False, True):
            if retired:
                for _ in range(16):
                    if writes.flush(context.flow, root)["state"] == "ready":
                        break
                else:
                    self.fail("No acknowledged Jira absence")
                journal.checkpoint({"kind": "tick", "run_id": root})
            for profiles in (profiles_map, None) if not retired else (None,):
                with self.subTest(profile_registry=profiles is not None):
                    folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
                    with patch.object(jira_http, "refusal", wraps=jira_http.refusal) as verified:
                        result = restore_checkpoint(
                            context.config, folder, checkpoints, access, Mock(), profiles=profiles
                        )
                        if retired:
                            self.assertEqual(verified.call_count, 0)
                        else:
                            self.assertGreater(verified.call_count, 0)
                    self.assertEqual(result["external_mutations"], 0)
                    restored = Journal(folder / "journal.sqlite3")
                    self.addCleanup(restored.close)
                    proof = [
                        e for e in restored.events(root) if e["kind"] == "jira_http_prepost_refused"
                    ]
                    self.assertEqual(len(proof), 1)
                    self.assertEqual(
                        proof,
                        [
                            e
                            for e in journal.events(root)
                            if e["kind"] == "jira_http_prepost_refused"
                        ],
                    )
                    before = copy.deepcopy(restored.events(root))
                    observed = reconcile_existing(
                        context.config, restored, access, Mock(), profiles=profiles
                    )
                    self.assertTrue(observed["broker"][0]["not_started"])
                    self.assertEqual(restored.events(root), before)
                    self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 0)

    def test_proof_mismatches_and_conflicting_history_block_retirement_and_absent_rpc(self):
        _, (journal, root, posts, context, operation, _, _, requests) = self.refused()
        original = writes.identity(root, operation)
        row = next(e for e in journal.events(root) if e["kind"] == "jira_http_prepost_refused")
        raw = journal.connection.execute(
            "SELECT data FROM events WHERE sequence=?", (row["sequence"],)
        ).fetchone()[0]
        for changed in (
            "descriptor",
            "wire",
            "endpoint",
            "endpoint_port",
            "source_pin",
            "native_run",
            "native_attempt",
            "submitted",
            "reply",
        ):
            with self.subTest(changed=changed):
                fact = copy.deepcopy(row["data"])
                extra = None
                if changed == "descriptor":
                    fact["descriptor_digest"] = "0" * 64
                elif changed == "wire":
                    fact["wire_digest"] = "0" * 64
                elif changed == "endpoint":
                    fact["endpoint"] = "https://elsewhere.test/atlassian-rovo/mcp"
                elif changed == "endpoint_port":
                    fact["endpoint"] = (
                        "https://agentic-platform.infrateam-dev.xyz:bad/atlassian-rovo/mcp"
                    )
                elif changed == "source_pin":
                    fact["source_pin"]["approved_digest"] = "0" * 64
                elif changed in {"native_run", "native_attempt"}:
                    field, prefix = (
                        ("run_id", "run") if changed == "native_run" else ("attempt_id", "att")
                    )
                    fact["source"][field] = prefix + "_" + "0" * 32
                else:
                    kind = "jira_http_submitted" if changed == "submitted" else "jira_http_reply"
                    journal.record(root, kind, {"identity": original})
                    extra = journal.events(root)[-1]["sequence"]
                journal.connection.execute(
                    "UPDATE events SET data=? WHERE sequence=?", (json.dumps(fact), row["sequence"])
                )
                try:
                    before = len(posts)
                    with self.assertRaises(Denied):
                        jira_http.refusal(
                            context.config,
                            journal,
                            context.http,
                            operation,
                            context.key,
                            context.artifacts,
                        )
                    self.assertEqual(writes.flush(context.flow, root)["state"], "held")
                    self.assertIsNone(writes.retirement(journal.connection, root, original))
                    self.assertEqual(len(posts), before)
                finally:
                    journal.connection.execute(
                        "UPDATE events SET data=? WHERE sequence=?", (raw, row["sequence"])
                    )
                    if extra is not None:
                        journal.connection.execute("DELETE FROM events WHERE sequence=?", (extra,))
        self.assertTrue(
            jira_http.refusal(
                context.config, journal, context.http, operation, context.key, context.artifacts
            )["not_started"]
        )
        self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 0)

    def test_another_valid_native_attempt_cannot_replace_the_original_http_writer(self):
        from scripts.aggregate import origin

        _, (journal, root, _, context, operation, _, _, _) = self.refused()
        original = context.client.writer
        alternate = {**original, "run_id": "run_" + "1" * 32, "attempt_id": "att_" + "2" * 32}
        base_path = "/api/automations/" + original["automation_id"]

        def request(method, path, *args, **kwargs):
            if path == base_path + "/runs/" + alternate["run_id"]:
                return {
                    "id": alternate["run_id"],
                    "automation_id": alternate["automation_id"],
                    "code_ref": "v1",
                    "status": "failed",
                    "attempts": [{"id": alternate["attempt_id"], "status": "failed"}],
                }, {}
            return context.http.request(method, path, *args, **kwargs)

        access = SimpleNamespace(request=request)
        origin.current_source(access, base_path, context.source_pin, alternate, allow_inactive=True)
        row = next(e for e in journal.events(root) if e["kind"] == "jira_http_prepost_refused")
        fact = copy.deepcopy(row["data"])
        fact["source"] = alternate
        journal.connection.execute(
            "UPDATE events SET data=? WHERE sequence=?", (json.dumps(fact), row["sequence"])
        )
        with self.assertRaisesRegex(Denied, "before_socket_proof_differ"):
            jira_http.refusal(
                context.config, journal, access, operation, context.key, context.artifacts
            )

    def test_refusal_recovery_ignores_unrelated_and_later_unresolved_writes(self):
        from collegium_pipeline.domain import Task

        _, (journal, root, _, context, operation, _, _, requests) = self.refused()
        other = journal.admit(Task("text", "unrelated", "org/repo", "Old", "Old profile"), "0" * 64)
        later = copy.deepcopy(operation)
        later["key"] = "jira:create:later"
        # A later unresolved error response on the same root is not absence proof.
        for target in (root, other):
            descriptor = {**later, "run_id": target}
            journal.record(target, "effect_attempt", {"operation": descriptor})
            journal.record(
                target,
                "jira_http_reply",
                {
                    "identity": writes.identity(target, descriptor),
                    "response": {"jsonrpc": "2.0", "id": 99, "error": {"code": -32000}},
                },
            )
        before = copy.deepcopy(journal.events(root))
        observed = jira_http.reconcile_refusals(context.config, journal, context.http, root)
        self.assertEqual(len(observed), 1)
        self.assertTrue(observed[0]["not_started"])
        self.assertEqual(observed[0]["key"], operation["key"])
        self.assertEqual(journal.events(root), before)
        self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 0)

    def test_projection_core_and_broker_recovery_preserve_refusal_without_mcp(self):
        import test_aggregate_jira_projection as projection_fx

        from collegium_pipeline.jira_projection_apply import intents, reconcile
        from collegium_pipeline.recovery import reconcile_broker
        from scripts.aggregate import jira_projection

        f = projection_fx.JiraProjectionTests()
        self.addCleanup(f.doCleanups)
        f.scenario()
        journal, root, context = f.journal, f.root, f.context
        context.key = "fixture-control-key"
        context.artifacts = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def deny_after_intent(_):
            if any(e["kind"] == "jira_http_intent" for e in journal.events(root)):
                raise Denied("fixture_before_http")

        journal.aggregate_rpc_guard = deny_after_intent
        with self.assertRaisesRegex(Denied, "fixture_before_http"):
            f.finish()
        journal.aggregate_rpc_guard = None
        core = intents(journal, root)[0]
        saved = jira_projection.documents(journal, root, core["key"])[0]
        semantic = jira_projection.Projection(context.config, journal, saved, f.jira).operation()
        journal.aggregate_native_controller = None
        before = copy.deepcopy(journal.events(root))
        for _ in range(2):
            self.assertTrue(
                reconcile_broker(context.config, journal, None, semantic, http=context.http)[
                    "not_started"
                ]
            )
            observed = reconcile(journal, core, f.jira, config=context.config, http=context.http)
            self.assertTrue(observed["not_started"])
            self.assertEqual(observed["kind"], "jira_projection")
            self.assertEqual(observed["status"], "not_started")
            self.assertEqual(observed["action_id"], core["key"])
            self.assertEqual(observed["plan_digest"], f.key)
        self.assertEqual(journal.events(root), before)
        self.assertEqual(len(f.jira.posts), 0)
        journal.aggregate_native_controller = context
        result = f.finish()
        self.assertEqual(result["status"], "not_started")
        self.assertTrue(result["not_started"])
        self.assertEqual(result["action_id"], core["key"])
        self.assertEqual(result["plan_digest"], f.key)
        # Admit a real later projection request, then repeat the original while it is pending.
        from collegium_pipeline.domain import Task, digest
        from collegium_pipeline.jira_projection import preview
        from scripts.aggregate import client_hold

        original_key = f.key
        f.jira.issue["fields"]["updated"] = "2026-12-01T10:01:00Z"
        task = Task(**json.loads(journal.get(root)["task"]))
        f.key = digest(preview(task, f.run, f.policy, f.jira.issue))
        with self.assertRaises(AdmissionHeld):
            f.call()
        self.assertIsNotNone(client_hold.pending(journal, root))
        f.key = original_key
        with patch.object(writes, "flush", side_effect=AssertionError("No unrelated root flush")):
            self.assertEqual(f.finish(), result)
        # As in registered recovery, a durable permanent no-write fact can be imported
        # without revalidating its old native producer against a newly deployed version.
        unavailable = Mock()
        unavailable.request.side_effect = AssertionError("No old producer revalidation")
        self.assertTrue(
            jira_http.reconcile_refusals(context.config, journal, unavailable, root)[0][
                "not_started"
            ]
        )
        # Conflicting local history is rejected even after permanent retirement.
        for kind in ("jira_http_submitted", "jira_http_reply"):
            journal.record(root, kind, {"identity": writes.identity(root, semantic)})
            sequence = journal.events(root)[-1]["sequence"]
            try:
                with self.assertRaisesRegex(Denied, "positive_before_socket_refusal"):
                    jira_http.reconcile_refusals(context.config, journal, unavailable, root)
            finally:
                journal.connection.execute("DELETE FROM events WHERE sequence=?", (sequence,))
        from collegium_pipeline.jira_projection_apply import completed, not_started, pending

        self.assertTrue(not_started(journal, core))
        self.assertIn(core, pending(journal, root))
        self.assertEqual(completed(journal, core), [])
        self.assertEqual(len(f.jira.posts), 0)

        # A cold journal without its controller/hook must never downgrade to legacy writes.
        from collegium_pipeline.domain import PolicyError

        journal.aggregate_native_controller = None
        journal.before_effect = None
        for requested in (f.key, "0" * 64):
            with self.assertRaisesRegex(PolicyError, "requires its aggregate controller"):
                from collegium_pipeline.jira_projection_apply import apply

                apply(journal, f.run, f.policy, f.permission, requested, f.jira)
        self.assertEqual(len(f.jira.posts), 0)

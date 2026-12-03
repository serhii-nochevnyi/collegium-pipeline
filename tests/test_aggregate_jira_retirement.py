"""Pinned SDK pre-socket refusal releases a write; an actual HTTP404 stays uncertain."""

import copy
import json
import tempfile
import unittest
from pathlib import Path

import test_aggregate_jira_http as base

from scripts.aggregate import consumption, jira_http, settlements, writes
from scripts.aggregate.ledger import Denied


class JiraRetirementTests(unittest.TestCase):
    def fixture(self, *, expired=False):
        f = base.JiraHttpTests()
        self.addCleanup(f.doCleanups)
        values = f.prepared(expired=expired)
        context = values[3]
        context.key = "fixture-control-key"
        context.artifacts = Path(self.enterContext(tempfile.TemporaryDirectory()))
        return f, values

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
        for _ in range(16):
            result = writes.flush(context.flow, root)
            if result["state"] == "ready":
                break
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
            with self.assertRaisesRegex(Denied, "jira_write_retired_before_socket"):
                f.finish(context, sdk)
        self.assertIsNotNone(
            writes.retirement(journal.connection, root, writes.identity(root, operation))
        )
        self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 0)
        self.assertEqual((len(calls), len(issues)), (0, 0))

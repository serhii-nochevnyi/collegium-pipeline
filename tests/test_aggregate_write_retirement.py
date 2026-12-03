"""Pinned refusal -> permanent barrier -> absence ACK -> close; native APIs are fixtures."""

import json
import unittest

import test_aggregate_literal_git as literal_fx

from scripts.aggregate import consumption, state_file, writes
from scripts.aggregate.ledger import Denied


class PermanentWriteTests(unittest.TestCase):
    def test_refused_integration_retires_once_settles_absent_and_closes(self):
        f = literal_fx.LiteralGitTests()
        self.addCleanup(f.doCleanups)
        # Includes public repeated readonly refusal recovery without a Controller.
        f.test_literal_public_refusal_observation_is_readonly()
        f.journal.aggregate_native_controller = f.context
        operation = [
            e["data"]["operation"]
            for e in f.journal.events(f.case.root)
            if e["kind"] == "effect_attempt"
            and e["data"]["operation"].get("operation") == "epic_integration"
        ][-1]
        original = writes.identity(f.case.root, operation)
        flow = f.context.flow
        submit = writes.documents(flow, f.case.root)["write-submit:" + original]
        for _ in range(16):
            result = writes.flush(flow, f.case.root)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready", result)
        retired = writes.retirement(f.journal.connection, f.case.root, original)
        self.assertEqual(retired["descriptor"], operation)
        starts = [
            e["data"]["remote_run"]
            for e in f.journal.events(f.case.root)
            if e["kind"] == "broker_rpc_started" and e["data"].get("mutation") is True
        ]
        self.assertEqual(starts, [retired["evidence"]["native_run"]])
        before = f.journal.events(f.case.root)
        self.assertEqual(writes.flush(flow, f.case.root)["state"], "ready")
        self.assertEqual(f.journal.events(f.case.root), before)
        with self.assertRaisesRegex(Denied, "permanently_retired"):
            consumption.consume(
                flow.client, f.case.root, submit["request_digest"], operation, f.actions.http
            )
        with self.assertRaisesRegex(Denied, "permanently_retired"):
            f.context.prepare_broker(operation, integration_actions=f.actions)
        self.assertEqual(len(f.mutations), 1)
        for _ in range(16):
            result = flow.finish_root(f.case.root, close=True)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready", result)
        _, parts = state_file._frame(f.authority.blob)
        snapshot = json.loads(parts["checkpoint"])["body"]["snapshot"]
        self.assertEqual(
            next(row[2] for row in snapshot["authority_roots"] if row[0] == f.case.root), 1
        )
        action = writes.origin.budget_action(flow.client.policy["epoch"], f.case.root, original)
        self.assertEqual(
            next(row[3] for row in snapshot["authority_effects"] if row[2] == action), 4
        )
        self.assertEqual(len(f.mutations), 1)

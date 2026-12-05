"""Pre-upgrade custody capture preserves obligations; no installed migration."""

import copy
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_aggregate_native_reply as base
from test_aggregate_commands import command
from test_aggregate_custody import KEY

from scripts.aggregate import bindings, sources, state_file
from scripts.aggregate.ledger import Denied, digest


class AggregateUpgradeTests(unittest.TestCase):
    fixture = base.AggregateNativeReplyTests.fixture

    def prepared(self):
        f = self.fixture()
        root = f.request["root"]
        spent, pending, action = (str(uuid4()) for _ in range(3))
        owner = {k: f.writer[k] for k in ("project_id", "automation_id")}
        for operation in (
            command("prepare_job", root=root, job=spent, stage="work", maximum=20),
            command("submit_job", identity=spent),
            command("usage", root=root, job=spent, stage="work", tokens=7),
            command("prepare_job", root=root, job=pending, stage="work", maximum=20),
            command("submit_job", identity=pending),
            command("prepare_write", root=root, action=action),
            command("submit_write", identity=action),
        ):
            f.blob = state_file.prepare(f.blob, f.policy, owner, f.writer, KEY, operation)
        original = f.http.request.side_effect

        def idle(method, path):
            value, metadata = original(method, path)
            if path == "/api/automations/" + f.writer["automation_id"]:
                value["running_run_id"] = None
            return value, metadata

        f.http.request.side_effect = idle
        return f, owner

    def capture(self, f):
        return bindings.capture_upgrade(f.binding, f.policy, f.writer["project_id"], f.http)

    def test_capture_and_repeat_bind_spent_usage_pending_effects_and_retained_replies(self):
        f, owner = self.prepared()
        before, policy, versions = f.blob, copy.deepcopy(f.policy), copy.deepcopy(f.versions)
        decoded = state_file.decode(before, f.policy, owner, KEY)
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            captured = self.capture(f)
            self.assertEqual(self.capture(f), captured)
        self.assertEqual(captured["archive_sha256"], state_file.sha(before))
        snapshot = json.loads(decoded["checkpoint"])["body"]["snapshot"]
        self.assertEqual(captured["snapshot_digest"], digest(snapshot))
        self.assertEqual(
            captured["part_sha256"]["registry"],
            state_file.sha(state_file._frame(before)[1]["registry"]),
        )
        obligations = captured["obligations"]
        self.assertEqual(obligations["states"]["authority_jobs"]["3"], 1)
        self.assertEqual(obligations["states"]["authority_jobs"]["2"], 1)
        self.assertEqual(obligations["states"]["authority_effects"]["2"], 1)
        self.assertEqual(obligations["retained_submit_receipts"], 2)
        self.assertEqual(obligations["retained_responses"], 1)
        self.assertEqual(obligations["open_roots"], 1)
        self.assertFalse(captured["native_grant"])
        self.assertFalse(captured["executable_migration"])
        self.assertEqual((f.blob, f.policy, f.versions), (before, policy, versions))
        self.assertTrue(all(c.args[0] == "GET" for c in f.http.request.call_args_list))

    def test_changed_native_base_during_capture_cannot_be_used_for_a_transition(self):
        f, _ = self.prepared()

        def moved(argv, **kwargs):
            result = f.download(argv, **kwargs)
            f.versions["versions"][0]["committed_at"] += 1
            return result

        with patch.object(sources.subprocess, "run", side_effect=moved):
            with self.assertRaisesRegex(Denied, "upgrade_native_base_changed"):
                self.capture(f)
        self.assertTrue(all(c.args[0] == "GET" for c in f.http.request.call_args_list))

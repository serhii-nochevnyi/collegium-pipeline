import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from collegium_pipeline.broker import broker_unstarted
from collegium_pipeline.domain import Task, digest
from collegium_pipeline.integration_refusals import reconcile, reconcile_requests
from collegium_pipeline.native_broker import MARKER
from collegium_pipeline.store import Journal


class RefusalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        journal = self.journal = Journal(Path(temp.name) / "journal.sqlite3")
        self.addCleanup(journal.close)
        self.root = journal.admit(Task("text", "r", "owner/repo", "t", "r"), "c" * 64)
        self.core = {"action": {"kind": "refresh"}, "action_id": "a" * 64}
        self.operation = {
            "kind": "broker",
            "run_id": self.root,
            "key": "integration:a",
            "operation": "epic_integration",
            "payload": self.core,
        }
        self.identity = digest(
            {
                "run": self.root,
                "key": "integration:a",
                "operation": "epic_integration",
                "payload": self.core,
            }
        )
        journal.record(
            self.root, "broker_intent", {"key": "integration:a", "identity": self.identity}
        )
        journal.record(self.root, "effect_attempt", {"operation": self.operation})
        journal.record(
            self.root,
            "epic_integration_authority",
            {"action_id": "a" * 64, "authority": {"run": "original"}},
        )
        self.proof = {"body": self.core, "mac": "signed"}
        self.request = {
            "method": "EPIC_ACTION",
            "path": "/repos/owner/repo/epic-integration",
            "payload": self.proof,
        }
        journal.record(self.root, "broker_rpc_intent", {"key": digest(self.request)})
        journal.record(
            self.root,
            "broker_rpc_started",
            {"key": digest(self.request), "remote_run": "run_refused", "mutation": True},
        )
        self.response = {
            "request_digest": digest(self.request),
            "status": 400,
            "body": {"code": "broker_pre_effect_refused", "effect_not_started": True},
        }
        self.native = {
            "automation_id": "aut_helper",
            "status": "succeeded",
            "output_cut": False,
            "code_ref": "v3",
            "item": {"event": {"data": self.request}},
        }
        self.code = {"current": {"files": {"entry.py": "reviewed executor"}}}
        self.transport = SimpleNamespace(
            binding={"automation_id": "aut_helper"},
            path="/api/automations/aut_helper",
            scope=Mock(),
            approved_files_digest=digest(self.code["current"]["files"]),
            http=SimpleNamespace(request=self.http),
        )
        self.actions = SimpleNamespace(
            root=self.root,
            journal=journal,
            config={},
            transport=self.transport,
            path=self.request["path"],
            _proof=lambda *args, **kwargs: self.proof,
        )

    def http(self, method, path):
        self.assertEqual(method, "GET")
        if "/runs/" in path:
            return {**self.native, "output_tail": MARKER + json.dumps(self.response)}, {}
        return self.code, {}

    def test_readonly_refusal_does_not_record_evidence_or_release_intent(self):
        self.native["id"] = "run_refused"
        before = self.journal.events(self.root)
        for _ in range(2):
            result = reconcile_requests(
                self.transport,
                self.journal,
                self.operation,
                [self.request],
                observation_only=True,
            )
            self.assertTrue(result["not_started"])
            self.assertEqual(result["evidence"]["native_run"], "run_refused")
        self.assertEqual(self.journal.events(self.root), before)
        self.assertFalse(self.journal.effect_not_started(self.operation))
        self.native["id"] = "run_unrelated"
        self.assertIsNone(
            reconcile_requests(
                self.transport,
                self.journal,
                self.operation,
                [self.request],
                observation_only=True,
            )
        )

    def test_confirmed_pre_write_refusal_releases_only_the_original_intent(self):
        result = reconcile(self.actions, self.operation)
        self.assertTrue(result["not_started"])
        self.transport.scope.assert_called_once()
        self.assertTrue(self.journal.effect_not_started(self.operation))
        self.assertTrue(broker_unstarted(self.journal, self.root, "integration:a", self.identity))
        self.assertFalse(broker_unstarted(self.journal, self.root, "other", self.identity))

    def test_generic_refusal_or_different_native_request_cannot_release_an_intent(self):
        self.response["body"] = {"code": "broker_scope_refused", "message": "post-write failure"}
        self.assertIsNone(reconcile(self.actions, self.operation))
        self.response["body"] = {"code": "broker_pre_effect_refused", "effect_not_started": True}
        self.native["item"]["event"]["data"] = {"method": "other"}
        self.assertIsNone(reconcile(self.actions, self.operation))
        self.assertFalse(self.journal.effect_not_started(self.operation))
        self.assertFalse(broker_unstarted(self.journal, self.root, "integration:a", self.identity))

    def test_old_refusal_cannot_release_a_newer_intent_or_effect(self):
        self.journal.record(
            self.root, "broker_intent", {"key": "integration:a", "identity": self.identity}
        )
        self.journal.record(self.root, "effect_attempt", {"operation": self.operation})
        self.assertIsNone(reconcile(self.actions, self.operation))
        self.assertFalse(self.journal.effect_not_started(self.operation))
        self.assertFalse(broker_unstarted(self.journal, self.root, "integration:a", self.identity))

    def test_unapproved_code_snapshot_cannot_attest_no_effect(self):
        self.transport.approved_files_digest = "f" * 64
        self.assertIsNone(reconcile(self.actions, self.operation))
        self.assertFalse(self.journal.effect_not_started(self.operation))

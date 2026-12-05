import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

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
            "id": "run_refused",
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

    def test_nonobject_refusal_reply_is_a_policy_error_without_releasing_intent(self):
        from collegium_pipeline.domain import PolicyError

        self.response = []
        before = tuple(self.journal.connection.iterdump())
        with self.assertRaises(PolicyError):
            reconcile(self.actions, self.operation)
        self.assertEqual(tuple(self.journal.connection.iterdump()), before)
        self.assertFalse(self.journal.effect_not_started(self.operation))

    def test_null_native_code_reference_does_not_release_the_original_intent(self):
        self.native["code_ref"] = None
        before = tuple(self.journal.connection.iterdump())
        self.assertIsNone(reconcile(self.actions, self.operation, observation_only=True))
        self.assertEqual(tuple(self.journal.connection.iterdump()), before)
        self.assertFalse(self.journal.effect_not_started(self.operation))

    def test_malformed_refusal_json_is_a_policy_error_without_releasing_intent(self):
        from collegium_pipeline.domain import PolicyError

        original = self.transport.http.request

        def malformed(method, path):
            row, headers = original(method, path)
            return ({**row, "output_tail": MARKER + "{"} if "/runs/" in path else row), headers

        before = tuple(self.journal.connection.iterdump())
        with (
            patch.object(self.transport.http, "request", malformed),
            self.assertRaisesRegex(PolicyError, "Refusal native JSON"),
        ):
            reconcile(self.actions, self.operation, observation_only=True)
        self.assertEqual(tuple(self.journal.connection.iterdump()), before)
        self.assertFalse(self.journal.effect_not_started(self.operation))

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
        self.assertIsNone(reconcile(self.actions, self.operation))
        self.assertEqual(self.journal.events(self.root), before)
        self.assertIsNone(
            reconcile_requests(
                self.transport,
                self.journal,
                self.operation,
                [self.request],
                observation_only=True,
            )
        )

    def test_public_legacy_recovery_refusal_does_not_change_the_journal(self):
        from unittest.mock import patch

        from collegium_pipeline import epic_integration

        self.native["id"] = "run_refused"
        before = tuple(self.journal.connection.iterdump())
        with (
            patch.object(epic_integration, "Actions", return_value=self.actions),
            patch.object(epic_integration, "action_id", return_value="a"),
        ):
            for _ in range(2):
                result = epic_integration.reconcile(
                    {}, self.journal, None, self.operation, control_key="fixture-key"
                )
                self.assertTrue(result["not_started"])
                self.assertEqual(tuple(self.journal.connection.iterdump()), before)
                self.assertFalse(self.journal.effect_not_started(self.operation))

    def test_target_recovery_refusal_observation_keeps_original_journal(self):
        self.check_target_refusal_observation()

    def test_queue_only_target_refusal_is_verified_without_recording_assignment(self):
        self.check_target_refusal_observation(queued=True)

    def test_queue_only_legacy_target_refusal_keeps_actual_queue_and_requires_native_evidence(self):
        with patch.dict("sys.modules", {"scripts.aggregate.broker_observation": None}):
            self.check_target_refusal_observation(queued=True, legacy=True)

    def check_target_refusal_observation(self, *, queued=False, legacy=False):
        from collegium_pipeline import (
            target_client,
            target_probe_client,
            target_repo_client,
            target_repo_probe_client,
        )

        self.native["id"] = "run_refused"
        self.actions.write_requests = lambda: [self.request]
        self.actions.descriptor = lambda: self.operation
        self.actions.transport_config = {}
        if queued:
            item = "itm_1796253264547000001_abcdefabcdef"
            self.journal.connection.execute(
                "UPDATE events SET kind='broker_rpc_queued',data=? WHERE kind='broker_rpc_started'",
                (
                    json.dumps(
                        {
                            "key": digest(self.request),
                            "item_id": item,
                            **({} if legacy else {"causal_receipt": True}),
                        }
                    ),
                ),
            )
            self.actions.transport_config = {} if legacy else {"aggregate_admission": {}}
            self.transport.assigned_run = Mock(return_value="run_refused")
            self.native["item_id"] = self.native["item"]["id"] = item
        before = tuple(self.journal.connection.iterdump())
        for cls in (
            target_client.Actions,
            target_probe_client.Actions,
            target_repo_client.Actions,
            target_repo_probe_client.Actions,
        ):
            with self.subTest(adapter=cls.__module__):
                for _ in range(2):
                    result = cls.reconcile_refusal(self.actions, observation_only=True)
                    self.assertTrue(result["not_started"])
                    self.assertEqual(result["evidence"]["native_run"], "run_refused")
                    self.assertEqual(tuple(self.journal.connection.iterdump()), before)
                    self.assertFalse(self.journal.effect_not_started(self.operation))
        if queued:
            # The observer's verified queue lookup never creates a started event or retry grant.
            self.native["item_id"] = "itm_other"
            self.assertIsNone(
                target_client.Actions.reconcile_refusal(self.actions, observation_only=True)
            )
            self.assertEqual(tuple(self.journal.connection.iterdump()), before)
            self.assertIsNone(target_client.Actions.reconcile_refusal(self.actions))
            self.assertFalse(self.journal.effect_not_started(self.operation))
        else:
            # Ordinary admitted retry still records the original positive refusal.
            self.assertTrue(target_client.Actions.reconcile_refusal(self.actions)["not_started"])
            self.assertTrue(self.journal.effect_not_started(self.operation))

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

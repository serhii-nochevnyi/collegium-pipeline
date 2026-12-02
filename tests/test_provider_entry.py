"""Standalone entry performs actual ledger/RPC composition with native-shaped metadata."""

import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_provider_events
import test_provider_store_rpc

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.provider_store_rpc import binding_digest

spec = importlib.util.spec_from_file_location(
    "provider_entry", Path(__file__).resolve().parents[1] / "scripts/provider_events_entry.py"
)
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)


class ProviderEntryTests(unittest.TestCase):
    def setUp(self):
        fixture = test_provider_events.ProviderEventsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture, self.native = fixture, test_provider_store_rpc.NativeFixture(fixture)
        self.root = fixture.directory / "entry"
        self.root.mkdir()
        (self.root / "policy.json").write_text(json.dumps(fixture.policy))
        binding = {
            "automation_id": self.native.helper,
            "approved_digest": binding_digest(
                self.native.rows[self.native.helper], self.native.codes[self.native.helper]
            ),
        }
        (self.root / "store-binding.json").write_text(json.dumps(binding))
        self.state = fixture.directory / "owner-state"
        self.event = {
            "schema_version": "provider-event-service/v1",
            "delivery_id": "service-one",
            "data": {
                "event": "workflow_run",
                "action": "completed",
                "repository": {"id": 123, "full_name": "owner/repo"},
                "payload": {"workflow_run": {"id": 88, "head_sha": "a" * 40}},
            },
        }
        self.environment = {
            "PIPELINE_CONTROL_KEY": "test-key",
            "ARANARIUM_STATE_DIR": str(self.state),
        }
        self.turn(self.event, 20)

    def turn(self, event, number):
        identity = {
            "automation_id": self.fixture.policy["owner"],
            "run_id": "run_" + format(number, "032x"),
            "attempt_id": "att_" + format(number, "032x"),
        }
        self.native.rows[identity["automation_id"]]["running_run_id"] = identity["run_id"]
        self.native.runs[identity["run_id"]] = self.native.run(
            identity["automation_id"], identity["run_id"], identity["attempt_id"], event
        )
        self.environment.update(
            LAP_AUTOMATION_ID=identity["automation_id"],
            LAP_RUN_ID=identity["run_id"],
            LAP_ATTEMPT_ID=identity["attempt_id"],
        )

    def test_ingest_repeat_and_separate_status_preserve_one_receipt_and_one_refetch(self):
        read = Mock(return_value={"head": "b" * 40, "counts": {"checks": 1}})
        with patch("collegium_pipeline.provider_refetch.Reader", return_value=read):
            first = entry.main(self.root, self.environment, self.native, self.event)
            self.turn(self.event, 21)
            repeat = entry.main(self.root, self.environment, self.native, self.event)
            status_event = {"action": "provider-events", "operation": "status"}
            self.turn(status_event, 22)
            status = entry.main(self.root, self.environment, self.native, status_event)
        self.assertEqual(first["provenance"], "manual-service")
        self.assertEqual(first["processed"]["state"], "processed")
        self.assertTrue(repeat["received"]["duplicate"])
        self.assertIsNone(repeat["processed"])
        read.assert_called_once()
        self.assertEqual(status["provenance"], "manual-control")
        self.assertEqual(status["status"]["states"], {"processed": 1})
        self.assertFalse(status["agent_started"])
        self.assertFalse(status["repository_mutated"])

    def test_manual_payload_cannot_impersonate_native_github_ingress(self):
        payload = self.event["data"]
        self.turn(payload, 23)
        with self.assertRaises(PolicyError):
            entry.main(self.root, self.environment, self.native, payload)
        self.assertEqual(self.native.posts, [])
        self.assertFalse(self.state.exists())

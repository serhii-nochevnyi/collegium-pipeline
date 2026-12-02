"""Durable wake-up receipts do not grant delivery authority."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline.credentials import DEV_SERVER
from collegium_pipeline.domain import PolicyError, digest
from collegium_pipeline.provider_events import Ledger, RefetchDeferred
from collegium_pipeline.store import CheckpointError, Journal


class ProviderEventsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.journal = Journal(self.directory / "live.sqlite")
        self.addCleanup(self.journal.close)
        self.now = 1000
        self.policy = {
            "schema_version": "provider-events/v1",
            "server": DEV_SERVER,
            "project_id": "prj_" + "1" * 32,
            "owner": "aut_" + "2" * 32,
            "connection_id": "ghc_platform_app",
            "repository": "owner/repo",
            "repository_id": 123,
            "events": ["workflow_run"],
            "max_receipts": 10,
        }
        self.saved = []
        self.ledger = Ledger(
            self.journal, self.policy, "test-key", self.checkpoint, clock=lambda: self.now
        )

    def checkpoint(self):
        target = sqlite3.connect(self.directory / "saved.sqlite")
        try:
            self.journal.connection.backup(target)
            self.saved.append(target.execute("SELECT state FROM provider_hints").fetchall())
        finally:
            target.close()

    def proof(self, delivery="delivery-1"):
        return contract.signed(
            {
                "schema_version": "provider-hint/v1",
                "policy_digest": digest(self.policy),
                "provider": "github",
                "provenance": "manual-service",
                "delivery_id": delivery,
                "event": "workflow_run",
                "action": "completed",
                "references": {"workflow_run": 1234, "head_sha": "a" * 40},
                "payload_digest": "b" * 64,
                "native_origin": {
                    "automation_id": self.policy["owner"],
                    "run_id": "run-1",
                    "attempt_id": "attempt-1",
                    "item_id": "item-1",
                    "event_digest": "c" * 64,
                },
            },
            "test-key",
        )

    def test_receipt_precedes_refetch_and_duplicates_never_admit_work(self):
        self.ledger.receive(self.proof())

        def read(scope):
            self.assertEqual(self.saved[-1], [("processing",)])
            self.assertNotIn("payload", scope)
            return {"current_head": "d" * 40, "ci": "pending"}

        self.assertEqual(self.ledger.process_one(read)["state"], "processed")
        self.assertTrue(self.ledger.receive(self.proof())["duplicate"])
        self.assertIsNone(self.ledger.process_one(read))
        self.assertEqual(
            self.journal.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0
        )
        self.assertFalse(self.ledger.status()["delivery_authority"])

    def test_failed_checkpoint_is_retried_before_duplicate_ack_or_refetch(self):
        self.ledger.checkpoint = Mock(side_effect=CheckpointError("unavailable"))
        for _ in range(2):
            with self.assertRaises(CheckpointError):
                self.ledger.receive(self.proof())
        self.assertEqual(self.ledger.checkpoint.call_count, 2)
        read = Mock()
        with self.assertRaises(CheckpointError):
            self.ledger.process_one(read)
        read.assert_not_called()
        self.ledger.checkpoint = self.checkpoint
        self.assertTrue(self.ledger.receive(self.proof())["duplicate"])

    def test_restored_processing_lease_can_refetch_after_interruption(self):
        self.ledger.receive(self.proof())
        with self.assertRaises(KeyboardInterrupt):
            self.ledger.process_one(Mock(side_effect=KeyboardInterrupt()))
        restored = Journal(self.directory / "saved.sqlite")
        self.addCleanup(restored.close)

        def checkpoint():
            target = sqlite3.connect(self.directory / "restored-copy.sqlite")
            try:
                restored.connection.backup(target)
            finally:
                target.close()

        ledger = Ledger(restored, self.policy, "test-key", checkpoint, clock=lambda: self.now)
        read = Mock(return_value={"current_head": "e" * 40})
        self.assertIsNone(ledger.process_one(read))
        self.now += 121
        self.assertEqual(ledger.process_one(read)["state"], "processed")
        read.assert_called_once()
        self.assertTrue(ledger.receive(self.proof())["duplicate"])

    def test_retry_after_and_conflicting_redelivery_preserve_receipt(self):
        self.ledger.receive(self.proof())
        read = Mock(side_effect=RefetchDeferred(600))
        self.assertEqual(self.ledger.process_one(read)["state"], "retry")
        self.now += 599
        self.assertIsNone(self.ledger.process_one(read))
        self.now += 1
        read.side_effect = None
        read.return_value = {"current_head": "f" * 40}
        self.assertEqual(self.ledger.process_one(read)["state"], "processed")
        changed = self.proof()["body"]
        changed["references"]["workflow_run"] = 5678
        with self.assertRaises(PolicyError):
            self.ledger.receive(contract.signed(changed, "test-key"))
        self.assertEqual(self.ledger.status()["states"], {"processed": 1})

    def test_out_of_order_hints_refetch_current_state_and_capacity_keeps_witnesses(self):
        policy = dict(self.policy, max_receipts=2)
        self.policy = policy
        ledger = Ledger(self.journal, policy, "test-key", self.checkpoint, clock=lambda: self.now)
        first = self.proof("newer")
        ledger.receive(first)
        current = {"head": "d" * 40, "ci": "pending"}
        read = Mock(side_effect=lambda scope: dict(current))
        ledger.process_one(read)
        ledger.receive(self.proof("older"))
        current.update(head="e" * 40, ci="success")
        result = ledger.process_one(read)
        self.assertEqual(result["observation_digest"], digest(current))
        self.assertEqual(ledger.status()["required_action"], "receipt_capacity_reached")
        with self.assertRaises(PolicyError):
            ledger.receive(self.proof("third"))
        self.assertTrue(ledger.receive(first)["duplicate"])
        self.assertEqual(ledger.status()["retained"], 2)
        self.assertEqual(read.call_count, 2)

    def test_repeated_provider_failure_is_held_with_receipt_preserved(self):
        self.ledger.receive(self.proof())
        read = Mock(side_effect=RefetchDeferred(60))
        for attempt in range(8):
            result = self.ledger.process_one(read)
            if attempt < 7:
                self.assertEqual(result["state"], "retry")
                self.now = self.ledger.status()["next_due"]
        self.assertEqual(result["state"], "held")
        self.assertIsNone(self.ledger.process_one(read))
        self.assertTrue(self.ledger.receive(self.proof())["duplicate"])
        self.assertEqual(read.call_count, 8)

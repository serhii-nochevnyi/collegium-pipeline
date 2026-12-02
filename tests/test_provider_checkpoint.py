"""Independent signed snapshot transport, SQLite cold restore and ambiguous ack replay."""

import json
import sqlite3
import unittest
from unittest.mock import Mock, patch

import test_provider_events

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.provider_checkpoint import Checkpoint, Store, export, packed, verified
from collegium_pipeline.provider_events import Ledger
from collegium_pipeline.store import CheckpointError, Journal


class ProviderCheckpointTests(unittest.TestCase):
    def setUp(self):
        fixture = test_provider_events.ProviderEventsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.identity = {
            "automation_id": fixture.policy["owner"],
            "run_id": "run_" + "3" * 32,
            "attempt_id": "att_" + "4" * 32,
        }
        self.writes = Mock()
        self.store = Store(
            fixture.directory / "independent-store", fixture.policy, "test-key", self.writes
        )
        self.checkpoint = Checkpoint(
            fixture.journal, fixture.policy, "test-key", self.store.exchange, self.identity
        )
        fixture.ledger.checkpoint = self.checkpoint.save
        self.checkpoint.restore()

    def cold(self, name):
        journal = Journal(self.fixture.directory / (name + ".sqlite"))
        self.addCleanup(journal.close)
        checkpoint = Checkpoint(
            journal, self.fixture.policy, "test-key", self.store.exchange, self.identity
        )
        ledger = Ledger(
            journal,
            self.fixture.policy,
            "test-key",
            checkpoint.save,
            clock=lambda: self.fixture.now,
        )
        checkpoint.restore()
        return journal, ledger, checkpoint

    def test_receipt_is_in_independent_store_before_provider_read_and_survives_cold_restore(self):
        self.fixture.ledger.receive(self.fixture.proof())

        def read(scope):
            signed_head = json.loads(self.store.path.read_text())
            self.assertIn("mac", signed_head)
            head = verified(signed_head, "test-key")
            self.assertEqual(self.checkpoint.parent, head["checkpoint"])
            self.writes.assert_called_with(self.identity)
            return {"head": "d" * 40, "ci": "pending"}

        self.fixture.ledger.process_one(read)
        journal, ledger, checkpoint = self.cold("cold-complete")
        self.assertEqual(ledger.status()["states"], {"processed": 1})
        self.assertTrue(ledger.receive(self.fixture.proof())["duplicate"])
        self.assertIsNone(ledger.process_one(Mock()))
        self.assertEqual(self.writes.call_count, 3)
        self.assertEqual(checkpoint.parent, self.checkpoint.parent)
        self.assertEqual(journal.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)

    def test_response_lost_after_commit_reuses_same_snapshot_without_second_write(self):
        original = self.store.exchange
        once = [True]

        def uncertain(proof):
            response = original(proof)
            if proof["body"]["operation"] == "put" and once[0]:
                once[0] = False
                raise OSError("response lost after independent commit")
            return response

        self.checkpoint.exchange = uncertain
        with self.assertRaises(CheckpointError):
            self.fixture.ledger.receive(self.fixture.proof())
        self.assertTrue(self.fixture.ledger.receive(self.fixture.proof())["duplicate"])
        self.assertEqual(self.writes.call_count, 1)
        _, ledger, _ = self.cold("cold-uncertain")
        self.assertEqual(ledger.status()["states"], {"pending": 1})

    def test_interrupted_processing_restores_original_lease_then_refetches_read_only(self):
        self.fixture.ledger.receive(self.fixture.proof())
        with self.assertRaises(KeyboardInterrupt):
            self.fixture.ledger.process_one(Mock(side_effect=KeyboardInterrupt()))
        _, ledger, _ = self.cold("cold-processing")
        read = Mock(return_value={"head": "e" * 40})
        self.assertIsNone(ledger.process_one(read))
        self.fixture.now += 121
        self.assertEqual(ledger.process_one(read)["state"], "processed")
        read.assert_called_once()
        self.assertTrue(ledger.receive(self.fixture.proof())["duplicate"])
        self.assertLess(sum(p.stat().st_size for p in self.store.directory.iterdir()), 500_000)

    def test_stale_snapshot_cannot_replace_the_original_receipt_history(self):
        _, stale_ledger, _ = self.cold("stale")
        self.fixture.ledger.receive(self.fixture.proof())
        with self.assertRaises(CheckpointError):
            stale_ledger.receive(self.fixture.proof("different-delivery"))
        _, restored, _ = self.cold("preserved")
        self.assertTrue(restored.receive(self.fixture.proof())["duplicate"])
        self.assertEqual(restored.status()["retained"], 1)
        self.assertEqual(self.writes.call_count, 1)

    def test_newer_independent_head_restores_over_previous_successful_owner_snapshot(self):
        self.fixture.ledger.receive(self.fixture.proof("older"))
        self.fixture.ledger.process_one(Mock(return_value={"head": "d" * 40}))
        previous = self.fixture.directory / "previous-owner.sqlite"
        target = sqlite3.connect(previous)
        self.fixture.journal.connection.backup(target)
        target.close()
        self.fixture.ledger.receive(self.fixture.proof("newer"))
        with self.assertRaises(KeyboardInterrupt):
            self.fixture.ledger.process_one(Mock(side_effect=KeyboardInterrupt()))
        journal = Journal(previous)
        self.addCleanup(journal.close)
        checkpoint = Checkpoint(
            journal, self.fixture.policy, "test-key", self.store.exchange, self.identity
        )
        ledger = Ledger(
            journal,
            self.fixture.policy,
            "test-key",
            checkpoint.save,
            clock=lambda: self.fixture.now,
        )
        checkpoint.restore()
        self.assertEqual(ledger.status()["states"], {"processed": 1, "processing": 1})
        self.assertTrue(ledger.receive(self.fixture.proof("older"))["duplicate"])
        self.fixture.now += 121
        read = Mock(return_value={"head": "e" * 40})
        self.assertEqual(ledger.process_one(read)["state"], "processed")
        read.assert_called_once()
        self.assertEqual(ledger.status()["states"], {"processed": 2})

    def test_byte_capacity_rolls_back_new_receipt_and_preserves_cold_restore(self):
        ledger = self.fixture.ledger
        ledger.receive(self.fixture.proof())
        before = export(self.fixture.journal, self.fixture.policy, "test-key")
        parent = self.checkpoint.parent
        size = ledger.status()["snapshot_bytes"]["compressed"]
        with patch("collegium_pipeline.provider_checkpoint.MAX_PACKED", size + 1):
            with self.assertRaises(PolicyError):
                ledger.receive(self.fixture.proof("another-delivery"))
        self.assertEqual(export(self.fixture.journal, self.fixture.policy, "test-key"), before)
        self.assertEqual(self.checkpoint.parent, parent)
        _, restored, _ = self.cold("byte-capacity")
        self.assertTrue(restored.receive(self.fixture.proof())["duplicate"])
        self.assertEqual(restored.status()["retained"], 1)

    def test_lease_growth_is_checked_before_provider_read_or_local_commit(self):
        ledger = self.fixture.ledger
        ledger.receive(self.fixture.proof())
        before = export(self.fixture.journal, self.fixture.policy, "test-key")
        size = ledger.status()["snapshot_bytes"]["compressed"]
        read = Mock()
        with patch("collegium_pipeline.provider_checkpoint.MAX_PACKED", size):
            with self.assertRaises(PolicyError):
                ledger.process_one(read)
        read.assert_not_called()
        self.assertEqual(export(self.fixture.journal, self.fixture.policy, "test-key"), before)

    def test_exact_parent_signed_put_cannot_delete_receipt_witness(self):
        self.fixture.ledger.receive(self.fixture.proof())
        before = self.store.path.read_text()
        empty = dict(export(self.fixture.journal, self.fixture.policy, "test-key"), rows=[])
        text, identity = packed(empty)
        with self.assertRaises(PolicyError):
            self.checkpoint.call(
                "put",
                parent=self.checkpoint.parent,
                checkpoint=identity,
                snapshot=text,
                native_identity=self.identity,
            )
        self.assertEqual(self.store.path.read_text(), before)

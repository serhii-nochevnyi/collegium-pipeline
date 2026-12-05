"""Recover a checkpointed direct response without another native POST or grant."""

import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_aggregate_continuations as base

from collegium_pipeline.store import Journal
from collegium_pipeline.transport import RemoteError
from scripts.aggregate import continuation_receipts
from scripts.aggregate.ledger import Denied


class ContinuationReceiptTests(unittest.TestCase):
    fixture = base.AggregateContinuationTests.fixture
    permit = base.AggregateContinuationTests.permit
    setup_flow = base.AggregateContinuationTests.setup_flow
    finish = base.AggregateContinuationTests.finish
    worker = base.AggregateContinuationTests.worker
    jobs = base.AggregateContinuationTests.jobs
    settle = base.AggregateContinuationTests.settle
    prepared = base.AggregateContinuationTests.prepared
    start = base.AggregateContinuationTests.start

    def test_signed_store_snapshot_recovers_direct_receipt_without_live_controller(self):
        f, journal, root, first, second, flow, posts, workers, native, original, route, args = (
            self.prepared()
        )
        with patch.object(
            journal,
            "record_launch",
            side_effect=RemoteError("service cut before launch", unknown_outcome=True),
        ):
            with self.assertRaises(RemoteError):
                self.start(journal, second, route, args)
        self.assertEqual(len(workers), 3)
        self.assertFalse(any(e["kind"] == "launched" for e in journal.events(second)))
        _, checkpoint = f.source_checkpoints.get()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "journal.sqlite3"
        path.write_bytes(base64.b64decode(checkpoint["journal"], validate=True))
        restored = Journal(path)
        self.addCleanup(restored.close)
        self.assertIsNone(getattr(restored, "aggregate_native_controller", None))
        self.assertIsNone(restored.before_effect)
        request = next(
            e["data"]["request"] for e in restored.events(second) if e["kind"] == "dispatch_request"
        )
        # LAP0.302 protocol::turn::view has no agent_id; identity is on the session.
        turn = native[
            "/session/"
            + original["session_id"]
            + "/turns/"
            + next(
                e["data"]["turn_id"]
                for e in journal.events(second)
                if e["kind"] == "continuation_prompt_receipt"
            )
        ]
        self.assertNotIn("agent_id", turn)
        before_rpc = len(posts)
        before = len(f.http.request.call_args_list)
        receipt = continuation_receipts.recover(restored, second, request, f.http)
        self.assertEqual(receipt["session_id"], original["session_id"])
        self.assertNotEqual(receipt["turn_id"], original["turn_id"])
        self.assertEqual(continuation_receipts.recover(restored, second, request, f.http), receipt)
        self.assertEqual(len([e for e in restored.events(second) if e["kind"] == "launched"]), 1)
        self.assertEqual(len(posts), before_rpc)
        self.assertEqual(len(workers), 3)
        self.assertTrue(all(c.args[0] == "GET" for c in f.http.request.call_args_list[before:]))
        self.assertEqual(journal.get(second)["state"], "reconciling")
        self.assertEqual(continuation_receipts.recover(journal, second, request, f.http), receipt)
        self.assertEqual(journal.get(second)["state"], "planning")
        self.assertEqual(len(posts), before_rpc)
        self.assertEqual(len(workers), 3)

    def test_uncaptured_response_is_not_replaced_by_a_matching_native_turn(self):
        f, journal, _, _, second, _, posts, workers, _, _, route, args = self.prepared(lost=True)
        with self.assertRaises(RemoteError):
            self.start(journal, second, route, args)
        request = next(
            e["data"]["request"] for e in journal.events(second) if e["kind"] == "dispatch_request"
        )
        before_rpc = len(posts)
        with self.assertRaisesRegex(Denied, "original_receipt_missing"):
            continuation_receipts.recover(journal, second, request, f.http)
        self.assertEqual(len(posts), before_rpc)
        self.assertEqual(len(workers), 3)
        self.assertFalse(any(e["kind"] == "launched" for e in journal.events(second)))

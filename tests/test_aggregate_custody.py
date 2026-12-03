"""Cold cache and signed envelope contracts, not native deployment acceptance."""

import copy
import json
import sqlite3
import unittest
from uuid import uuid4

from test_aggregate_accounting import policy, request

from scripts.aggregate import custody

KEY = "fixture-private-authority-key"
OWNER = {"project_id": "prj_" + "a" * 32, "automation_id": "aut_" + "b" * 32}
WRITER = {**OWNER, "run_id": "run_" + "c" * 32, "attempt_id": "att_" + "d" * 32}


class AggregateCustodyTests(unittest.TestCase):
    def fixture(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        p = policy()
        ledger = custody.Ledger(c, p)
        root, job, action = request(), str(uuid4()), str(uuid4())
        ledger.reserve(root)
        ledger.prepare_job(root["root"], job, "work", 60)
        ledger.submitted(job, job=True)
        ledger.prepare_write(root["root"], action)
        ledger.submitted(action)
        return c, p, ledger, root, job, action

    def test_cold_restore_preserves_pending_identities_without_new_submission(self):
        _, p, ledger, root, job, action = self.fixture()
        wire = custody.seal(ledger.snapshot(), p, WRITER, KEY)
        restored_db = sqlite3.connect(":memory:")
        self.addCleanup(restored_db.close)
        restored, body = custody.restore(restored_db, wire, p, OWNER, KEY)
        self.assertEqual(body["context"], WRITER)
        self.assertEqual(custody.encoded(restored.snapshot()), custody.encoded(ledger.snapshot()))
        self.assertTrue(restored.reserve(root)["duplicate"])
        self.assertTrue(restored.prepare_job(root["root"], job, "work", 60)["duplicate"])
        self.assertFalse(restored.submitted(job, job=True)["may_submit"])
        self.assertFalse(restored.submitted(action)["may_submit"])
        restored.stop()
        restored.max_bytes = len(custody.encoded(restored.snapshot()))
        restored.usage(root["root"], job, "work", 220)
        restored.settle_write(action, "settled")
        restored.close(root["root"])
        second = custody.seal(
            restored.snapshot(), p, WRITER, KEY, parent=custody.digest(json.loads(wire))
        )
        final_db = sqlite3.connect(":memory:")
        self.addCleanup(final_db.close)
        final, _ = custody.restore(final_db, second, p, OWNER, KEY)
        self.assertTrue(final.stopped())
        self.assertEqual(final.totals("global")["tokens"], 220)
        self.assertEqual(final.totals("global")["active"], 0)
        self.assertTrue(final.usage(root["root"], job, "work", 220)["duplicate"])

    def test_wrong_signature_owner_or_policy_cannot_mutate_existing_cache(self):
        _, p, ledger, _, _, _ = self.fixture()
        wire = custody.seal(ledger.snapshot(), p, WRITER, KEY)
        for changed_policy, owner, key in (
            (p, OWNER, "wrong-key"),
            (p, {**OWNER, "project_id": "prj_" + "e" * 32}, KEY),
            ({**p, "epoch": str(uuid4())}, OWNER, KEY),
        ):
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            with self.assertRaises(custody.Denied):
                custody.restore(db, wire, changed_policy, owner, key)
            self.assertIsNone(
                db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()
            )
        existing = ledger.snapshot()
        with self.assertRaisesRegex(custody.Denied, "cold_restore_requires_empty_cache"):
            custody.restore(ledger.db, wire, p, OWNER, KEY)
        self.assertEqual(ledger.snapshot(), existing)

    def test_missing_reserve_or_closed_root_with_unsettled_job_is_refused(self):
        _, p, ledger, _, _, _ = self.fixture()
        original = json.loads(custody.encoded(ledger.snapshot()))
        missing = copy.deepcopy(original)
        missing["authority_jobs"].pop()
        with self.assertRaisesRegex(custody.Denied, "checkpoint_missing_job_reserve"):
            custody.seal(missing, p, WRITER, KEY)
        premature_close = copy.deepcopy(original)
        premature_close["authority_roots"][0][2] = 1
        with self.assertRaisesRegex(custody.Denied, "checkpoint_job_identity_or_settlement"):
            custody.seal(premature_close, p, WRITER, KEY)

    def test_forward_transition_preserves_identity_usage_and_stop(self):
        _, p, ledger, root, job, action = self.fixture()
        original = json.loads(custody.encoded(ledger.snapshot()))
        ledger.stop()
        ledger.usage(root["root"], job, "work", 220)
        ledger.settle_write(action, "settled")
        ledger.close(root["root"])
        current = json.loads(custody.encoded(ledger.snapshot()))
        custody.forward(original, current, p)
        custody.forward(current, current, p)
        with self.assertRaises(custody.Denied):
            custody.forward(current, original, p)
        removed = copy.deepcopy(current)
        removed["authority_roots"] = []
        removed["authority_jobs"] = []
        removed["authority_effects"] = []
        with self.assertRaisesRegex(custody.Denied, "checkpoint_admission_identity_changed"):
            custody.forward(current, removed, p)
        decreased = copy.deepcopy(current)
        row = next(r for r in decreased["authority_jobs"] if r[2] == job)
        row[5] = "00000000000000000001"
        with self.assertRaises(custody.Denied):
            custody.forward(current, decreased, p)

    def test_wire_rows_and_live_sqlite_rows_compare_without_false_drift(self):
        _, p, ledger, _, _, _ = self.fixture()
        wire = custody.seal(ledger.snapshot(), p, WRITER, KEY)
        decoded = custody.verify(wire, p, OWNER, KEY)["snapshot"]
        custody.forward(decoded, ledger.snapshot(), p)

    def test_restore_failure_rolls_back_schema_and_does_not_prepare_committed_data(self):
        from unittest.mock import Mock

        _, p, ledger, _, _, _ = self.fixture()
        ledger.stop()
        wire = custody.seal(ledger.snapshot(), p, WRITER, KEY)

        class FailingConnection(sqlite3.Connection):
            fail = True

            def executemany(self, sql, rows):
                if self.fail and "authority_jobs" in sql:
                    raise sqlite3.OperationalError("fixture import interruption")
                return super().executemany(sql, rows)

        db = sqlite3.connect(":memory:", factory=FailingConnection)
        self.addCleanup(db.close)
        prepare = Mock(side_effect=RuntimeError("must not prepare an already committed import"))
        with self.assertRaises(sqlite3.OperationalError):
            custody.restore(db, wire, p, OWNER, KEY, prepare=prepare)
        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone())
        db.fail = False
        restored, _ = custody.restore(db, wire, p, OWNER, KEY, prepare=prepare)
        prepare.assert_not_called()
        self.assertTrue(restored.stopped())
        self.assertEqual(restored.snapshot(), ledger.snapshot())

    def test_new_prepared_job_cannot_expand_admitted_stage_reserve(self):
        _, p, ledger, root, _, _ = self.fixture()
        before = json.loads(custody.encoded(ledger.snapshot()))
        after = copy.deepcopy(before)
        slot = next(r for r in after["authority_jobs"] if r[3] == 0 and r[-1] == 0)
        slot[2], slot[4], slot[-1] = str(uuid4()), "00000000000000000061", 1
        custody.checked(after, p)
        with self.assertRaisesRegex(custody.Denied, "checkpoint_new_job_exceeds_stage_reserve"):
            custody.forward(before, after, p)
        self.assertEqual(ledger.record(root["root"])[0]["tokens"]["work"], 60)

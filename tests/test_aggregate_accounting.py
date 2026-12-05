"""Local core contracts only; no native/shared production acceptance claimed."""

import copy
import importlib.util
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

SPEC = importlib.util.spec_from_file_location(
    "aggregate_ledger", Path(__file__).resolve().parents[1] / "scripts/aggregate/ledger.py"
)
CORE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CORE)


def policy():
    return {
        "epoch": str(uuid4()),
        "ceilings": {
            name: {"tokens": 300, "active": 2, "writes": 4}
            for name in ("global", "project:A", "project:B", "repository:R", "epic:E")
        },
        "quality_reserve": {"validation": 20, "review": 20},
        "unknown_cost": "token_only",
        "job_slots": {"work": 2, "validation": 1, "review": 1},
        "write_slots": 2,
    }


def request(project="A"):
    return {
        "root": str(uuid4()),
        "domains": ["global", "project:" + project, "repository:R", "epic:E"],
        "tokens": {"work": 60, "validation": 20, "review": 20},
    }


class AggregateAccountingTests(unittest.TestCase):
    def test_prepared_retirement_is_root_scoped_and_never_retires_a_submission(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        ledger = CORE.Ledger(connection, policy())
        first, second = request(), request("B")
        for value in (first, second):
            ledger.reserve(value)
        queued, submitted = str(uuid4()), str(uuid4())
        ledger.prepare_job(first["root"], queued, "work", 10)
        ledger.prepare_job(second["root"], submitted, "work", 10)
        ledger.submitted(submitted, job=True)
        before = ledger.snapshot()
        for job, root in ((queued, second["root"]), (submitted, second["root"])):
            with self.assertRaisesRegex(CORE.Denied, "prepared_job_not_unsubmitted"):
                ledger.settle_job_absent(job, root=root, prepared_only=True)
            self.assertEqual(ledger.snapshot(), before)
        self.assertFalse(
            ledger.settle_job_absent(queued, root=first["root"], prepared_only=True)["duplicate"]
        )
        self.assertTrue(
            ledger.settle_job_absent(queued, root=first["root"], prepared_only=True)["duplicate"]
        )
        self.assertFalse(ledger.submitted(queued, job=True)["may_submit"])
        ledger.close(first["root"])
        self.assertFalse(ledger.stopped())
        self.assertEqual(
            connection.execute(
                "SELECT status FROM authority_jobs WHERE job=?", (submitted,)
            ).fetchone()[0],
            2,
        )

    def test_domains_share_ceiling_and_keep_validation_review_reserves(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        p = policy()
        p["ceilings"]["global"]["tokens"] = 150
        ledger = CORE.Ledger(c, p)
        first = request()
        receipt = ledger.reserve(first)
        self.assertFalse(receipt["duplicate"])
        self.assertTrue(ledger.reserve(first)["duplicate"])
        with self.assertRaisesRegex(CORE.Denied, "aggregate_admission_exhausted"):
            ledger.reserve(request("B"))
        changed = copy.deepcopy(first)
        changed["tokens"]["work"] = 59
        with self.assertRaisesRegex(CORE.Denied, "canonical_reservation_changed"):
            ledger.reserve(changed)
        changed = request()
        changed["tokens"]["validation"] = 0
        with self.assertRaisesRegex(CORE.Denied, "invalid_canonical_reservation"):
            ledger.reserve(changed)
        self.assertEqual(
            ledger.totals("global"), {"tokens": 100, "active": 0, "writes": 0, "write_reserve": 2}
        )

    def test_emergency_stop_preserves_observation_and_inflight_settlement(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        ledger = CORE.Ledger(c, policy())
        root = request()
        ledger.reserve(root)
        submitted, prepared = str(uuid4()), str(uuid4())
        ledger.prepare_write(root["root"], submitted)
        self.assertTrue(ledger.submitted(submitted)["may_submit"])
        self.assertFalse(ledger.submitted(submitted)["may_submit"])
        ledger.prepare_write(root["root"], prepared)
        job = str(uuid4())
        ledger.prepare_job(root["root"], job, "work", 60)
        ledger.submitted(job, job=True)
        ledger.stop()
        self.assertTrue(ledger.reserve(root)["duplicate"])
        with self.assertRaisesRegex(CORE.Denied, "emergency_stop"):
            ledger.reserve(request("B"))
        with self.assertRaisesRegex(CORE.Denied, "new_write_denied"):
            ledger.submitted(prepared)
        with self.assertRaisesRegex(CORE.Denied, "unsettled_external_actions"):
            ledger.close(root["root"])
        ledger.settle_write(submitted, "settled")
        ledger.settle_write(submitted, "settled")
        ledger.settle_write(prepared, "absent")
        ledger.usage(root["root"], job, "work", 30)
        ledger.close(root["root"])
        self.assertEqual(
            ledger.totals("global"), {"tokens": 30, "active": 0, "writes": 1, "write_reserve": 0}
        )
        with self.assertRaisesRegex(CORE.Denied, "terminal_effect_changed"):
            ledger.settle_write(submitted, "absent")

    def test_usage_overage_is_retained_and_repeat_does_not_double_charge(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        p = policy()
        p["ceilings"]["global"]["tokens"] = 200
        ledger = CORE.Ledger(c, p)
        root, job = request(), str(uuid4())
        ledger.reserve(root)
        ledger.prepare_job(root["root"], job, "work", 60)
        ledger.submitted(job, job=True)
        ledger.usage(root["root"], job, "work", 220)
        self.assertTrue(ledger.usage(root["root"], job, "work", 220)["duplicate"])
        self.assertEqual(ledger.totals("global")["tokens"], 260)
        with self.assertRaisesRegex(CORE.Denied, "terminal_job_changed"):
            ledger.settle_job_absent(job)
        ledger.close(root["root"])
        self.assertEqual(ledger.totals("global")["tokens"], 220)
        with self.assertRaisesRegex(CORE.Denied, "aggregate_admission_exhausted"):
            ledger.reserve(request("B"))
        with self.assertRaisesRegex(CORE.Denied, "verified_usage_changed"):
            ledger.usage(root["root"], job, "work", 1)

    def test_failed_preparation_rolls_back_without_discarding_existing_identities(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        ledger = CORE.Ledger(c, policy())
        first = request()
        ledger.reserve(first)
        before = ledger.snapshot()
        ledger.max_bytes = len(CORE.encoded(before)) + 1
        with self.assertRaisesRegex(CORE.Denied, "aggregate_state_capacity"):
            ledger.reserve(request("B"))
        self.assertEqual(ledger.snapshot(), before)
        with self.assertRaisesRegex(CORE.Denied, "unknown_canonical_root"):
            ledger.record(str(uuid4()))
        other = policy()
        with self.assertRaisesRegex(CORE.Denied, "policy_epoch_change_requires_explicit_migration"):
            CORE.Ledger(c, other)
        self.assertEqual(ledger.snapshot(), before)

    def test_concurrent_local_clients_cannot_both_take_last_global_slot(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ledger.sqlite"
            p = policy()
            p["ceilings"]["global"]["active"] = 1
            c = sqlite3.connect(path)
            CORE.Ledger(c, p)
            c.close()
            barrier = threading.Barrier(2)

            def reserve(project):
                db = sqlite3.connect(path)
                try:
                    ledger = CORE.Ledger(db, p)
                    root = request(project)
                    ledger.reserve(root)
                    barrier.wait(timeout=2)
                    try:
                        ledger.prepare_job(root["root"], str(uuid4()), "work", 10)
                        return "accepted"
                    except CORE.Denied as error:
                        return str(error)
                finally:
                    db.close()

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(reserve, ("A", "B")))
            self.assertCountEqual(results, ["accepted", "aggregate_compute_exhausted"])

    def test_unknown_billed_cost_never_silently_becomes_zero_or_omits_scope(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        p = policy()
        p["unknown_cost"] = "deny_new_work"
        ledger = CORE.Ledger(c, p)
        before = ledger.snapshot()
        with self.assertRaisesRegex(CORE.Denied, "unknown_billed_cost"):
            ledger.reserve(request())
        self.assertEqual(ledger.snapshot(), before)
        missing_scope = request()
        missing_scope["domains"] = ["global"]
        with self.assertRaisesRegex(CORE.Denied, "invalid_canonical_reservation"):
            ledger.reserve(missing_scope)

    def test_pinned_policy_and_preallocated_settlement_at_exact_byte_ceiling(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        p = policy()
        p["ceilings"]["global"]["active"] = 1
        ledger = CORE.Ledger(c, p)
        root, job = request(), str(uuid4())
        ledger.reserve(root)
        p["ceilings"]["global"]["active"] = 99
        view = ledger.policy
        view["ceilings"]["global"]["active"] = 99
        ledger.prepare_job(root["root"], job, "work", 10)
        with self.assertRaisesRegex(CORE.Denied, "aggregate_compute_exhausted"):
            ledger.prepare_job(root["root"], str(uuid4()), "work", 10)
        ledger.max_bytes = len(CORE.encoded(ledger.snapshot()))
        before = ledger.max_bytes
        ledger.submitted(job, job=True)
        with self.assertRaisesRegex(CORE.Denied, "unsettled_external_actions"):
            ledger.close(root["root"])
        ledger.stop()
        ledger.usage(root["root"], job, "work", 220)
        ledger.close(root["root"])
        self.assertEqual(len(CORE.encoded(ledger.snapshot())), before)
        self.assertEqual(ledger.totals("global")["tokens"], 220)

    def test_concurrent_first_open_pins_one_policy_without_unique_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ledger.sqlite"
            p = policy()
            barrier = threading.Barrier(2)

            def first_open(_):
                db = sqlite3.connect(path)
                try:
                    barrier.wait(timeout=2)
                    ledger = CORE.Ledger(db, p)
                    return ledger.policy_digest
                finally:
                    db.close()

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(first_open, range(2)))
            self.assertEqual(results, [CORE.digest(p)] * 2)

    def test_stop_can_settle_proven_absent_job_without_fabricated_usage(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        ledger = CORE.Ledger(c, policy())
        root, job = request(), str(uuid4())
        ledger.reserve(root)
        ledger.prepare_job(root["root"], job, "work", 10)
        ledger.max_bytes = len(CORE.encoded(ledger.snapshot()))
        ledger.stop()
        with self.assertRaisesRegex(CORE.Denied, "new_write_denied"):
            ledger.submitted(job, job=True)
        self.assertFalse(ledger.settle_job_absent(job)["duplicate"])
        self.assertTrue(ledger.settle_job_absent(job)["duplicate"])
        ledger.close(root["root"])
        self.assertEqual(
            ledger.totals("global"), {"tokens": 0, "active": 0, "writes": 0, "write_reserve": 0}
        )
        with self.assertRaisesRegex(CORE.Denied, "job_has_no_submission_intent"):
            ledger.usage(root["root"], job, "work", 0)
        self.assertEqual(
            c.execute("SELECT status FROM authority_jobs WHERE job=?", (job,)).fetchone()[0], 4
        )

    def test_epic_integration_budget_does_not_consume_child_compute_slots(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        p = policy()
        for cap in p["ceilings"].values():
            cap["writes"] = 6
        ledger = CORE.Ledger(c, p)
        parent, a, b = request(), request(), request()
        parent["tokens"]["work"] = 0
        for root in (parent, a, b):
            ledger.reserve(root)
        self.assertEqual(ledger.totals("global")["active"], 0)
        jobs = []
        for root in (a, b):
            job = str(uuid4())
            ledger.prepare_job(root["root"], job, "work", 60)
            ledger.submitted(job, job=True)
            jobs.append((root, job))
        self.assertEqual(ledger.totals("global")["active"], 2)
        with self.assertRaisesRegex(CORE.Denied, "aggregate_compute_exhausted"):
            ledger.prepare_job(parent["root"], str(uuid4()), "validation", 20)
        for root, job in jobs:
            ledger.usage(root["root"], job, "work", 10)
            ledger.close(root["root"])
        self.assertEqual(ledger.totals("global")["tokens"], 60)
        ledger.prepare_job(parent["root"], str(uuid4()), "validation", 20)
        self.assertEqual(ledger.totals("global")["active"], 1)

    def test_epic_template_creates_separate_scopes_without_policy_epoch_change(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        p = policy()
        p["ceilings"]["epic:*"] = p["ceilings"].pop("epic:E")
        p["ceilings"]["epic:*"]["active"] = 1
        ledger = CORE.Ledger(c, p)
        first, second = request(), request("B")
        first["domains"][-1], second["domains"][-1] = "epic:" + str(uuid4()), "epic:" + str(uuid4())
        for root in (first, second):
            ledger.reserve(root)
            ledger.prepare_job(root["root"], str(uuid4()), "work", 10)
        with self.assertRaisesRegex(CORE.Denied, "aggregate_compute_exhausted"):
            ledger.prepare_job(first["root"], str(uuid4()), "work", 10)
        self.assertEqual(ledger.totals("global")["active"], 2)
        self.assertEqual(ledger.totals(first["domains"][-1])["active"], 1)
        self.assertEqual(ledger.policy_digest, CORE.digest(p))

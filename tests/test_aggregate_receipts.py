"""Bounded unresolved receipt retention across native-style producer changes."""

import copy
import json
import unittest
from uuid import uuid4

from test_aggregate_accounting import policy, request
from test_aggregate_commands import command
from test_aggregate_custody import KEY, OWNER, WRITER

from scripts.aggregate import commands, custody, receipts
from scripts.aggregate.ledger import Denied


class AggregateReceiptTests(unittest.TestCase):
    def fixture(self):
        p, root, job = policy(), request(), str(uuid4())
        self.previous, self.records, self.sequence = None, [], 0

        def apply(op):
            self.sequence += 1
            writer = dict(
                WRITER,
                run_id="run_" + f"{self.sequence:032x}",
                attempt_id="att_" + f"{self.sequence:032x}",
            )
            prepared = commands.execute(self.previous, p, OWNER, writer, KEY, op)
            records = receipts.advance(
                self.records, self.previous, prepared, p, OWNER, writer, KEY, op
            )
            self.previous, self.records = prepared["checkpoint"], records
            return prepared

        apply(command("reserve", request=root))
        return p, root, job, apply

    def test_submit_receipt_survives_more_than_native_archive_retention_and_repeat(self):
        p, root, job, apply = self.fixture()
        apply(command("prepare_job", root=root["root"], job=job, stage="work", maximum=20))
        apply(command("submit_job", identity=job))
        original = copy.deepcopy(self.records)
        self.assertEqual(len(original), 1)
        for _ in range(25):
            apply(command("stop"))
        self.assertEqual(self.records, original)
        apply(command("submit_job", identity=job))
        self.assertEqual(self.records, original)
        snapshot = custody.verify(self.previous, p, OWNER, KEY)["snapshot"]
        with self.assertRaisesRegex(Denied, "unresolved_receipt_missing"):
            receipts.checked([], snapshot, p, OWNER, KEY)
        apply(command("usage", root=root["root"], job=job, stage="work", tokens=7))
        self.assertEqual(self.records, [])
        apply(command("close", root=root["root"]))
        self.assertEqual(self.records, [])

    def test_write_receipt_retires_only_after_terminal_ledger_state(self):
        p, root, _, apply = self.fixture()
        action = str(uuid4())
        apply(command("prepare_write", root=root["root"], action=action))
        apply(command("submit_write", identity=action))
        original = copy.deepcopy(self.records)
        damaged = copy.deepcopy(original)
        damaged[0]["receipt"] = damaged[0]["receipt"].replace(
            '"may_submit":true', '"may_submit":false'
        )
        snapshot = custody.verify(self.previous, p, OWNER, KEY)["snapshot"]
        with self.assertRaises(Denied):
            receipts.checked(damaged, snapshot, p, OWNER, KEY)
        apply(command("settle_write", action=action, outcome="settled"))
        self.assertEqual(self.records, [])
        apply(command("submit_write", identity=action))
        self.assertEqual(self.records, [])

    def test_complete_receipt_capacity_is_reserved_at_root_admission(self):
        p = policy()
        p["job_slots"] = {stage: 32 for stage in ("work", "validation", "review")}
        p["write_slots"] = 64
        for ceiling in p["ceilings"].values():
            ceiling["writes"] = 128
        op = command("reserve", request=request())
        prepared = commands.execute(None, p, OWNER, WRITER, KEY, op)
        self.assertEqual(json.loads(prepared["receipt"])["body"]["result"]["status"], "prepared")
        with self.assertRaisesRegex(Denied, "reserve_exhausted"):
            receipts.advance([], None, prepared, p, OWNER, WRITER, KEY, op)
        self.assertFalse(prepared["native_verified"])

    def test_returned_registry_owns_its_command_and_genesis_requires_list(self):
        p, root, job, apply = self.fixture()
        apply(command("prepare_job", root=root["root"], job=job, stage="work", maximum=20))
        op = command("submit_job", identity=job)
        apply(op)
        retained = copy.deepcopy(self.records)
        op["arguments"]["identity"] = str(uuid4())
        self.assertEqual(self.records, retained)
        snapshot = custody.verify(self.previous, p, OWNER, KEY)["snapshot"]
        receipts.checked(self.records, snapshot, p, OWNER, KEY)
        broken = copy.deepcopy(self.records)
        broken[0]["receipt"] = "[]"
        with self.assertRaisesRegex(Denied, "receipt_registry_schema"):
            receipts.checked(broken, snapshot, p, OWNER, KEY)
        reserve = command("reserve", request=request())
        prepared = commands.execute(None, p, OWNER, WRITER, KEY, reserve)
        with self.assertRaisesRegex(Denied, "receipt_registry_schema"):
            receipts.advance(None, None, prepared, p, OWNER, WRITER, KEY, reserve)

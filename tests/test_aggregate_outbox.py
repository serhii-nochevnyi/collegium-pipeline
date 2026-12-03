"""Bounded private outbox across native-history windows; source ACK auth is separate."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from test_aggregate_accounting import policy, request
from test_aggregate_commands import command
from test_aggregate_custody import KEY, OWNER, WRITER

from scripts.aggregate import custody, outbox, state_file
from scripts.aggregate.ledger import Denied


def envelope(root, op):
    return {"id": str(uuid4()), "root": root, "command": op}


def ack(record):
    return {
        "root": record["request"]["root"],
        "request_id": record["request"]["id"],
        "receipt_digest": hashlib.sha256(record["receipt"].encode()).hexdigest(),
    }


class AggregateOutboxTests(unittest.TestCase):
    def decode(self, blob, p):
        return state_file.decode(blob, p, OWNER, KEY)

    def prepare(self, previous, p, op, **kwargs):
        return state_file.prepare(previous, p, OWNER, WRITER, KEY, op, **kwargs)

    def test_unobserved_result_survives_more_than_twenty_following_writers_and_restart(self):
        p, root = policy(), request()
        op = command("reserve", request=root)
        wanted = envelope(root["root"], op)
        blob = self.prepare(None, p, op, request=wanted)
        original = self.decode(blob, p)["responses"][0]
        for n in range(25):
            writer = {
                **WRITER,
                "run_id": "run_" + f"{n + 10:032x}",
                "attempt_id": "att_" + f"{n + 10:032x}",
            }
            blob = state_file.prepare(blob, p, OWNER, writer, KEY, command("status"))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / state_file.NAME
            path.write_bytes(blob)
            restored = state_file.load(temporary, p, OWNER, KEY)
            self.assertEqual(self.decode(restored, p)["responses"], [original])
            self.assertFalse(self.decode(restored, p)["native_verified"])
        self.assertLess(state_file.MAX_FILE + 20_480, 5 * 1024 * 1024)

    def test_next_result_needs_exact_ack_and_ack_does_not_retire_unresolved_grant(self):
        p, root, job = policy(), request(), str(uuid4())
        op = command("reserve", request=root)
        blob = self.prepare(None, p, op, request=envelope(root["root"], op))
        prepare = command("prepare_job", root=root["root"], job=job, stage="work", maximum=20)
        wanted = envelope(root["root"], prepare)
        with self.assertRaisesRegex(Denied, "previous_result_unacknowledged"):
            self.prepare(blob, p, prepare, request=wanted)
        first = self.decode(blob, p)["responses"][0]
        wrong = {**ack(first), "request_id": str(uuid4())}
        with self.assertRaisesRegex(Denied, "ack_identity_differ"):
            self.prepare(blob, p, prepare, request=wanted, verified_acks=[wrong])
        blob = self.prepare(blob, p, prepare, request=wanted, verified_acks=[ack(first)])
        ready = self.decode(blob, p)["responses"][0]
        submit = command("submit_job", identity=job)
        blob = self.prepare(
            blob, p, submit, request=envelope(root["root"], submit), verified_acks=[ack(ready)]
        )
        issued = self.decode(blob, p)
        self.assertEqual(len(issued["registry"]), 1)
        blob = self.prepare(blob, p, command("status"), verified_acks=[ack(issued["responses"][0])])
        observed = self.decode(blob, p)
        self.assertEqual(observed["responses"], [])
        self.assertEqual(observed["registry"], issued["registry"])

    def test_repeated_request_preserves_first_receipt_without_reexecuting_original_command(self):
        p, root = policy(), request()
        op = command("reserve", request=root)
        wanted = envelope(root["root"], op)
        blob = self.prepare(None, p, op, request=wanted)
        before = self.decode(blob, p)
        later = {**WRITER, "run_id": "run_" + "f" * 32, "attempt_id": "att_" + "e" * 32}
        repeated = state_file.prepare(blob, p, OWNER, later, KEY, op, request=wanted)
        after = self.decode(repeated, p)
        self.assertEqual(after["responses"], before["responses"])
        self.assertEqual(after["command"]["operation"], "status")
        self.assertEqual(
            custody.verify(after["checkpoint"], p, OWNER, KEY)["snapshot"],
            custody.verify(before["checkpoint"], p, OWNER, KEY)["snapshot"],
        )

    def test_new_request_identity_can_retry_same_reservation_after_verified_capacity_denial(self):
        p = policy()
        p["ceilings"]["global"]["tokens"] = 100
        first, second = request(), request()
        blob = self.prepare(None, p, command("reserve", request=first))
        op = command("reserve", request=second)
        old = envelope(second["root"], op)
        blob = self.prepare(blob, p, op, request=old)
        denied = self.decode(blob, p)["responses"][0]
        self.assertEqual(json.loads(denied["receipt"])["body"]["result"]["status"], "denied")
        blob = self.prepare(blob, p, command("close", root=first["root"]))
        with self.assertRaisesRegex(Denied, "acknowledged_and_reused"):
            self.prepare(blob, p, op, request=old, verified_acks=[ack(denied)])
        new = envelope(second["root"], op)
        blob = self.prepare(blob, p, op, request=new, verified_acks=[ack(denied)])
        accepted = self.decode(blob, p)["responses"][0]
        self.assertNotEqual(accepted["request"]["id"], old["id"])
        self.assertEqual(json.loads(accepted["receipt"])["body"]["result"]["status"], "prepared")

    def test_closed_root_replies_still_consume_credit_and_overflow_preserves_state(self):
        p, blob = policy(), None
        with tempfile.TemporaryDirectory() as temporary:
            for _ in range(outbox.SLOTS):
                root = request()
                op = command("reserve", request=root)
                next_blob = self.prepare(blob, p, op, request=envelope(root["root"], op))
                state_file.write(temporary, next_blob, p, OWNER, KEY)
                next_blob = self.prepare(next_blob, p, command("close", root=root["root"]))
                state_file.write(temporary, next_blob, p, OWNER, KEY)
                blob = next_blob
            root = request()
            op = command("reserve", request=root)
            with self.assertRaisesRegex(Denied, "response_credit_exhausted"):
                self.prepare(blob, p, op, request=envelope(root["root"], op))
            self.assertEqual(state_file.load(temporary, p, OWNER, KEY), blob)
            records = self.decode(blob, p)["responses"]
            blob = self.prepare(blob, p, command("status"), verified_acks=[ack(records[0])])
            self.assertEqual(len(self.decode(blob, p)["responses"]), outbox.SLOTS - 1)

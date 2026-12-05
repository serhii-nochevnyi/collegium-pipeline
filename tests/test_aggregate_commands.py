"""Prepared command artifacts require native proof, never authorize external effects."""

import copy
import hashlib
import hmac
import json
import unittest
from uuid import uuid4

from test_aggregate_accounting import policy, request
from test_aggregate_custody import KEY, OWNER, WRITER

from scripts.aggregate import commands, custody

ORIGIN = {
    "project_id": "prj_" + "e" * 32,
    "automation_id": "aut_" + "f" * 32,
    "run_id": "run_" + "1" * 32,
    "attempt_id": "att_" + "2" * 32,
}


def command(operation, **arguments):
    return {"operation": operation, "arguments": arguments, "origin": ORIGIN}


class AggregateCommandTests(unittest.TestCase):
    def run_command(self, previous, p, operation):
        prepared = commands.execute(previous, p, OWNER, WRITER, KEY, operation)
        self.assertFalse(prepared["native_verified"])
        body = commands.receipt_checked(
            prepared["receipt"], prepared["checkpoint"], p, WRITER, KEY, operation
        )
        self.assertTrue(body["requires_native_commit"])
        commands.replay_checked(previous, prepared, p, OWNER, WRITER, KEY, operation)
        return prepared["checkpoint"], body["result"]

    def test_prepared_only_absence_has_its_own_typed_receipt_and_replays(self):
        p, root, job = policy(), request(), str(uuid4())
        checkpoint, _ = self.run_command(None, p, command("reserve", request=root))
        checkpoint, _ = self.run_command(
            checkpoint,
            p,
            command("prepare_job", root=root["root"], job=job, stage="work", maximum=10),
        )
        operation = command("absent_job", root=root["root"], job=job, prepared_only=True)
        checkpoint, result = self.run_command(checkpoint, p, operation)
        self.assertEqual(result, {"status": "prepared", "value": {"duplicate": False}})
        checkpoint, result = self.run_command(checkpoint, p, operation)
        self.assertTrue(result["value"]["duplicate"])
        with self.assertRaises(commands.Denied):
            commands.command_checked(
                command("absent_job", root=root["root"], job=job, prepared_only=False)
            )
        commands.command_checked(command("absent_job", job=job))

    def test_prepare_submit_settle_and_repeat_do_not_create_another_permission(self):
        p, root, job = policy(), request(), str(uuid4())
        first = command("reserve", request=root)
        checkpoint, result = self.run_command(None, p, first)
        self.assertFalse(result["value"]["duplicate"])
        checkpoint, result = self.run_command(checkpoint, p, first)
        self.assertTrue(result["value"]["duplicate"])
        checkpoint, _ = self.run_command(
            checkpoint,
            p,
            command("prepare_job", root=root["root"], job=job, stage="work", maximum=60),
        )
        before_submit = checkpoint
        submit = command("submit_job", identity=job)
        checkpoint, result = self.run_command(before_submit, p, submit)
        self.assertTrue(result["value"]["may_submit"])
        checkpoint, result = self.run_command(checkpoint, p, submit)
        self.assertFalse(result["value"]["may_submit"])
        self.assertTrue(result["value"]["must_reconcile"])
        checkpoint, _ = self.run_command(checkpoint, p, command("stop"))
        checkpoint, _ = self.run_command(
            checkpoint, p, command("usage", root=root["root"], job=job, stage="work", tokens=220)
        )
        checkpoint, _ = self.run_command(checkpoint, p, command("close", root=root["root"]))
        final = custody.verify(checkpoint, p, OWNER, KEY)["snapshot"]
        self.assertEqual(final["authority_control"][0][2], 1)
        self.assertEqual(final["authority_roots"][0][2], 1)
        self.assertEqual(
            next(r for r in final["authority_jobs"] if r[2] == job)[5], "00000000000000000220"
        )

    def test_denial_is_a_typed_unchanged_snapshot_not_a_grant(self):
        p = policy()
        p["unknown_cost"] = "deny_new_work"
        op = command("reserve", request=request())
        prepared = commands.execute(None, p, OWNER, WRITER, KEY, op)
        body = commands.receipt_checked(
            prepared["receipt"], prepared["checkpoint"], p, WRITER, KEY, op
        )
        self.assertEqual(body["result"], {"status": "denied", "code": "unknown_billed_cost"})
        self.assertEqual(
            custody.verify(prepared["checkpoint"], p, OWNER, KEY)["snapshot"]["authority_roots"], []
        )

    def test_signed_but_forged_result_and_native_claim_are_rejected_by_exact_replay(self):
        p, root = policy(), request()
        op = command("reserve", request=root)
        prepared = commands.execute(None, p, OWNER, WRITER, KEY, op)
        forged = copy.deepcopy(prepared)
        value = json.loads(forged["receipt"])
        value["body"]["result"] = {"status": "prepared", "value": {"may_submit": True}}
        value["mac"] = hmac.new(
            KEY.encode(), custody.encoded(value["body"]), hashlib.sha256
        ).hexdigest()
        forged["receipt"] = custody.encoded(value)
        with self.assertRaisesRegex(custody.Denied, "command_replay_differ"):
            commands.replay_checked(None, forged, p, OWNER, WRITER, KEY, op)
        prepared["native_verified"] = True
        with self.assertRaises(custody.Denied):
            commands.replay_checked(None, prepared, p, OWNER, WRITER, KEY, op)

    def test_task_cannot_supply_extra_policy_sql_or_select_dynamic_method(self):
        p = policy()
        for op in (
            command("schema"),
            command("stop", policy={}),
            command("close", root=str(uuid4()), sql="DROP TABLE authority_roots"),
        ):
            with self.assertRaisesRegex(custody.Denied, "invalid_typed_command"):
                commands.execute(None, p, OWNER, WRITER, KEY, op)

    def test_malformed_json_values_are_denied_before_ledger_or_sqlite_dispatch(self):
        from unittest.mock import patch

        p = policy()
        for op in (
            command([], ignored=True),
            command("submit_job", identity=["wrong"]),
            command("close", root={"wrong": "type"}),
            command("settle_write", action=str(uuid4()), outcome=[]),
            command("usage", root=str(uuid4()), job=str(uuid4()), stage="work", tokens=True),
            command(
                "reserve", request={"root": str(uuid4()), "domains": [["global"]], "tokens": {}}
            ),
        ):
            with patch.object(commands.sqlite3, "connect") as connect:
                with self.assertRaises(custody.Denied):
                    commands.execute(None, p, OWNER, WRITER, KEY, op)
                connect.assert_not_called()

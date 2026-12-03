"""Native-shaped exchange orchestration; actual deployment remains unproven."""

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import test_aggregate_native_execution as fixtures
from test_aggregate_accounting import request
from test_aggregate_commands import command
from test_aggregate_custody import KEY, WRITER

from scripts.aggregate import actor, custody, state_file
from scripts.aggregate.ledger import Denied


class AggregateActorTests(unittest.TestCase):
    def test_denial_commits_unchanged_ledger_with_current_producer_and_no_grant(self):
        config, event, _, _, _, http = fixtures.AggregateNativeExecutionTests().fixture()
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(
                actor.native_execution.native_state,
                "committed",
                return_value={"state": "no_committed_history", "native_grant": False},
            ),
            patch.object(actor.origin, "authorize", side_effect=Denied("source_not_registered")),
        ):
            result = actor.exchange(Path(temporary), config, WRITER, event, http, KEY, Mock())
            self.assertEqual(result["state"], "denied")
            self.assertEqual(result["denial"], "source_not_registered")
            self.assertFalse(result["native_grant"])
            owner = {k: WRITER[k] for k in ("automation_id", "project_id")}
            blob = state_file.load(temporary, config["policy"], owner, KEY)
            restored = state_file.decode(blob, config["policy"], owner, KEY)
            self.assertEqual(restored["command"]["operation"], "status")
            self.assertEqual(restored["header"]["context"], WRITER)
            snapshot = custody.verify(restored["checkpoint"], config["policy"], owner, KEY)[
                "snapshot"
            ]
            self.assertEqual(snapshot["authority_roots"], [])
            self.assertEqual(snapshot["authority_control"][0][2], 0)

    def test_current_native_person_can_stop_but_other_actor_is_denied(self):
        for kind in ("person", "service"):
            config, event, _, _, run, http = fixtures.AggregateNativeExecutionTests().fixture()
            event = {"action": "aggregate", "operation": "stop"}
            run["item"]["event"]["data"] = copy.deepcopy(event)
            run["started_by"] = {"kind": kind, "id": "usr_" + "0" * 32}
            with (
                tempfile.TemporaryDirectory() as temporary,
                patch.object(
                    actor.native_execution.native_state,
                    "committed",
                    return_value={"state": "no_committed_history", "native_grant": False},
                ),
            ):
                result = actor.exchange(temporary, config, WRITER, event, http, KEY, Mock())
                self.assertEqual(result["state"], "prepared" if kind == "person" else "denied")
                self.assertEqual(result["command_result"]["value"]["stopped"], kind == "person")

    def test_fenced_executor_during_authorization_cannot_write_state(self):
        config, event, row, _, _, http = fixtures.AggregateNativeExecutionTests().fixture()

        def fenced(*_, **options):
            row["running_run_id"] = "run_" + "0" * 32
            raise Denied("source_not_registered")

        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(
                actor.native_execution.native_state,
                "committed",
                return_value={"state": "no_committed_history", "native_grant": False},
            ),
            patch.object(actor.origin, "authorize", side_effect=fenced),
        ):
            with self.assertRaisesRegex(Denied, "not_current"):
                actor.exchange(temporary, config, WRITER, event, http, KEY, Mock())
            self.assertEqual(list(Path(temporary).iterdir()), [])

    def test_final_base_read_cannot_hide_a_fenced_executor(self):
        config, event, row, _, run, http = fixtures.AggregateNativeExecutionTests().fixture()
        calls = 0

        def base(*_):
            nonlocal calls
            calls += 1
            if calls == 2:
                row["running_run_id"] = None
                run["status"] = "cancelled"
            return {"state": "no_committed_history", "native_grant": False}

        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(actor.native_execution.native_state, "committed", side_effect=base),
            patch.object(actor.origin, "authorize", return_value={"native_grant": False}),
        ):
            with self.assertRaisesRegex(Denied, "not_current"):
                actor.exchange(temporary, config, WRITER, event, http, KEY, Mock())
            self.assertEqual(list(Path(temporary).iterdir()), [])

    def test_ledger_denial_keeps_its_original_signed_command(self):
        config, event, _, _, run, http = fixtures.AggregateNativeExecutionTests().fixture()
        event["request"]["command"] = command("submit_job", identity=str(uuid4()))
        run["item"]["event"]["data"] = copy.deepcopy(event)
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(
                actor.native_execution.native_state,
                "committed",
                return_value={"state": "no_committed_history", "native_grant": False},
            ),
            patch.object(actor.origin, "authorize", return_value={"native_grant": False}),
        ):
            result = actor.exchange(temporary, config, WRITER, event, http, KEY, Mock())
            self.assertEqual(result["state"], "denied")
            self.assertEqual(result["denial"], "unknown_logical_action")
            owner = {k: WRITER[k] for k in ("automation_id", "project_id")}
            blob = state_file.load(temporary, config["policy"], owner, KEY)
            self.assertEqual(
                state_file.decode(blob, config["policy"], owner, KEY)["command"],
                event["request"]["command"],
            )

    def test_authorized_reserve_prepares_state_without_native_grant(self):
        config, event, _, _, run, http = fixtures.AggregateNativeExecutionTests().fixture()
        allocation = request()
        event["request"]["root"] = allocation["root"]
        event["request"]["command"] = command("reserve", request=allocation)
        run["item"]["event"]["data"] = copy.deepcopy(event)
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(
                actor.native_execution.native_state,
                "committed",
                return_value={"state": "no_committed_history", "native_grant": False},
            ),
            patch.object(actor.origin, "authorize", return_value={"native_grant": False}),
        ):
            result = actor.exchange(temporary, config, WRITER, event, http, KEY, Mock())
            self.assertEqual(result["state"], "prepared")
            self.assertEqual(result["command_result"]["status"], "prepared")
            self.assertFalse(result["native_grant"])
            self.assertTrue(result["requires_successful_native_commit"])

    def test_changed_negative_source_fence_preserves_unresolved_permit(self):
        config, event, _, _, run, http = fixtures.AggregateNativeExecutionTests().fixture()
        p, root, job = config["policy"], request(), str(uuid4())
        owner = {k: WRITER[k] for k in ("automation_id", "project_id")}
        previous = None
        for op in (
            command("reserve", request=root),
            command("prepare_job", root=root["root"], job=job, stage="work", maximum=60),
            command("submit_job", identity=job),
        ):
            previous = state_file.prepare(previous, p, owner, WRITER, KEY, op)
        before = state_file.decode(previous, p, owner, KEY)
        before_snapshot = custody.verify(before["checkpoint"], p, owner, KEY)["snapshot"]
        event["request"]["root"] = root["root"]
        event["request"]["command"] = command("absent_job", job=job)
        run["item"]["event"]["data"] = copy.deepcopy(event)
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(actor.native_execution, "loaded_base", return_value={"fixture": "same"}),
            patch.object(
                actor.origin, "authorize", return_value={"requires_current_source_head": True}
            ),
            patch.object(
                actor.origin,
                "fence",
                side_effect=Denied("source_checkpoint_changed_before_settlement"),
            ),
        ):
            Path(temporary, state_file.NAME).write_bytes(previous)
            result = actor.exchange(temporary, config, WRITER, event, http, KEY, Mock())
            self.assertEqual(result["state"], "denied")
            self.assertEqual(result["denial"], "source_checkpoint_changed_before_settlement")
            after = state_file.decode(state_file.load(temporary, p, owner, KEY), p, owner, KEY)
            self.assertEqual(after["command"]["operation"], "status")
            self.assertEqual(after["registry"], before["registry"])
            self.assertEqual(
                custody.verify(after["checkpoint"], p, owner, KEY)["snapshot"], before_snapshot
            )

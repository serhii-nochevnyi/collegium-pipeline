"""Original command holds survive real signed source restore; no native grants."""

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from test_aggregate_accounting import policy, request
from test_aggregate_bindings import NATIVE, binding
from test_aggregate_custody import OWNER
from test_checkpoint_delta import Rpc

from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import Task
from collegium_pipeline.recovery import Checkpoints, WriteAhead, restore_checkpoint
from collegium_pipeline.store import CheckpointError, Journal
from scripts.aggregate import client_hold
from scripts.aggregate.ledger import Denied


class AggregateClientHoldTests(unittest.TestCase):
    def test_legacy_request_table_requires_explicit_migration_before_any_effect_guard(self):
        _, journal, _, held, command, _, _, p, authority = self.fixture()
        journal.connection.execute(
            "CREATE TABLE aggregate_client_requests "
            "(request_digest TEXT PRIMARY KEY, root TEXT, document TEXT, state INTEGER, "
            "item_id TEXT, native_run TEXT)"
        )
        journal.connection.commit()
        before = journal.before_effect
        with self.assertRaisesRegex(Denied, "uuid_protocol_requires_migration"):
            client_hold.Holds(journal, authority, p, OWNER["project_id"], command["origin"])
        self.assertIs(journal.before_effect, before)
        self.assertIsNone(client_hold.pending(journal, "unused"))

    def fixture(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        state = folder / "state"
        state.mkdir()
        rpc = Rpc(folder / "remote", owner=NATIVE["automation_id"], project="project")
        config = {**rpc.config, "repository": "org/repo"}
        checkpoints = Checkpoints(config, rpc, rpc.key)
        journal = Journal(state / "journal.sqlite3")
        self.addCleanup(journal.close)
        root = journal.admit(
            Task("text", "fixture", "org/repo", "fixture", "fixture"), config_digest(config)
        )
        journal.before_effect = WriteAhead(
            config, journal, state / "artifacts", checkpoints, NATIVE
        ).save
        p, writer = policy(), {"project_id": "prj_" + "e" * 32, **NATIVE}
        authority = binding(p)
        held = client_hold.Holds(journal, authority, p, OWNER["project_id"], writer)
        reserve = request()
        reserve["root"] = root
        command = {"operation": "reserve", "arguments": {"request": reserve}, "origin": writer}
        return folder, journal, root, held, command, checkpoints, config, p, authority

    def test_submit_once_and_repeated_pending_begin_never_mutates_or_authorizes(self):
        _, journal, root, held, command, *_ = self.fixture()
        started = held.begin(root, command)
        prepared = held.prepare_submission(root, started["request_digest"])
        wire = prepared["payload"]["data"]["request"]
        self.assertEqual(wire["root"], root)
        self.assertEqual(wire["command"], command)
        self.assertEqual(client_hold.pending(journal, root)["document"]["request"], wire)
        self.assertTrue(prepared["may_post"])
        self.assertFalse(prepared["native_grant"])
        before = journal.events(root)
        self.assertEqual(held.begin(root, command)["state"], "held")
        self.assertFalse(held.prepare_submission(root, started["request_digest"])["may_post"])
        self.assertEqual(journal.events(root), before)
        different = copy.deepcopy(command)
        different["operation"], different["arguments"] = "status", {}
        with self.assertRaisesRegex(Denied, "unresolved_command"):
            held.begin(root, different)

    def test_hold_fences_worker_effects_but_tick_status_and_other_root_remain_possible(self):
        _, journal, root, held, command, *_ = self.fixture()
        held.begin(root, command)
        worker = journal.admit(
            Task("text", root + ":0:planning:0", "org/repo", "worker", "worker"),
            journal.get(root)["config_digest"],
            purpose="delivery_worker",
        )
        with self.assertRaisesRegex(CheckpointError, "still_held"):
            journal.checkpoint({"kind": "session_create", "run_id": worker, "intent": "same"})
        journal.checkpoint({"kind": "tick", "run_id": root})
        other = journal.admit(
            Task("text", "other", "org/repo", "other", "other"), journal.get(root)["config_digest"]
        )
        self.assertIsNone(client_hold.pending(journal, other))
        journal.checkpoint({"kind": "tick", "run_id": other})

    def test_native_receipt_and_original_command_survive_signed_checkpoint_cold_restore(self):
        folder, journal, root, held, command, checkpoints, config, p, authority = self.fixture()
        started = held.begin(root, command)
        held.prepare_submission(root, started["request_digest"])
        held.record_receipt(
            root,
            started["request_digest"],
            item_id="itm_" + "1" * 19 + "_" + "1" * 12,
            native_run="run_" + "2" * 32,
        )
        recovered = folder / "restored"
        recovered.mkdir()
        native_http = Mock()
        native_http.request.return_value = (
            {
                "id": NATIVE["run_id"],
                "automation_id": NATIVE["automation_id"],
                "status": "failed",
                "started_at": 1,
                "item": {"event": {"data": {"action": "deliver"}}},
                "attempts": [{"id": NATIVE["attempt_id"], "n": 1, "status": "failed"}],
            },
            {},
        )
        restore_checkpoint(config, recovered, checkpoints, native_http, Mock())
        restored = Journal(recovered / "journal.sqlite3")
        self.addCleanup(restored.close)
        current = {**NATIVE, "run_id": "run_" + "3" * 32, "attempt_id": "att_" + "4" * 32}
        restored.before_effect = WriteAhead(
            config, restored, recovered / "artifacts", checkpoints, current
        ).save
        writer = {"project_id": command["origin"]["project_id"], **current}
        resumed = client_hold.Holds(restored, authority, p, OWNER["project_id"], writer)
        pending = client_hold.pending(restored, root)
        self.assertEqual(pending["document"]["request"]["command"], command)
        self.assertEqual(pending["native_run"], "run_" + "2" * 32)
        self.assertFalse(resumed.prepare_submission(root, started["request_digest"])["may_post"])
        with self.assertRaisesRegex(Denied, "receipt_changed"):
            resumed.record_receipt(root, started["request_digest"], native_run="run_" + "5" * 32)

    def test_conflicting_native_receipts_cannot_overwrite_first_committed_identity(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        _, journal, root, held, command, checkpoints, config, p, authority = self.fixture()
        started = held.begin(root, command)
        held.prepare_submission(root, started["request_digest"])
        barrier = threading.Barrier(2)
        database = journal.connection.execute("PRAGMA database_list").fetchone()[2]

        def record(n):
            own = Journal(database)
            try:
                own.before_effect = WriteAhead(
                    config, own, Path(database).parent / "artifacts", checkpoints, NATIVE
                ).save
                client = client_hold.Holds(
                    own, authority, p, OWNER["project_id"], command["origin"]
                )
                barrier.wait(timeout=5)
                try:
                    client.record_receipt(
                        root,
                        started["request_digest"],
                        item_id="itm_" + "1" * 19 + "_" + str(n) * 12,
                    )
                    return "accepted", n
                except Denied as error:
                    return str(error), n
            finally:
                own.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(record, (1, 2)))
        accepted = [n for status, n in results if status == "accepted"]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(
            [status for status, _ in results].count("aggregate_rpc_receipt_changed"), 1
        )
        self.assertEqual(
            client_hold.pending(journal, root)["item_id"],
            "itm_" + "1" * 19 + "_" + str(accepted[0]) * 12,
        )

    def test_request_uuid_is_unique_across_roots_and_observed_history(self):
        _, journal, root, held, command, *_ = self.fixture()
        wanted = "1" * 8 + "-1111-4111-8111-" + "1" * 12
        started = held.begin(root, command, request_id=wanted)
        other = journal.admit(
            Task("text", "other", "org/repo", "other", "other"), journal.get(root)["config_digest"]
        )
        different = {"operation": "status", "arguments": {}, "origin": command["origin"]}
        with self.assertRaisesRegex(Denied, "uuid_changed"):
            held.begin(other, different, request_id=wanted)
        held.prepare_submission(root, started["request_digest"])
        journal.connection.execute(
            "UPDATE aggregate_client_requests SET state=2 WHERE root=?", (root,)
        )
        journal.connection.commit()
        with self.assertRaisesRegex(Denied, "uuid_changed"):
            held.begin(root, different, request_id=wanted)
        with self.assertRaisesRegex(Denied, "already_observed"):
            held.begin(root, command, request_id=wanted)
        self.assertEqual(
            journal.connection.execute(
                "SELECT COUNT(*) FROM aggregate_client_requests WHERE request_id=?", (wanted,)
            ).fetchone()[0],
            1,
        )

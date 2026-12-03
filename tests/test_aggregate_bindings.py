"""Explicit trust anchor and real signed store restore; no native deployment."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from test_aggregate_accounting import policy
from test_aggregate_custody import OWNER
from test_checkpoint_delta import Rpc

from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import Task
from collegium_pipeline.recovery import Checkpoints, WriteAhead, restore_checkpoint
from collegium_pipeline.store import Journal
from scripts.aggregate import bindings
from scripts.aggregate.ledger import Denied, digest
from scripts.aggregate.origin import DEV

NATIVE = {
    "automation_id": "aut_" + "d" * 32,
    "run_id": "run_" + "e" * 32,
    "attempt_id": "att_" + "f" * 32,
}


def binding(p):
    return {
        "schema_version": "aggregate-authority-binding/v1",
        "server": DEV,
        "authority": {**OWNER, "approved_digest": "a" * 64},
        "epoch": p["epoch"],
        "policy_digest": digest(p),
    }


class AggregateBindingTests(unittest.TestCase):
    def test_explicit_anchor_survives_real_signed_checkpoint_cold_restore(self):
        p, value = policy(), None
        value = binding(p)
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            state = folder / "state"
            state.mkdir()
            rpc = Rpc(folder / "remote", owner=NATIVE["automation_id"], project="project")
            config = {**rpc.config, "repository": "org/repo"}
            checkpoints = Checkpoints(config, rpc, rpc.key)
            journal = Journal(state / "journal.sqlite3")
            root = journal.admit(
                Task("text", "fixture", "org/repo", "fixture", "fixture"), config_digest(config)
            )
            journal.before_effect = WriteAhead(
                config, journal, state / "artifacts", checkpoints, NATIVE
            ).save
            loaded = bindings.from_environment(
                {bindings.VARIABLE: json.dumps(value)}, p, OWNER["project_id"]
            )
            result = bindings.pin(journal, root, loaded, p, OWNER["project_id"], NATIVE)
            self.assertFalse(result["duplicate"])
            self.assertFalse(result["native_grant"])
            self.assertEqual(result["checkpoint"], checkpoints.head()["checkpoint"])
            journal.close()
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
            current = {**NATIVE, "run_id": "run_" + "1" * 32, "attempt_id": "att_" + "2" * 32}
            restored.before_effect = WriteAhead(
                config, restored, recovered / "artifacts", checkpoints, current
            ).save
            self.assertTrue(
                bindings.pin(restored, root, value, p, OWNER["project_id"], current)["duplicate"]
            )
            changed = copy.deepcopy(value)
            changed["authority"]["approved_digest"] = "b" * 64
            with self.assertRaisesRegex(Denied, "requires_migration"):
                bindings.pin(restored, root, changed, p, OWNER["project_id"], current)
            self.assertEqual(
                sum(e["kind"] == "aggregate_binding_pinned" for e in restored.events(root)), 1
            )

    def test_missing_wrong_environment_or_changed_policy_never_selects_an_authority(self):
        p = policy()
        for env in ({}, {bindings.VARIABLE: "[]"}):
            with self.assertRaises(Denied):
                bindings.from_environment(env, p, OWNER["project_id"])
        value = binding(p)
        value["server"] = "https://agentic-platform.infrateam.xyz"
        with self.assertRaisesRegex(Denied, "scope_differ"):
            bindings.from_environment(
                {bindings.VARIABLE: json.dumps(value)}, p, OWNER["project_id"]
            )
        value = binding(p)
        p["ceilings"]["global"]["tokens"] += 1
        with self.assertRaisesRegex(Denied, "scope_differ"):
            bindings.from_environment(
                {bindings.VARIABLE: json.dumps(value)}, p, OWNER["project_id"]
            )

    def test_missing_and_noop_checkpoint_hooks_never_return_usable_pin(self):
        p = policy()
        with tempfile.TemporaryDirectory() as temporary:
            journal = Journal(Path(temporary) / "source.sqlite")
            self.addCleanup(journal.close)
            root = journal.admit(
                Task("text", "fixture", "org/repo", "fixture", "fixture"), "config"
            )
            with self.assertRaisesRegex(Denied, "requires_write_ahead"):
                bindings.pin(journal, root, binding(p), p, OWNER["project_id"], NATIVE)
            journal.before_effect = lambda _: None
            with self.assertRaisesRegex(Denied, "no_fresh_durable"):
                bindings.pin(journal, root, binding(p), p, OWNER["project_id"], NATIVE)

    def test_pin_cannot_checkpoint_an_uncommitted_outer_transaction(self):
        p = policy()
        with tempfile.TemporaryDirectory() as temporary:
            journal = Journal(Path(temporary) / "source.sqlite")
            self.addCleanup(journal.close)
            root = journal.admit(
                Task("text", "fixture", "org/repo", "fixture", "fixture"), "config"
            )
            journal.before_effect = lambda _: None
            with journal.transaction():
                with self.assertRaisesRegex(Denied, "idle_canonical_root"):
                    bindings.pin(journal, root, binding(p), p, OWNER["project_id"], NATIVE)

"""Incremental wire, real signed handler, quota refusal and cached recovery."""

import base64
import copy
import json
import random
import runpy
import sqlite3
import tempfile
import unittest
from pathlib import Path

from collegium_pipeline import checkpoint_codec as cc
from collegium_pipeline.artifacts import Artifacts
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.native_broker import binding_digest
from collegium_pipeline.recovery import Checkpoints, mac
from collegium_pipeline.transport import RemoteError

ROOT = Path(__file__).resolve().parents[1]
HANDLE = runpy.run_path(str(ROOT / "scripts/recovery_store.py"))["handle"]


class Rpc:
    def __init__(self, directory):
        self.directory, self.key = directory, "test-only-checkpoint-key"
        self.rows, self.calls, self.lose = [], [], False
        self.row = {
            "project_id": "project",
            "status": "paused",
            "triggers": [],
            "target": {
                "kind": "script",
                "secrets": ["project/PIPELINE_CONTROL_KEY"],
                "repositories": [],
                "mcp_servers": [],
                "variables": [],
            },
        }
        self.code = {
            "current": {
                "files": {
                    "recovery_store.py": (ROOT / "scripts/recovery_store.py").read_text(),
                    "checkpoint_codec.py": (
                        ROOT / "src/collegium_pipeline/checkpoint_codec.py"
                    ).read_text(),
                    "recovery_scope.json": '{"owner":"aut_owner"}',
                }
            }
        }
        self.config = {
            "project_id": "project",
            "recovery_store": {
                "automation_id": "aut_store",
                "owner": "aut_owner",
                "approved_digest": binding_digest(self.row, self.code),
            },
        }

    def request(self, method, path, payload=None):
        if method == "POST":
            event = payload["data"]
            self.calls.append(event["action"])
            result = HANDLE(event, self.directory, "aut_owner", self.key)
            rid = "run_" + str(len(self.rows))
            self.rows.insert(
                0,
                {
                    "id": rid,
                    "status": "succeeded",
                    "output_cut": False,
                    "output_tail": json.dumps({**result, "mac": mac(result, self.key)}),
                    "item": {"event": {"data": event}},
                },
            )
            if self.lose:
                self.lose = False
                raise RemoteError("Lost accepted response", unknown_outcome=True)
            return {"run": {"id": rid}}, {}
        if path.endswith("/code"):
            return self.code, {}
        if "?limit=" in path:
            return {"runs": self.rows}, {}
        if "/runs/" in path:
            return next(r for r in self.rows if r["id"] == path.rsplit("/", 1)[1]), {}
        return self.row, {}


class CheckpointDeltaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.rpc = Rpc(self.path / "store")
        self.client = Checkpoints(self.rpc.config, self.rpc, self.rpc.key)
        self.artifact = {"observation": "bounded original evidence"}
        self.value = {
            "schema_version": "checkpoint/v1",
            "identity": {"run_id": "run_original"},
            "config_digest": "a" * 64,
            "operation": {"kind": "tick", "run_id": "root"},
            "journal": base64.b64encode(random.Random(1).randbytes(500_000)).decode(),
            "artifacts": {cc.sha(cc.canonical(self.artifact)): self.artifact},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_changed_block_and_new_artifact_use_one_authenticated_apply(self):
        first = self.client.put(self.value, None)
        changed = copy.deepcopy(self.value)
        data = bytearray(base64.b64decode(changed["journal"]))
        data[9000] ^= 1
        changed["journal"] = base64.b64encode(data).decode()
        obj = {"result": "new"}
        changed["artifacts"][cc.sha(cc.canonical(obj))] = obj
        start = len(self.rpc.calls)
        second = self.client.put(changed, first)
        self.assertEqual(self.rpc.calls[start:], ["apply"])
        self.assertLess(
            self.client.metrics["transferred_bytes"] - len(cc.pack(cc.delta(self.value))), 8000
        )
        self.assertEqual(self.client.get(), (second, changed))
        self.assertNotEqual(first, second)

    def test_lost_commit_ack_is_observed_without_another_apply(self):
        first = self.client.put(self.value, None)
        changed = copy.deepcopy(self.value)
        changed["identity"]["run_id"] = "run_next"
        self.rpc.lose = True
        before = self.rpc.calls.count("apply")
        second = self.client.put(changed, first)
        self.assertEqual(self.rpc.calls.count("apply") - before, 1)
        self.assertEqual(self.client.head()["checkpoint"], second)
        self.assertEqual(self.client.put(changed, second), second)
        self.assertEqual(self.rpc.calls.count("apply") - before, 1)

    def test_stale_parent_and_oversize_refuse_without_losing_head(self):
        first = self.client.put(self.value, None)
        with self.assertRaises(PolicyError):
            self.client.put(self.value, "0" * 64)
        changed = copy.deepcopy(self.value)
        changed["journal"] = base64.b64encode(random.Random(7).randbytes(4_000_000)).decode()
        with self.assertRaisesRegex(PolicyError, "state_budget_exceeded"):
            self.client.put(changed, first)
        self.assertEqual(self.client.get(), (first, self.value))

    def test_cached_journal_and_artifacts_restore_only_missing_blocks(self):
        database = self.path / "source.sqlite3"
        db = sqlite3.connect(database)
        db.execute("CREATE TABLE data(id INTEGER PRIMARY KEY, body BLOB)")
        db.executemany(
            "INSERT INTO data(body) VALUES(?)",
            [(random.Random(n).randbytes(8000),) for n in range(100)],
        )
        db.commit()
        db.close()
        old = copy.deepcopy(self.value)
        old["journal"] = base64.b64encode(database.read_bytes()).decode()
        first = self.client.put(old, None)
        cache = self.path / "cache"
        cache.mkdir()
        (cache / "journal.sqlite3").write_bytes(database.read_bytes())
        Artifacts(cache / "artifacts").put(self.artifact)
        db = sqlite3.connect(database)
        db.execute("UPDATE data SET body=? WHERE id=1", (b"changed",))
        db.commit()
        db.close()
        new = copy.deepcopy(old)
        new["journal"] = base64.b64encode(database.read_bytes()).decode()
        second = self.client.put(new, first)
        observer = Checkpoints(self.rpc.config, self.rpc, self.rpc.key, cache_dir=cache)
        self.assertEqual(observer.get(), (second, new))
        self.assertLess(observer.metrics["transferred_bytes"], 20_000)

    def test_corrupt_delta_or_changed_artifact_never_advances_head(self):
        first = self.client.put(self.value, None)
        changed = copy.deepcopy(self.value)
        changed["artifacts"][next(iter(changed["artifacts"]))] = {"forged": True}
        with self.assertRaises(ValueError):
            self.client.put(changed, first)
        self.assertEqual(self.client.head()["checkpoint"], first)

    def test_wrong_block_length_and_missing_base_objects_are_refused(self):
        patch = cc.delta(self.value)
        patch["pages"]["0"] = base64.b64encode(b"short").decode()
        with self.assertRaisesRegex(ValueError, "journal block"):
            cc.apply({}, patch)
        patch = cc.delta(self.value, cc.index(self.value))
        with self.assertRaises(ValueError):
            cc.apply({}, patch)

    def test_multipart_retry_recovers_original_begin_and_prunes_to_one_head(self):
        self.rpc.lose = True
        first = self.client.put(self.value, None)
        self.assertEqual(self.rpc.calls.count("delta_begin"), 1)
        self.assertGreater(self.rpc.calls.count("delta_chunk"), 1)
        changed = copy.deepcopy(self.value)
        changed["identity"]["run_id"] = "run_second"
        second = self.client.put(changed, first)
        root = self.path / "store/delivery"
        self.assertEqual({p.name for p in root.iterdir() if p.is_dir()}, {second})
        self.assertFalse((root / "delta-pending.json").exists())
        self.assertEqual(self.client.get(), (second, changed))

    def test_interrupted_multipart_and_corrupt_finish_keep_committed_head(self):
        first = self.client.put(self.value, None)
        changed = copy.deepcopy(self.value)
        changed["identity"]["run_id"] = "run_second"
        stream = cc.pack(cc.delta(changed, cc.index(self.value)))
        full = cc.pack(changed)
        fields = {
            "checkpoint": cc.sha(full),
            "parent": first,
            "full_size": len(full),
            "size": len(stream),
            "transfer_digest": cc.sha(stream),
        }
        self.client.call("delta_begin", **fields)
        self.assertEqual(self.client.get(), (first, self.value))
        corrupt = bytes([stream[0] ^ 1]) + stream[1:]
        self.client.call(
            "delta_chunk",
            checkpoint=fields["checkpoint"],
            parent=first,
            index=0,
            data=base64.b64encode(corrupt).decode(),
        )
        with self.assertRaisesRegex(ValueError, "hash differs"):
            self.client.call("delta_finish", checkpoint=fields["checkpoint"], parent=first)
        self.assertEqual(self.client.get(), (first, self.value))

    def test_large_delta_uses_full_upload_without_raising_storage_limit(self):
        value = copy.deepcopy(self.value)
        value["journal"] = base64.b64encode(random.Random(41).randbytes(1_650_000)).decode()
        first = self.client.put(value, None)
        changed = copy.deepcopy(value)
        changed["journal"] = base64.b64encode(random.Random(42).randbytes(1_650_000)).decode()
        second = self.client.put(changed, first)
        self.assertGreaterEqual(self.client.metrics.get("full_fallbacks", 0), 1)
        self.assertIn("begin", self.rpc.calls)
        self.assertEqual(self.client.get(), (second, changed))
        self.assertLess(
            sum(p.stat().st_size for p in (self.path / "store").rglob("*") if p.is_file()),
            cc.STATE_BUDGET,
        )

    def test_long_history_compression_preserves_legacy_and_full_evidence(self):
        value = copy.deepcopy(self.value)
        context = base64.b64encode(random.Random(55).randbytes(100_000)).decode()
        for n in range(15):
            artifact = {"context": context, "ordinal": n}
            value["artifacts"][cc.sha(cc.canonical(artifact))] = artifact
        old = cc.pack(value, legacy=True)
        new = cc.pack(value)
        self.assertLess(len(new), len(old) // 2)
        self.assertEqual(cc.unpack(old), value)
        self.assertEqual(cc.unpack(new), value)

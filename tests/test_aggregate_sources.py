"""Fixed DEV archive capture with native-shaped metadata, no grant proof."""

import base64
import copy
import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_aggregate_native_state as fixtures

from scripts.aggregate import origin, sources
from scripts.aggregate.ledger import Denied


class AggregateSourceTests(unittest.TestCase):
    def fixture(self, *, payload_owner=None):
        http, binding, row, code, _, versions = fixtures.AggregateNativeStateTests().fixture()
        http.fixture_versions = versions
        http.headers = {"X-Api-Key": "fixture-only"}
        row["target"]["secrets"] = ["project/PIPELINE_CONTROL_KEY"]
        binding["approved_digest"] = origin.binding_digest(row, code)
        owner = "aut_" + "f" * 32
        source = {
            "automation_id": owner,
            "project_id": binding["project_id"],
            "namespace": "delivery",
            "recovery_store": {
                "automation_id": binding["automation_id"],
                "approved_digest": binding["approved_digest"],
                "owner": owner,
            },
        }
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        db = sqlite3.connect(folder / "journal.sqlite")
        db.execute("CREATE TABLE fixture(id)")
        db.commit()
        db.close()
        journal = (folder / "journal.sqlite").read_bytes()
        snapshot = {
            "schema_version": "checkpoint/v2",
            "identity": {"automation_id": payload_owner or owner},
            "journal": base64.b64encode(journal).decode(),
        }
        packed = zlib.compress(json.dumps(snapshot).encode())
        checkpoint = hashlib.sha256(packed).hexdigest()
        tar_path = folder / "fixture.tar"
        with tarfile.open(tar_path, "w") as archive:
            for path, data in (
                (
                    "checkpoints/delivery/head.json",
                    json.dumps({"size": len(packed), "checkpoint": checkpoint}).encode(),
                ),
                ("checkpoints/delivery/" + checkpoint + "/0", packed),
            ):
                member = tarfile.TarInfo(path)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))

        def download(argv, **kwargs):
            self.assertEqual(argv[0], "curl")
            self.assertNotIn("--location", argv)
            self.assertNotIn("fixture-only", " ".join(argv))
            self.assertIn("/state?version=2", kwargs["input"])
            shutil.copyfile(tar_path, argv[argv.index("--output") + 1])
            return SimpleNamespace(returncode=0)

        return source, http, row, journal, download

    def test_exact_pinned_native_store_archive_captures_journal_with_gets_only(self):
        source, http, _, journal, download = self.fixture()
        with patch.object(sources.subprocess, "run", side_effect=download):
            data, evidence = sources.read_snapshot(source, http)
        self.assertEqual(data, journal)
        self.assertEqual(evidence["state"], "captured")
        self.assertEqual(evidence["store"], source["recovery_store"]["automation_id"])
        self.assertFalse(evidence["native_grant"])
        self.assertTrue(all(call.args[0] == "GET" for call in http.request.call_args_list))

    def test_archive_from_another_owner_or_changed_store_is_not_evidence(self):
        source, http, row, _, download = self.fixture(payload_owner="aut_" + "0" * 32)
        with patch.object(sources.subprocess, "run", side_effect=download):
            with self.assertRaisesRegex(Denied, "owner_differ"):
                sources.read_snapshot(source, http)
        row["target"]["repositories"] = ["foreign"]
        with self.assertRaisesRegex(Denied, "owner_or_code_differ"):
            sources.read_snapshot(source, http)

    def test_failed_download_is_denied_without_empty_authority_fallback(self):
        source, http, *_ = self.fixture()
        with patch.object(sources.subprocess, "run", return_value=SimpleNamespace(returncode=28)):
            with self.assertRaisesRegex(Denied, "capture_failed"):
                sources.read_snapshot(source, http)

    def test_rollback_during_archive_download_is_not_captured_evidence(self):
        source, http, _, _, download = self.fixture()

        def rolled_back(argv, **kwargs):
            result = download(argv, **kwargs)
            versions = http.fixture_versions
            old = copy.deepcopy(versions["versions"][0])
            old.update(version=1, is_current=True)
            versions["versions"][0]["is_current"] = False
            versions["versions"].append(old)
            versions["current"] = 1
            return result

        with patch.object(sources.subprocess, "run", side_effect=rolled_back):
            with self.assertRaisesRegex(Denied, "rollback"):
                sources.read_snapshot(source, http)

    def test_download_timeout_is_a_typed_unavailable_evidence_result(self):
        source, http, *_ = self.fixture()
        with patch.object(
            sources.subprocess, "run", side_effect=subprocess.TimeoutExpired("curl", 5)
        ):
            with self.assertRaisesRegex(Denied, "checkpoint_unavailable"):
                sources.read_snapshot(source, http)

    def test_negative_fact_capture_cannot_use_an_older_head_while_store_advances(self):
        source, http, _, _, download = self.fixture()

        def advanced(argv, **kwargs):
            result = download(argv, **kwargs)
            versions = http.fixture_versions
            versions["versions"][0]["version"] = 3
            versions["current"] = 3
            return result

        with patch.object(sources.subprocess, "run", side_effect=advanced):
            with self.assertRaisesRegex(Denied, "source_checkpoint_head_changed"):
                sources.read_snapshot(source, http, require_current=True)

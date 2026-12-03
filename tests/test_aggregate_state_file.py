"""Local atomic state and bounded framing; native commit acceptance is separate."""

import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from test_aggregate_accounting import policy, request
from test_aggregate_commands import command
from test_aggregate_custody import KEY, OWNER, WRITER

from scripts.aggregate import state_file
from scripts.aggregate.ledger import Denied


class AggregateStateFileTests(unittest.TestCase):
    def test_round_trip_restart_preserves_unresolved_receipt_and_fits_archive(self):
        p, root, job = policy(), request(), str(uuid4())
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "state"
            directory.mkdir()
            self.assertIsNone(state_file.load(directory, p, OWNER, KEY))
            previous = None
            for operation in (
                command("reserve", request=root),
                command("prepare_job", root=root["root"], job=job, stage="work", maximum=20),
                command("submit_job", identity=job),
            ):
                following = state_file.prepare(previous, p, OWNER, WRITER, KEY, operation)
                self.assertTrue(state_file.write(directory, following, p, OWNER, KEY))
                self.assertFalse(state_file.write(directory, following, p, OWNER, KEY))
                previous = state_file.load(directory, p, OWNER, KEY)
            restored = state_file.decode(previous, p, OWNER, KEY)
            self.assertEqual(len(restored["registry"]), 1)
            self.assertFalse(restored["native_verified"])
            self.assertEqual([x.name for x in directory.iterdir()], [state_file.NAME])
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode="w") as tar:
                tar.add(directory / state_file.NAME, arcname=state_file.NAME)
            self.assertLess(len(archive.getvalue()), 5 * 1024 * 1024)
            self.assertLess(state_file.MAX_FILE + 20_480, 5 * 1024 * 1024)

    def test_interrupted_replace_keeps_old_complete_state_and_stale_parent_is_refused(self):
        p, root = policy(), request()
        first = state_file.prepare(None, p, OWNER, WRITER, KEY, command("reserve", request=root))
        second = state_file.prepare(first, p, OWNER, WRITER, KEY, command("stop"))
        stale = state_file.prepare(
            first, p, OWNER, WRITER, KEY, command("close", root=root["root"])
        )
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "state"
            directory.mkdir()
            state_file.write(directory, first, p, OWNER, KEY)
            with patch.object(state_file.os, "replace", side_effect=OSError("interrupted")):
                with self.assertRaises(OSError):
                    state_file.write(directory, second, p, OWNER, KEY)
            self.assertEqual(state_file.load(directory, p, OWNER, KEY), first)
            self.assertEqual(sorted(x.name for x in directory.parent.iterdir()), ["state"])
            state_file.write(directory, second, p, OWNER, KEY)
            with self.assertRaisesRegex(Denied, "parent_changed"):
                state_file.write(directory, stale, p, OWNER, KEY)
            self.assertEqual(state_file.load(directory, p, OWNER, KEY), second)

    def test_partial_or_unrelated_native_directory_never_becomes_empty_authority(self):
        p = policy()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "unrelated").write_bytes(b"not a fresh authority")
            with self.assertRaisesRegex(Denied, "directory_differ"):
                state_file.load(directory, p, OWNER, KEY)

    def test_same_blob_retry_completes_directory_flush_after_replace(self):
        p = policy()
        first = state_file.prepare(
            None, p, OWNER, WRITER, KEY, command("reserve", request=request())
        )
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "state"
            directory.mkdir()
            with patch.object(
                state_file, "sync_directory", side_effect=OSError("flush interrupted")
            ):
                with self.assertRaises(OSError):
                    state_file.write(directory, first, p, OWNER, KEY)
            self.assertEqual(state_file.load(directory, p, OWNER, KEY), first)
            with patch.object(
                state_file, "sync_directory", wraps=state_file.sync_directory
            ) as sync:
                self.assertFalse(state_file.write(directory, first, p, OWNER, KEY))
                sync.assert_called_once_with(directory)

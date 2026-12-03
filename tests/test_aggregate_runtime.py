"""The DEV source closure must load from installed files, without checkout imports."""

import base64
import io
import json
import lzma
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class AggregateRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.output = Path(cls.temporary.name) / "bundle"
        runpy.run_path(str(ROOT / "scripts/build_bundle.py"))["build"](
            ROOT / "config/dev/claude-service.json",
            ROOT / "config/dev/integrations.json",
            cls.output,
            runtime_cutover=True,
        )

    def test_isolated_native_and_control_bootstrap_import_exact_aggregate_sources(self):
        packed = self.output / "controller/aggregate.b85"
        raw = lzma.decompress(base64.b85decode(packed.read_bytes()), memlimit=64 * 1024 * 1024)
        modules = []
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            self.assertEqual(
                len(archive.infolist()), len(list((ROOT / "scripts/aggregate").glob("*.py"))) + 1
            )
            for source in (ROOT / "scripts/aggregate").glob("*.py"):
                self.assertEqual(
                    archive.read("scripts/aggregate/" + source.name), source.read_bytes()
                )
                if source.stem != "__init__":
                    modules.append("scripts.aggregate." + source.stem)
        script = """
import importlib, json, pathlib, runpy, sys
job = pathlib.Path(sys.argv[1])
entry = runpy.run_path(str(job / sys.argv[2]))
entry['activate_runtime'](job)
for name in json.loads(sys.argv[3]):
    module = importlib.import_module(name)
    assert '/aggregate.zip/scripts/aggregate/' in module.__file__, module.__file__
from scripts.aggregate.controller import configure
from scripts.aggregate.ledger import Denied
assert configure({}, None, {}, None, None) is None
try:
    configure({'aggregate_admission': {}}, None, {}, None, None)
except Denied:
    pass
else:
    raise AssertionError('Malformed aggregate settings were accepted')
import collegium_pipeline.config
import collegium_pipeline.aggregate_targets
assert '/runtime.zip/collegium_pipeline/' in collegium_pipeline.config.__file__
assert '/runtime.zip/collegium_pipeline/' in collegium_pipeline.aggregate_targets.__file__
print('isolated aggregate source closure verified')
"""
        from collegium_pipeline.control_bundle import control_loader

        with tempfile.TemporaryDirectory() as folder:
            job = Path(folder)
            for name in ("runtime.b64", "aggregate.b85", "entry.py"):
                shutil.copyfile(self.output / "controller" / name, job / name)
            # Inline authenticated bytes exercise the same parent bootstrap; no
            # native network carrier is needed for this source import acceptance.
            (job / "control.py").write_text(control_loader((job / "entry.py").read_text()))
            for entry in ("entry.py", "control.py"):
                result = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-S",
                        "-c",
                        script,
                        str(job),
                        entry,
                        json.dumps(modules),
                    ],
                    cwd=folder,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("isolated aggregate source closure verified", result.stdout)

    def test_every_archive_parent_declares_the_aggregate_bytes_and_keeps_limits(self):
        manifest = json.loads((self.output / "lap.yaml").read_text())
        parents = 0
        for row in manifest["automations"]:
            self.assertEqual(row["start"], "paused")
            paths = row.get("script", {}).get("files", [])
            self.assertLessEqual(sum((self.output / p).stat().st_size for p in paths), 256000)
            if "controller/entry.py" in paths or "control/runtime.py" in paths:
                parents += 1
                self.assertIn("controller/aggregate.b85", paths)
        self.assertGreaterEqual(parents, 3)

    def test_changed_aggregate_bytes_refuse_before_installing_either_import_path(self):
        with tempfile.TemporaryDirectory() as folder:
            job = Path(folder)
            for name in ("runtime.b64", "aggregate.b85", "entry.py"):
                shutil.copyfile(self.output / "controller" / name, job / name)
            path = job / "aggregate.b85"
            raw = base64.b85decode(path.read_bytes())
            path.write_bytes(base64.b85encode(bytes([raw[0] ^ 1]) + raw[1:]))
            activate = runpy.run_path(str(job / "entry.py"))["activate_runtime"]
            before = list(sys.path)
            with self.assertRaisesRegex(ValueError, "Aggregate runtime hash or encoding differs"):
                activate(job)
            self.assertEqual(sys.path, before)

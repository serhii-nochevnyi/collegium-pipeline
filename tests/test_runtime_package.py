"""Carrier generation, byte caps and retention; no native rollout is asserted."""

import base64
import copy
import hashlib
import io
import lzma
import random
import tempfile
import unittest
import zipfile
from pathlib import Path

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.runtime_package import DEV, ensure_script_budget

ROOT = Path(__file__).resolve().parents[1]


class RuntimePackageTests(unittest.TestCase):
    def fixture(self, output, seed=1):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as value:
            value.writestr(
                "collegium_pipeline/stub.py",
                b"#" + base64.b64encode(random.Random(seed).randbytes(160000)),
            )
        raw = lzma.compress(archive.getvalue())
        sha = hashlib.sha256(raw).hexdigest()
        entry = (
            (ROOT / "scripts/bundle_controller.py")
            .read_text()
            .replace('_BUNDLE_RUNTIME_SHA256 = ""', f'_BUNDLE_RUNTIME_SHA256 = "{sha}"', 1)
        )

        def write(path, text):
            target = output / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)

        write("controller/entry.py", entry)
        write("controller/runtime.b64", base64.b85encode(raw).decode())
        write("controller/settings.json", " " * 60000)
        row = {
            "name": "fixture-controller",
            "start": "paused",
            "script": {
                "files": [
                    "controller/entry.py",
                    "controller/runtime.b64",
                    "controller/settings.json",
                ],
                "command": "python3 controller/entry.py",
                "secrets": ["PIPELINE_CONTROL_KEY"],
            },
        }
        return {"automations": [row]}, write

    def test_oversized_parent_becomes_bounded_without_dropping_archive_bytes_or_grants(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            manifest, write = self.fixture(output)
            original = copy.deepcopy(manifest["automations"][0])
            encoded = (output / "controller/runtime.b64").read_bytes()
            self.assertGreater(
                sum((output / p).stat().st_size for p in original["script"]["files"]), 256000
            )
            spec = ensure_script_budget(
                ROOT,
                output,
                manifest,
                write,
                project="prj_" + "1" * 32,
                server=DEV,
                allow_cutover=True,
            )
            self.assertEqual(len(manifest["automations"]), 2)
            parent, carrier = manifest["automations"]
            self.assertEqual(
                {k: v for k, v in parent["script"].items() if k != "files"},
                {k: v for k, v in original["script"].items() if k != "files"},
            )
            self.assertEqual(
                (
                    output
                    / next(p for p in carrier["script"]["files"] if p.endswith("runtime.b64"))
                ).read_bytes(),
                encoded,
            )
            self.assertEqual(len(carrier["name"]), 60)
            self.assertEqual(carrier["name"], spec["name"])
            self.assertEqual(carrier["script"]["secrets"], [])
            for row in manifest["automations"]:
                self.assertLessEqual(
                    sum((output / p).stat().st_size for p in row["script"]["files"]), 256000
                )

    def test_later_generation_retains_old_definition_and_exact_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            first, write = self.fixture(output)
            ensure_script_budget(
                ROOT,
                output,
                first,
                write,
                project="prj_" + "1" * 32,
                server=DEV,
                allow_cutover=True,
            )
            old = copy.deepcopy(first["automations"][-1])
            old_bytes = {p: (output / p).read_bytes() for p in old["script"]["files"]}
            later, write = self.fixture(output, seed=2)
            ensure_script_budget(
                ROOT,
                output,
                later,
                write,
                project="prj_" + "1" * 32,
                server=DEV,
                retained=first["automations"],
                allow_cutover=True,
            )
            self.assertIn(old, later["automations"])
            self.assertEqual(len(later["automations"]), 3)
            self.assertTrue(all((output / p).read_bytes() == v for p, v in old_bytes.items()))
            (output / old["script"]["files"][0]).write_text("changed")
            with self.assertRaisesRegex(PolicyError, "code changed"):
                ensure_script_budget(
                    ROOT,
                    output,
                    later,
                    write,
                    project="prj_" + "1" * 32,
                    server=DEV,
                    retained=[old],
                    allow_cutover=True,
                )

    def test_oversized_prod_parent_cannot_get_a_dev_carrier(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            manifest, write = self.fixture(output)
            with self.assertRaisesRegex(PolicyError, "DEV only"):
                ensure_script_budget(
                    ROOT,
                    output,
                    manifest,
                    write,
                    project="prj_" + "1" * 32,
                    server="https://agentic-platform.infrateam.xyz",
                    allow_cutover=True,
                )

    def test_clean_staging_retains_reviewed_previous_generation(self):
        import json

        from collegium_pipeline.runtime_package import retained_generations

        with tempfile.TemporaryDirectory() as temporary:
            old_output = Path(temporary) / "reviewed"
            fresh = Path(temporary) / "clean"
            old_output.mkdir()
            fresh.mkdir()
            original, write = self.fixture(old_output)
            ensure_script_budget(
                ROOT,
                old_output,
                original,
                write,
                project="prj_" + "1" * 32,
                server=DEV,
                allow_cutover=True,
            )
            (old_output / "lap.yaml").write_text(json.dumps(original))
            later, write = self.fixture(fresh, seed=2)
            retained = retained_generations(fresh, [old_output, fresh], write)
            ensure_script_budget(
                ROOT,
                fresh,
                later,
                write,
                project="prj_" + "1" * 32,
                server=DEV,
                retained=retained,
                allow_cutover=True,
            )
            old = original["automations"][-1]
            self.assertIn(old, later["automations"])
            for path in old["script"]["files"]:
                self.assertEqual((fresh / path).read_bytes(), (old_output / path).read_bytes())

    def test_explicit_missing_history_is_refused(self):
        from collegium_pipeline.runtime_package import require_retained_bundle

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(PolicyError, "reviewed lap.yaml"):
                require_retained_bundle(Path(temporary) / "missing")
            require_retained_bundle(None)

    def test_default_cannot_switch_an_oversized_parent_before_explicit_cutover(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            manifest, write = self.fixture(output)
            original = copy.deepcopy(manifest)
            with self.assertRaisesRegex(PolicyError, "explicit DEV cutover"):
                ensure_script_budget(
                    ROOT, output, manifest, write, project="prj_" + "1" * 32, server=DEV
                )
            self.assertEqual(manifest, original)
            self.assertFalse((output / "controller/runtime-source.json").exists())

    def test_refused_real_build_keeps_existing_stage1_artifact_unchanged(self):
        import runpy
        import shutil

        build = runpy.run_path(str(ROOT / "scripts/build_bundle.py"))["build"]
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "bundle"
            shutil.copytree(ROOT / ".github/lap/collegium-pipeline-dev", output)
            before = {
                str(p.relative_to(output)): p.read_bytes() for p in output.rglob("*") if p.is_file()
            }
            with self.assertRaisesRegex(PolicyError, "explicit DEV cutover"):
                build(
                    ROOT / "config/dev/claude-service.json",
                    ROOT / "config/dev/integrations.json",
                    output,
                )
            after = {
                str(p.relative_to(output)): p.read_bytes() for p in output.rglob("*") if p.is_file()
            }
            self.assertEqual(after, before)

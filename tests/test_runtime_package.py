"""Carrier generation, byte caps and retention; no native rollout is asserted."""

import base64
import copy
import hashlib
import io
import json
import lzma
import random
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.runtime_package import DEV, ensure_script_budget
from scripts import runtime_source

ROOT = Path(__file__).resolve().parents[1]


class RuntimePackageTests(unittest.TestCase):
    def test_release_removes_only_unreferenced_verified_mirror(self):
        from collegium_pipeline.runtime_package import remove_release_mirror

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            manifest, write = self.fixture(output, size=240000)
            spec = ensure_script_budget(
                ROOT,
                output,
                manifest,
                write,
                project="prj_" + "1" * 32,
                server=DEV,
                allow_cutover=True,
            )
            self.assertEqual(spec["schema_version"], "runtime-source/v2")
            before = {
                p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()
            }
            rows = copy.deepcopy(manifest)
            self.assertTrue(remove_release_mirror(output, manifest))
            self.assertEqual(manifest, rows)
            after = {
                p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()
            }
            del before[Path("controller/runtime.b64")]
            self.assertEqual(after, before)

    def test_release_refuses_referenced_or_mismatched_mirror(self):
        from collegium_pipeline.runtime_package import remove_release_mirror

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            manifest, write = self.fixture(output)
            ensure_script_budget(
                ROOT,
                output,
                manifest,
                write,
                project="prj_" + "1" * 32,
                server=DEV,
                allow_cutover=True,
            )
            archive = output / "controller/runtime.b64"
            original = archive.read_bytes()
            manifest["automations"][0]["script"]["files"].append("controller/runtime.b64")
            with self.assertRaisesRegex(PolicyError, "still referenced"):
                remove_release_mirror(output, manifest)
            manifest["automations"][0]["script"]["files"].remove("controller/runtime.b64")
            archive.write_bytes(original + b"00000")
            with self.assertRaisesRegex(PolicyError, "does not match"):
                remove_release_mirror(output, manifest)
            self.assertEqual(archive.read_bytes(), original + b"00000")

    def test_staged_build_preserves_unrelated_concurrent_file(self):
        from collegium_pipeline.runtime_package import staged_build

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "output"
            output.mkdir()
            (output / "old.txt").write_text("old")

            def produce(scratch):
                (scratch / "old.txt").unlink()
                (output / "old.txt").unlink()
                (output / "concurrent.txt").write_text("keep")

            staged_build(output, produce)
            self.assertFalse((output / "old.txt").exists())
            self.assertEqual((output / "concurrent.txt").read_text(), "keep")

    def fixture(self, output, seed=1, size=160000):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as value:
            value.writestr(
                "collegium_pipeline/stub.py",
                b"#" + base64.b64encode(random.Random(seed).randbytes(size)),
            )
        raw = lzma.compress(archive.getvalue())
        sha = hashlib.sha256(raw).hexdigest()
        entry = (
            (ROOT / "scripts/bundle_controller.py")
            .read_text()
            .replace('_BUNDLE_RUNTIME_SHA256 = ""', f'_BUNDLE_RUNTIME_SHA256 = "{sha}"', 1)
            .replace('_BUNDLE_RUNTIME_ENCODING = "zip"', '_BUNDLE_RUNTIME_ENCODING = "xz-zip"', 1)
            .replace(
                '_BUNDLE_RUNTIME_TEXT_ENCODING = "base64"',
                '_BUNDLE_RUNTIME_TEXT_ENCODING = "base85"',
                1,
            )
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

    def viewer(self, output, manifest):
        rows, codes, calls = {}, {}, []
        for i, declaration in enumerate(manifest["automations"]):
            if not declaration["name"].startswith("runtime-"):
                continue
            aid = "aut_" + format(i + 1, "032x")
            rows[aid] = {
                "id": aid,
                "name": declaration["name"],
                "project_id": "prj_" + "1" * 32,
                "status": declaration["start"],
                "target": {"kind": "script", **declaration["script"]},
            }
            codes[aid] = {
                "current": {
                    "version": 1,
                    "files": {
                        path: (output / path).read_text() for path in declaration["script"]["files"]
                    },
                }
            }

        def get(path):
            calls.append(path)
            if "?project_id=" in path:
                return {"automations": copy.deepcopy(list(rows.values()))}
            aid = path.split("/")[3]
            return copy.deepcopy(codes[aid] if path.endswith("/code") else rows[aid])

        return get, calls, rows, codes

    def test_oversized_archive_parts_reassemble_through_the_existing_bounded_loader(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            manifest, write = self.fixture(output, size=240000)
            encoded = (output / "controller/runtime.b64").read_bytes()
            self.assertGreater(len(encoded), 256000)
            spec = ensure_script_budget(
                ROOT,
                output,
                manifest,
                write,
                project="prj_" + "1" * 32,
                server=DEV,
                allow_cutover=True,
            )
            self.assertEqual(spec["schema_version"], "runtime-source/v2")
            self.assertEqual(len(spec["parts"]), 2)
            self.assertLessEqual(len(json.dumps(spec).encode()), 4096)
            get, calls, _, _ = self.viewer(output, manifest)
            self.assertEqual(runtime_source.fetch(spec, "fixture", get=get), encoded)
            for row in manifest["automations"]:
                self.assertEqual(row["start"], "paused")
                self.assertLessEqual(
                    sum((output / p).stat().st_size for p in row["script"]["files"]), 256000
                )
            hooks = runpy.run_path(str(ROOT / "scripts/bundle_controller.py"))
            activate = hooks["activate_runtime"]
            activate.__globals__.update(
                _BUNDLE_RUNTIME_SHA256=spec["archive_sha256"],
                _BUNDLE_RUNTIME_ENCODING="xz-zip",
                _BUNDLE_RUNTIME_TEXT_ENCODING="base85",
            )

            def reply(argv, **kwargs):
                url = json.loads(
                    next(
                        line[4:] for line in kwargs["input"].splitlines() if line.startswith("url=")
                    )
                )
                self.assertTrue(url.startswith(DEV))
                value = get(url[len(DEV) :])
                Path(argv[argv.index("--output") + 1]).write_text(json.dumps(value))
                return SimpleNamespace(returncode=0, stdout="200")

            before = list(sys.path)
            try:
                with patch.object(subprocess, "run", side_effect=reply):
                    activate(output / "controller", environ={"PIPELINE_CONTROL_KEY": "fixture"})
                loaded = activate.__globals__["_BUNDLE_RUNTIME"]
                self.assertEqual(
                    (Path(loaded.name) / "runtime.zip").read_bytes(),
                    lzma.decompress(base64.b85decode(encoded)),
                )
                loaded.cleanup()
            finally:
                sys.path[:] = before
            probe = next(
                row
                for row in manifest["automations"]
                if row["name"].startswith("pipeline-runtime-check-")
            )
            self.assertEqual(probe["script"]["secrets"], ["PIPELINE_CONTROL_KEY"])
            for name in ("variables", "repositories", "mcp_servers"):
                self.assertEqual(probe["script"][name], [])
            executable = probe["script"]["command"].split()[1]
            self.assertIn(executable, probe["script"]["files"])
            preflight = runpy.run_path(str(output / executable))["main"]
            captured = io.StringIO()
            try:
                with (
                    patch.object(subprocess, "run", side_effect=reply),
                    patch.dict("os.environ", {"PIPELINE_CONTROL_KEY": "fixture"}),
                    redirect_stdout(captured),
                ):
                    self.assertEqual(preflight(), 0)
            finally:
                sys.path[:] = before
            result = json.loads(captured.getvalue())
            self.assertEqual(result["schema_version"], "runtime-preflight/v2")
            self.assertEqual(result["carriers"], [part["name"] for part in spec["parts"]])
            self.assertNotIn("carrier", result)
            self.assertEqual(result["archive_sha256"], spec["archive_sha256"])
            self.assertEqual(
                result["zip_sha256"],
                hashlib.sha256(lzma.decompress(base64.b85decode(encoded))).hexdigest(),
            )
            self.assertEqual(result["module_count"], 1)
            self.assertFalse(result["core_imported"])
            self.assertFalse(any(path.endswith("/run") for path in calls))

    def test_retained_v1_and_chunked_generations_repeat_without_replacing_files(self):
        from collegium_pipeline.runtime_package import retained_generations

        with tempfile.TemporaryDirectory() as temporary:
            old, fresh = Path(temporary) / "old", Path(temporary) / "fresh"
            old.mkdir()
            fresh.mkdir()
            original, write = self.fixture(old)
            ensure_script_budget(
                ROOT,
                old,
                original,
                write,
                project="prj_" + "1" * 32,
                server=DEV,
                allow_cutover=True,
            )
            (old / "lap.yaml").write_text(json.dumps(original))
            later, write = self.fixture(fresh, size=240000)
            retained = retained_generations(fresh, [old], write)
            spec = ensure_script_budget(
                ROOT,
                fresh,
                later,
                write,
                project="prj_" + "1" * 32,
                server=DEV,
                retained=retained,
                allow_cutover=True,
            )
            for row in retained:
                self.assertIn(row, later["automations"])
                for path in row["script"]["files"]:
                    self.assertEqual((fresh / path).read_bytes(), (old / path).read_bytes())
            first = copy.deepcopy(later)
            repeated = ensure_script_budget(
                ROOT,
                fresh,
                later,
                write,
                project="prj_" + "1" * 32,
                server=DEV,
                retained=retained,
                allow_cutover=True,
            )
            self.assertEqual(repeated, spec)
            self.assertEqual(later, first)
            (fresh / "lap.yaml").write_text(json.dumps(later))
            clean = Path(temporary) / "clean"
            clean.mkdir()
            copied = retained_generations(
                clean,
                [fresh],
                lambda p, t: (
                    (clean / p).parent.mkdir(parents=True, exist_ok=True),
                    (clean / p).write_text(t),
                ),
            )
            self.assertEqual(
                copied, [row for row in later["automations"] if row["name"].startswith("runtime-")]
            )
            for row in copied:
                for path in row["script"]["files"]:
                    self.assertEqual((clean / path).read_bytes(), (fresh / path).read_bytes())
            newest, write = self.fixture(clean, seed=3, size=240000)
            ensure_script_budget(
                ROOT,
                clean,
                newest,
                write,
                project="prj_" + "1" * 32,
                server=DEV,
                retained=copied,
                allow_cutover=True,
            )
            for row in copied:
                self.assertIn(row, newest["automations"])
                for path in row["script"]["files"]:
                    self.assertEqual((clean / path).read_bytes(), (fresh / path).read_bytes())

    def test_incomplete_or_altered_parts_never_return_an_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            manifest, write = self.fixture(output, size=240000)
            spec = ensure_script_budget(
                ROOT,
                output,
                manifest,
                write,
                project="prj_" + "1" * 32,
                server=DEV,
                allow_cutover=True,
            )
            get, calls, rows, codes = self.viewer(output, manifest)
            reversed_parts = {**spec, "parts": list(reversed(spec["parts"]))}
            with self.assertRaisesRegex(ValueError, "archive digest"):
                runtime_source.fetch(reversed_parts, "fixture", get=get)
            second = next(
                aid for aid, row in rows.items() if row["name"] == spec["parts"][1]["name"]
            )
            absent = rows.pop(second)
            with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
                runtime_source.fetch(spec, "fixture", get=get)
            rows[second] = absent
            files = codes[second]["current"]["files"]
            files[runtime_source.archive_path(spec["parts"][1]["archive_sha256"])] += "0"
            with self.assertRaisesRegex(ValueError, "reviewed files"):
                runtime_source.fetch(spec, "fixture", get=get)
            foreign = copy.deepcopy(spec)
            foreign["parts"][1]["project_id"] = "prj_" + "9" * 32
            with patch.object(runtime_source, "get_json") as network:
                with self.assertRaisesRegex(ValueError, "parent scope"):
                    runtime_source.fetch(foreign, "fixture")
                network.assert_not_called()
            self.assertFalse(any(path.endswith("/run") for path in calls))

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
            self.assertEqual(len(manifest["automations"]), 3)
            parent, probe, carrier = manifest["automations"]
            self.assertTrue(probe["name"].startswith("pipeline-runtime-check-"))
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
            self.assertEqual(len(later["automations"]), 4)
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

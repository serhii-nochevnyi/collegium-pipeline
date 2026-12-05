"""Digest-carrier Viewer contract; native parent-key access is not proved here."""

import base64
import copy
import unittest
from unittest.mock import patch

from scripts import runtime_source as runtime


class RuntimeSourceTests(unittest.TestCase):
    def fixture(self):
        raw = b"fixed archive, still checked by the existing loader"
        digest = runtime.sha(raw)
        files = {
            runtime.archive_path(digest): base64.b85encode(raw).decode(),
            runtime.entry_path(digest): "raise SystemExit(0)\n",
        }
        spec = {
            "schema_version": "runtime-source/v1",
            "server": runtime.DEV,
            "project_id": "prj_" + "1" * 32,
            "name": runtime.generation_name(digest),
            "archive_sha256": digest,
            "files_digest": runtime.file_digest(files),
        }
        row = {
            "id": "aut_" + "2" * 32,
            "project_id": spec["project_id"],
            "name": spec["name"],
            "status": "paused",
            "target": {
                "kind": "script",
                "command": "python3 " + runtime.entry_path(digest),
                "secrets": [],
                "variables": [],
                "repositories": [],
                "mcp_servers": [],
            },
        }
        code = {"current": {"version": 1, "files": files}}
        calls = []

        def get(path):
            calls.append(path)
            if "?project_id=" in path:
                return {"automations": [copy.deepcopy(row)]}
            return copy.deepcopy(code if path.endswith("/code") else row)

        return spec, row, code, calls, get

    def test_exact_generation_returns_identical_archive_without_running_carrier(self):
        spec, _, code, calls, get = self.fixture()
        encoded = runtime.fetch(spec, "fixture-only", get=get)
        self.assertEqual(
            encoded, code["current"]["files"][runtime.archive_path(spec["archive_sha256"])].encode()
        )
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(path.startswith("/api/automations") for path in calls))
        self.assertFalse(any(path.endswith("/run") for path in calls))

    def test_mutated_carrier_code_and_privileged_target_are_refused(self):
        spec, row, code, _, get = self.fixture()
        code["current"]["files"][runtime.archive_path(spec["archive_sha256"])] += "0"
        with self.assertRaisesRegex(ValueError, "reviewed files"):
            runtime.fetch(spec, "fixture-only", get=get)
        row["target"]["secrets"] = ["project/PIPELINE_CONTROL_KEY"]
        with self.assertRaisesRegex(ValueError, "scope"):
            runtime.fetch(spec, "fixture-only", get=get)

    def test_non_object_viewer_metadata_is_a_typed_refusal(self):
        for field in ("target", "current"):
            spec, row, code, _, get = self.fixture()
            (row if field == "target" else code)[field] = ["invalid"]
            with self.subTest(field=field), self.assertRaises(ValueError):
                runtime.fetch(spec, "fixture-only", get=get)

    def test_preflight_cli_refuses_core_import_during_bootstrap(self):
        import hashlib
        import json
        import subprocess
        import sys
        import tempfile
        import zipfile
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        for imports_core in (False, True):
            with (
                self.subTest(imports_core=imports_core),
                tempfile.TemporaryDirectory() as temporary,
            ):
                folder = Path(temporary)
                controller, probe = folder / "controller", folder / "probe"
                controller.mkdir()
                probe.mkdir()
                with zipfile.ZipFile(folder / "runtime.zip", "w") as archive:
                    archive.writestr("collegium_pipeline/stub.py", "# storage only\n")
                sha = hashlib.sha256((folder / "runtime.zip").read_bytes()).hexdigest()
                (controller / "runtime-source.json").write_text(
                    json.dumps(
                        {
                            "schema_version": "runtime-source/v1",
                            "name": "fixture",
                            "project_id": "fixture",
                            "archive_sha256": sha,
                        }
                    )
                )
                (probe / "collegium_pipeline").mkdir()
                (probe / "collegium_pipeline/__init__.py").write_text("# fixture module\n")
                (controller / "entry.py").write_text(
                    "from types import SimpleNamespace\n"
                    + "_BUNDLE_RUNTIME = SimpleNamespace(name="
                    + repr(str(folder))
                    + ")\n"
                    + "def activate_runtime(*args, **kwargs):\n"
                    + ("    import collegium_pipeline\n" if imports_core else "    pass\n")
                )
                entry = probe / "entry.py"
                entry.write_text((root / "scripts/runtime_preflight.py").read_text())
                result = subprocess.run(
                    [sys.executable, str(entry)], env={}, capture_output=True, text=True, timeout=5
                )
                self.assertEqual(result.returncode, 2 if imports_core else 0, result.stderr)
                self.assertEqual(
                    json.loads(result.stdout)["outcome"], "refused" if imports_core else "verified"
                )
                self.assertNotIn("Traceback", result.stderr)

    def test_control_and_investigation_cli_preserve_retryable_startup(self):
        import json
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        refusal = (
            "class RuntimeSourceUnavailable(RuntimeError): pass\n"
            "def activate_runtime(*args): raise RuntimeSourceUnavailable('private detail')\n"
            "def main(*args, **kwargs): raise RuntimeSourceUnavailable('private detail')\n"
        )
        for name in ("control_entry", "investigation_entry"):
            with self.subTest(entry=name), tempfile.TemporaryDirectory() as temporary:
                folder = Path(temporary)
                event = folder / "event.json"
                event.write_text(json.dumps({"data": {"action": "investigate"}}))
                (folder / "runtime.py").write_text(refusal)
                (folder / "entry.py").write_text(refusal)
                entry = folder / "wrapper.py"
                entry.write_text(
                    (root / ("scripts/" + name + ".py"))
                    .read_text()
                    .replace('"/job/event.json"', repr(str(event)))
                )
                result = subprocess.run(
                    [sys.executable, str(entry)], env={}, capture_output=True, text=True, timeout=5
                )
                self.assertEqual(result.returncode, 75, result.stderr)
                self.assertEqual(json.loads(result.stderr)["type"], "RuntimeSourceUnavailable")
                self.assertNotIn("private detail", result.stdout + result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_invalid_origin_is_rejected_before_credentials_or_network(self):
        spec, *_ = self.fixture()
        spec["server"] = "https://agentic-platform.infrateam.xyz"
        with patch.object(runtime, "get_json") as get:
            with self.assertRaisesRegex(ValueError, "specification"):
                runtime.fetch(spec, "fixture-only")
            get.assert_not_called()

    def test_existing_bounded_loader_accepts_actual_carrier_archive(self):
        import hashlib
        import json
        import runpy
        import shutil
        import subprocess
        import sys
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace

        root = Path(__file__).resolve().parents[1]
        # Keep the single-carrier contract on an actual retained v1 archive.
        # The current release uses v2 and is covered by test_runtime_package.
        retained = "08ec0c7d9cf97d76f36af9ff9b3b3602e6d840ea3673ca041238fbd2e2ed94d9"
        encoded = (
            root / ".github/lap/collegium-pipeline-dev/runtimes" / retained / "runtime.b64"
        ).read_bytes()
        raw = base64.b85decode(encoded)
        spec, row, code, _, _ = self.fixture()
        archive_digest = hashlib.sha256(raw).hexdigest()
        files = {
            runtime.archive_path(archive_digest): encoded.decode(),
            runtime.entry_path(archive_digest): "raise SystemExit(0)\n",
        }
        spec.update(
            archive_sha256=hashlib.sha256(raw).hexdigest(), files_digest=runtime.file_digest(files)
        )
        spec["name"] = runtime.generation_name(spec["archive_sha256"])
        row["name"] = spec["name"]
        row["target"]["command"] = "python3 " + runtime.entry_path(spec["archive_sha256"])
        code["current"]["files"] = files

        def reply(argv, **kwargs):
            config = kwargs["input"].splitlines()
            url = json.loads(next(x for x in config if x.startswith("url="))[4:])
            body = (
                {"automations": [row]}
                if "?project_id=" in url
                else code
                if url.endswith("/code")
                else row
            )
            Path(argv[argv.index("--output") + 1]).write_text(json.dumps(body))
            return SimpleNamespace(returncode=0, stdout="200")

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            shutil.copyfile(root / "scripts/runtime_source.py", directory / "runtime_source.py")
            (directory / "runtime-source.json").write_text(json.dumps(spec))
            hooks = runpy.run_path(str(root / "scripts/bundle_controller.py"))
            function = hooks["activate_runtime"]
            function.__globals__.update(
                _BUNDLE_RUNTIME_SHA256=spec["archive_sha256"],
                _BUNDLE_RUNTIME_ENCODING="xz-zip",
                _BUNDLE_RUNTIME_TEXT_ENCODING="base85",
            )
            before = list(sys.path)
            try:
                with patch.object(subprocess, "run", side_effect=reply):
                    function(directory, environ={"PIPELINE_CONTROL_KEY": "fixture-only"})
                archive = Path(function.__globals__["_BUNDLE_RUNTIME"].name) / "runtime.zip"
                import lzma

                self.assertEqual(archive.read_bytes(), lzma.decompress(raw))
                # The actual preflight entry loads the same real pinned archive,
                # without importing a single module from it.
                import contextlib
                import io

                native_controller = directory / "controller"
                native_controller.mkdir()
                for name in ("runtime-source.json", "runtime_source.py"):
                    shutil.copyfile(directory / name, native_controller / name)
                source = (root / "scripts/bundle_controller.py").read_text()
                source = (
                    source.replace(
                        '_BUNDLE_RUNTIME_SHA256 = ""',
                        '_BUNDLE_RUNTIME_SHA256 = "' + spec["archive_sha256"] + '"',
                        1,
                    )
                    .replace(
                        '_BUNDLE_RUNTIME_ENCODING = "zip"', '_BUNDLE_RUNTIME_ENCODING = "xz-zip"', 1
                    )
                    .replace(
                        '_BUNDLE_RUNTIME_TEXT_ENCODING = "base64"',
                        '_BUNDLE_RUNTIME_TEXT_ENCODING = "base85"',
                        1,
                    )
                )
                (native_controller / "entry.py").write_text(source)
                preflight = runpy.run_path(str(root / "scripts/runtime_preflight.py"))["main"]
                preflight.__globals__["__file__"] = str(directory / "probe/entry.py")
                output = io.StringIO()
                with (
                    patch.object(subprocess, "run", side_effect=reply),
                    patch.dict("os.environ", {"PIPELINE_CONTROL_KEY": "fixture-only"}),
                    contextlib.redirect_stdout(output),
                ):
                    self.assertEqual(preflight(), 0)
                proof = json.loads(output.getvalue())
                self.assertEqual(
                    proof["zip_sha256"], hashlib.sha256(lzma.decompress(raw)).hexdigest()
                )
                self.assertEqual(proof["module_count"], 90)
                self.assertFalse(proof["core_imported"])

            finally:
                sys.path[:] = before
                if function.__globals__["_BUNDLE_RUNTIME"]:
                    function.__globals__["_BUNDLE_RUNTIME"].cleanup()

    def test_failed_bootstrap_reports_without_importing_unavailable_runtime(self):
        import json
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        source = (
            (root / "scripts/bundle_controller.py")
            .read_text()
            .replace(
                '_BUNDLE_RUNTIME_SHA256 = ""', '_BUNDLE_RUNTIME_SHA256 = "' + "0" * 64 + '"', 1
            )
        )
        with tempfile.TemporaryDirectory() as temporary:
            entry = Path(temporary) / "entry.py"
            entry.write_text(source)
            result = subprocess.run(
                [sys.executable, str(entry)], env={}, capture_output=True, text=True, timeout=5
            )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertEqual(json.loads(result.stderr)["outcome"], "inspect_run_and_journal")
        self.assertNotIn("ModuleNotFoundError", result.stderr)

    def test_digest_generation_fits_native_names_and_transport_timeout_is_typed(self):
        spec, *_ = self.fixture()
        self.assertEqual(len(spec["name"]), 60)
        self.assertEqual(runtime.generation_name(spec["archive_sha256"]), spec["name"])
        import subprocess

        with patch.object(
            runtime.subprocess, "run", side_effect=subprocess.TimeoutExpired("curl", 10)
        ):
            with self.assertRaisesRegex(runtime.RuntimeSourceUnavailable, "timed out"):
                runtime.get_json(
                    "/api/automations?project_id=" + spec["project_id"], "fixture-only"
                )

    def test_retryable_failure_before_core_import_exits75_with_redacted_envelope(self):
        import json
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        text = (
            (root / "scripts/bundle_controller.py")
            .read_text()
            .replace(
                '_BUNDLE_RUNTIME_SHA256 = ""', '_BUNDLE_RUNTIME_SHA256 = "' + "0" * 64 + '"', 1
            )
        )
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "entry.py").write_text(text)
            (folder / "runtime-source.json").write_text(json.dumps({"archive_sha256": "0" * 64}))
            (folder / "runtime_source.py").write_text(
                "class RuntimeSourceUnavailable(RuntimeError): pass\n"
                "def fetch(spec,key): raise RuntimeSourceUnavailable('read timed out')\n"
            )
            result = subprocess.run(
                [sys.executable, str(folder / "entry.py")],
                env={},
                capture_output=True,
                text=True,
                timeout=5,
            )
        self.assertEqual(result.returncode, 75)
        self.assertEqual(json.loads(result.stderr)["error"], "RuntimeSourceUnavailable")
        self.assertNotIn("ModuleNotFoundError", result.stderr)

    def test_pilot_bootstrap_transient_is_retryable_before_core_import(self):
        import json
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "controller").mkdir()
            (folder / "mcp-pilot").mkdir()
            (folder / "controller/entry.py").write_text(
                (root / "scripts/bundle_controller.py")
                .read_text()
                .replace(
                    '_BUNDLE_RUNTIME_SHA256 = ""',
                    '_BUNDLE_RUNTIME_SHA256 = "' + "0" * 64 + '"',
                    1,
                )
            )
            (folder / "controller/runtime-source.json").write_text(
                json.dumps({"archive_sha256": "0" * 64})
            )
            (folder / "controller/runtime_source.py").write_text(
                "class RuntimeSourceUnavailable(RuntimeError): pass\n"
                "def fetch(spec,key): raise RuntimeSourceUnavailable('private detail')\n"
            )
            entry = folder / "mcp-pilot/entry.py"
            entry.write_text((root / "scripts/mcp_pilot_entry.py").read_text())
            result = subprocess.run(
                [sys.executable, str(entry)], env={}, capture_output=True, text=True, timeout=5
            )
            self.assertEqual(result.returncode, 75)
            self.assertNotIn("ModuleNotFoundError", result.stderr)
            self.assertNotIn("private detail", result.stdout + result.stderr)
            self.assertTrue(json.loads(result.stdout.split("=", 1)[1])["temporary"])

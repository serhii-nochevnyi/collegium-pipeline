import base64
import contextlib
import copy
import io
import json
import lzma
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import Mock, patch

from collegium_pipeline.artifacts import Artifacts
from collegium_pipeline.candidate_artifacts import decode_candidate
from collegium_pipeline.candidate_transfer import prepare
from collegium_pipeline.config import config_digest, load_config
from collegium_pipeline.delivery_workers import NativeJobs
from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.operator import event_for
from collegium_pipeline.recovery import intended_execution
from collegium_pipeline.service_quality import artifact_profile
from collegium_pipeline.store import Journal

ROOT = Path(__file__).resolve().parents[1]


class WorkingArtifactsTests(unittest.TestCase):
    def setUp(self):
        self.legacy = load_config(
            ROOT / ".github/lap/collegium-pipeline-dev/controller/working-quality-settings.json"
        )

    def test_real_export_includes_staged_edits_and_refuses_a_staged_deletion(self):
        with (
            tempfile.TemporaryDirectory() as output,
            tempfile.TemporaryDirectory(prefix="collegium-source-") as source,
            patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}),
        ):
            d, out = Path(source).resolve(), Path(output)

            def git(*args):
                return subprocess.check_output(
                    ["git", *args], cwd=d, stderr=subprocess.DEVNULL, text=True
                ).strip()

            git("init")
            git(
                "remote",
                "add",
                "origin",
                "https://github.com/serhii-nochevnyi/collegium-pipeline.git",
            )
            (d / "src").mkdir()
            for name in ("a.py", "b.py", "remove.py"):
                (d / "src" / name).write_text("old\n")
            git("add", ".")
            git(
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-m",
                "baseline",
            )
            head = git("rev-parse", "HEAD")
            (d / "src/a.py").write_text("staged\n")
            git("add", "src/a.py")
            (d / "src/b.py").write_text("unstaged\n")
            config = {
                "repository": "serhii-nochevnyi/collegium-pipeline",
                "allowed_paths": ["src/"],
                "validation_commands": [[sys.executable, "-c", "pass"]],
            }

            def export(key):
                extra, contract = prepare(
                    config,
                    Task("text", "fixture", config["repository"], "Task", "Edit"),
                    "fixture",
                    key,
                    head,
                    directory=out,
                )
                Path(extra["script_path"]).write_bytes(
                    zlib.decompress(base64.b64decode(extra["script_data"]))
                )
                Path(extra["record_path"]).write_text(json.dumps({"directory": str(d)}))
                guard = contract["command"].split("\n", 1)[1].rsplit("\nCOLLEGIUM_CANDIDATE", 1)[0]
                with contextlib.redirect_stdout(io.StringIO()):
                    exec(compile(guard, "export", "exec"), {"__name__": "__main__"})
                manifest = json.loads(Path(contract["manifest"]).read_text())
                data = "".join(
                    Path(contract["part_prefix"] + str(n).zfill(3) + ".b64")
                    .read_text()
                    .replace("\n", "")
                    for n in range(manifest["parts"])
                )
                return decode_candidate({**manifest, "data": data})

            self.assertEqual(export("edit"), {"src/a.py": "staged\n", "src/b.py": "unstaged\n"})
            git("rm", "src/remove.py")
            with self.assertRaises(AssertionError):
                export("delete")
            git("restore", "--source=HEAD", "--staged", "--worktree", "src/remove.py")
            git("mv", "src/remove.py", "src/moved.py")
            with self.assertRaises(AssertionError):
                export("rename")

    def test_profile_changes_only_explicit_transport_opt_in_and_rejects_wrong_harness(self):
        before = copy.deepcopy(self.legacy)
        current = artifact_profile(self.legacy)
        self.assertEqual(self.legacy, before)
        self.assertEqual(current, {**before, "candidate_export": True})
        self.assertNotEqual(config_digest(current), config_digest(before))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            path.write_text(json.dumps(current))
            self.assertEqual(load_config(path), current)
            for value in ("true", 1):
                path.write_text(json.dumps({**current, "candidate_export": value}))
                with self.assertRaisesRegex(PolicyError, "boolean"):
                    load_config(path)
            path.write_text(json.dumps({**current, "model_policy": "codex"}))
            with self.assertRaisesRegex(PolicyError, "Claude"):
                load_config(path)

    def test_only_opted_in_producers_use_checked_export_and_other_stages_stay_plain(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "journal.sqlite3")
            self.addCleanup(journal.close)
            config = intended_execution(artifact_profile(self.legacy))
            task = Task("text", "artifact-test", config["repository"], "Small source", "Edit files")
            root = journal.admit(task, config_digest(config))
            http = Mock()
            jobs = NativeJobs(config, journal, http, Artifacts(Path(folder) / "artifacts"))
            for stage in (
                "planning",
                "plan_review",
                "implementing",
                "fixing",
                "validating",
                "reviewing",
            ):
                with self.subTest(stage=stage), patch.object(jobs, "execute_packet") as execute:
                    jobs.step(root, "0:" + stage + ":0", stage, "a" * 40, "a" * 40, {})
                    packet = execute.call_args.args[5]
                    if stage in {"implementing", "fixing"}:
                        self.assertIn("candidate_export", packet)
                        self.assertIn("payload.changes_export", packet["instructions"])
                        self.assertIn("checkout_payload_command", packet)
                        self.assertLess(len(packet["checkout_command"]), 2000)
                    else:
                        self.assertNotIn("candidate_export", packet)
            legacy = NativeJobs(intended_execution(self.legacy), journal, http, jobs.artifacts)
            legacy_root = journal.admit(
                Task("text", "legacy-test", config["repository"], "Legacy", "Edit files"),
                config_digest(intended_execution(self.legacy)),
            )
            with patch.object(legacy, "execute_packet") as execute:
                legacy.step(legacy_root, "legacy", "implementing", "a" * 40, "a" * 40, {})
                self.assertNotIn("candidate_export", execute.call_args.args[5])
            http.request.assert_not_called()

    def test_opted_in_execution_replays_the_frozen_packet_before_any_new_launch(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "journal.sqlite3")
            self.addCleanup(journal.close)
            config = intended_execution(artifact_profile(self.legacy))
            root = journal.admit(
                Task("text", "frozen", config["repository"], "Task", "Edit"), config_digest(config)
            )
            http = Mock()
            jobs = NativeJobs(config, journal, http, Artifacts(Path(folder) / "artifacts"))
            with patch(
                "collegium_pipeline.candidate_transfer.replay",
                side_effect=PolicyError("frozen packet"),
            ) as replay:
                with self.assertRaisesRegex(PolicyError, "frozen packet"):
                    jobs.execute_packet(
                        root,
                        "0:implementing:0",
                        "implementing",
                        "a" * 40,
                        "a" * 40,
                        {},
                        Mock(),
                        Mock(),
                        "checkout",
                    )
                replay.assert_called_once()
            http.request.assert_not_called()

    def test_builder_packages_export_modules_and_preserves_old_profile_bytes_within_limit(self):
        build = runpy.run_path(str(ROOT / "scripts/build_bundle.py"))["build"]
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder)
            build(
                ROOT / "config/dev/claude-service.json",
                ROOT / "config/dev/integrations.json",
                target,
                runtime_cutover=True,
            )
            for name in (
                "settings.json",
                "working-settings.json",
                "working-quality-settings.json",
                "service-quality-settings.json",
            ):
                self.assertEqual(
                    (target / "controller" / name).read_bytes(),
                    (ROOT / ".github/lap/collegium-pipeline-dev/controller" / name).read_bytes(),
                )
            current = load_config(target / "controller/working-artifacts-settings.json")
            self.assertTrue(current["candidate_export"])
            with zipfile.ZipFile(
                io.BytesIO(
                    lzma.decompress(
                        base64.b85decode((target / "controller/runtime.b64").read_bytes())
                    )
                )
            ) as archive:
                for name in ("candidate_transfer.py", "candidate_artifacts.py"):
                    self.assertEqual(
                        archive.read("collegium_pipeline/" + name),
                        (ROOT / "src/collegium_pipeline" / name).read_bytes(),
                    )
            manifest = json.loads((target / "lap.yaml").read_text())
            for automation in manifest["automations"]:
                if "script" in automation:
                    self.assertLessEqual(
                        sum(len((target / p).read_bytes()) for p in automation["script"]["files"]),
                        256000,
                    )
            controller = next(
                a for a in manifest["automations"] if a["name"] == "pipeline-controller"
            )
            from collegium_pipeline.profile_bundle import unpack

            self.assertIn("controller/profiles.b85", controller["script"]["files"])
            self.assertEqual(
                unpack((target / "controller/profiles.b85").read_text())[
                    "working-artifacts-settings.json"
                ],
                (target / "controller/working-artifacts-settings.json").read_text(),
            )
            entry = runpy.run_path(str(ROOT / "scripts/bundle_controller.py"))
            event = event_for("status", "ticket", root="root", profile="working-artifacts")
            with patch("collegium_pipeline.ticket_cloud.dispatch", return_value=0) as dispatch:
                entry["main"](
                    event, root=target / "controller", environ={"PIPELINE_CONTROL_KEY": "test-only"}
                )
            self.assertEqual(dispatch.call_args.args[2], current)
            self.assertIn(
                config_digest(intended_execution(self.legacy)),
                dispatch.call_args.kwargs["profiles"],
            )
            self.assertIn(
                config_digest(intended_execution(current)), dispatch.call_args.kwargs["profiles"]
            )
            with self.assertRaises(PolicyError):
                event_for("start", "epic", payload={}, profile="working-artifacts")

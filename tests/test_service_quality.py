import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from collegium_pipeline.config import config_digest, load_config
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.operator import event_for
from collegium_pipeline.recovery import (
    intended_execution,
    recovery_profiles,
    resolve_recovery_profile,
)
from collegium_pipeline.service_quality import COMMANDS, profile


class ServiceQualityTests(unittest.TestCase):
    def test_quality_profile_preserves_legacy_recovery_and_pinned_authority(self):
        for path in [
            "config/dev/claude-service.json",
            "config/dev/review-gates-service.json",
            ".github/lap/collegium-pipeline-dev/controller/working-settings.json",
        ]:
            with self.subTest(path=path):
                original = load_config(path)
                before = copy.deepcopy(original)
                quality = profile(original)
                self.assertEqual(original, before)
                self.assertNotEqual(config_digest(original), config_digest(quality))
                self.assertEqual(quality["validation_commands"], COMMANDS)
                self.assertEqual(quality["repair_validation_commands"], COMMANDS)
                self.assertNotIn("service_test", quality)
                for key in [
                    "workers",
                    "native_broker",
                    "recovery_store",
                    "allowed_paths",
                    "required_checks",
                ]:
                    self.assertEqual(quality[key], original[key])
                registry = recovery_profiles(original, quality)
                old = intended_execution(original)
                self.assertEqual(
                    resolve_recovery_profile(quality, config_digest(old), registry), old
                )
        for name in ("service-quality", "working-quality"):
            event = event_for("prepare", "ticket", profile=name, payload={"task": "fixture"})
            self.assertEqual(event["profile"], name)
            with self.assertRaises(PolicyError):
                event_for("prepare", "epic", profile=name, payload={})

    def test_real_lint_and_format_checks_fail_before_review_without_changing_candidate(self):
        import sys

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "candidate.py"
            path.write_text("import math\n\nvalue=1\n\n")
            before = path.read_bytes()
            for args in [["check", str(path)], ["format", "--check", str(path)]]:
                result = subprocess.run([sys.executable, "-m", "ruff", *args], capture_output=True)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(path.read_bytes(), before)
            path.write_text("value = 1\n")
            for args in [["check", str(path)], ["format", "--check", str(path)]]:
                result = subprocess.run([sys.executable, "-m", "ruff", *args], capture_output=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_quality_profile_is_packaged_and_selected_by_installed_ticket_controller(self):
        import contextlib
        import io
        import runpy
        from unittest.mock import patch

        module = runpy.run_path("scripts/bundle_controller.py")
        for name in ("service-quality", "working-quality"):
            with self.subTest(profile=name), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                config = load_config(".github/lap/collegium-pipeline-dev/controller/settings.json")
                working = load_config(
                    ".github/lap/collegium-pipeline-dev/controller/working-settings.json"
                )
                epic = load_config(
                    ".github/lap/collegium-pipeline-dev/controller/epic-settings.json"
                )
                quality = profile(config if name == "service-quality" else working)
                for filename, value in [
                    ("settings.json", config),
                    ("epic-settings.json", epic),
                    ("working-settings.json", working),
                    (name + "-settings.json", quality),
                ]:
                    (root / filename).write_text(json.dumps(value))
                event = {
                    "action": "ticket",
                    "operation": "status",
                    "profile": name,
                    "run_id": "root",
                }
                with (
                    patch("collegium_pipeline.ticket_cloud.dispatch", return_value=0) as dispatch,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    module["main"](event, root=root, environ={"PIPELINE_CONTROL_KEY": "test"})
                self.assertEqual(dispatch.call_args.args[2], quality)
                self.assertEqual(dispatch.call_args.kwargs["jira_config"], epic)
                registry = dispatch.call_args.kwargs["profiles"]
                self.assertIn(config_digest(intended_execution(config)), registry)
                self.assertIn(config_digest(intended_execution(working)), registry)
                self.assertIn(config_digest(intended_execution(quality)), registry)

    def test_working_quality_operator_targets_its_installed_settings(self):
        from unittest.mock import Mock

        from collegium_pipeline.operator import submit

        quality = profile(
            load_config(".github/lap/collegium-pipeline-dev/controller/working-settings.json")
        )
        owner = quality["recovery_store"]["owner"]
        http = Mock()
        http.request.side_effect = [
            (
                {
                    "current": {
                        "files": {"controller/working-quality-settings.json": json.dumps(quality)}
                    }
                },
                None,
            ),
            ({"status": "paused", "project_id": quality["project_id"]}, None),
            ({"run": {"id": "run_test"}}, None),
        ]
        event = event_for("status", "ticket", root="root", profile="working-quality")
        with tempfile.TemporaryDirectory() as folder:
            receipt = submit(http, Path(folder) / "receipt.json", "ticket", event, config=quality)
        self.assertEqual(receipt["automation_id"], owner)
        self.assertEqual(http.request.call_args.args[1], "/api/automations/" + owner + "/run")

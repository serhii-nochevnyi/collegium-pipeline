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
        for path in ["config/dev/claude-service.json", "config/dev/review-gates-service.json"]:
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
        event = event_for(
            "prepare", "ticket", profile="service-quality", payload={"task": "fixture"}
        )
        self.assertEqual(event["profile"], "service-quality")
        with self.assertRaises(PolicyError):
            event_for("prepare", "epic", profile="service-quality", payload={})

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
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = load_config(".github/lap/collegium-pipeline-dev/controller/settings.json")
            epic = load_config(".github/lap/collegium-pipeline-dev/controller/epic-settings.json")
            quality = profile(config)
            for name, value in [
                ("settings.json", config),
                ("epic-settings.json", epic),
                ("service-quality-settings.json", quality),
            ]:
                (root / name).write_text(json.dumps(value))
            event = {
                "action": "ticket",
                "operation": "status",
                "profile": "service-quality",
                "run_id": "root",
            }
            with (
                patch("collegium_pipeline.ticket_cloud.dispatch", return_value=0) as dispatch,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                module["main"](event, root=root, environ={"PIPELINE_CONTROL_KEY": "test"})
            self.assertEqual(dispatch.call_args.args[2], quality)
            self.assertEqual(dispatch.call_args.kwargs["jira_config"], epic)
            profiles = dispatch.call_args.kwargs["profiles"]
            self.assertIn(config_digest(intended_execution(config)), profiles)
            self.assertIn(config_digest(intended_execution(quality)), profiles)

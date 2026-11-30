"""Working service overlay reuses the real broker and normal repaired validation."""

import copy
import runpy
import unittest
from unittest.mock import Mock, patch

import test_working_profile as profiles

from collegium_pipeline.config import load_config
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.service_test import candidate_gate
from collegium_pipeline.working_service import INITIAL, PATH, REPAIRED, service_config


class WorkingServiceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = profiles.WorkingProfileTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.working = load_config(self.fixture.controller / "working-settings.json")

    def test_overlay_preserves_working_authority_and_full_post_repair_validation(self):
        before = copy.deepcopy(self.working)
        service = service_config(self.working)
        self.assertEqual(self.working, before)
        for key in ("native_broker", "workers", "allowed_paths", "recovery_store", "repository"):
            self.assertEqual(service[key], self.working[key])
        self.assertEqual(service["validation_commands"], [["python3", "-m", "py_compile", PATH]])
        self.assertEqual(service["repair_validation_commands"], self.working["validation_commands"])
        self.assertFalse(service["execution_enabled"] or service["broker_enabled"])

    def test_exact_initial_candidate_and_repair_require_actual_red_evidence(self):
        service = service_config(self.working)
        candidate_gate(service, {"cycle": 0}, {PATH: INITIAL})
        with self.assertRaises(PolicyError):
            candidate_gate(service, {"cycle": 0}, {PATH: REPAIRED})
        with self.assertRaises(PolicyError):
            candidate_gate(service, {"cycle": 1}, {PATH: REPAIRED})
        candidate_gate(service, {"cycle": 1, "service_red": {"verified": True}}, {PATH: REPAIRED})

    def test_native_entry_uses_fixed_overlay_and_shared_trusted_registry(self):
        module = runpy.run_path(str(profiles.ROOT / "scripts/bundle_controller.py"))
        handler = Mock(return_value=0)
        event = {"action": "working-service", "mode": "run"}
        with patch.dict(module["main"].__globals__, cloud_service=handler):
            module["main"](
                event,
                root=self.fixture.controller,
                environ={
                    "PIPELINE_CONTROL_KEY": "fixture-key",
                    "ARANARIUM_STATE_DIR": str(self.fixture.root),
                },
                http=Mock(),
            )
        args, kwargs = handler.call_args
        self.assertIs(args[0], event)
        self.assertEqual(args[2], service_config(self.working))
        self.assertEqual(args[1], self.fixture.root / "collegium-pipeline")
        self.assertTrue(kwargs["working"])
        from collegium_pipeline.config import config_digest
        from collegium_pipeline.recovery import intended_execution

        self.assertIn(config_digest(intended_execution(args[2])), kwargs["profiles"])

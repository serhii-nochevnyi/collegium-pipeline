"""Working epic uses normal worker/validation policy and isolated signed integration."""

import contextlib
import copy
import io
import json
import runpy
import sys
import types
import unittest
from unittest.mock import Mock, patch

import test_working_profile as profiles

from collegium_pipeline.config import load_config
from collegium_pipeline.epic_service import graph, run
from collegium_pipeline.working_epic import broker_policy, service_config


class WorkingEpicTests(unittest.TestCase):
    def setUp(self):
        self.fixture = profiles.WorkingProfileTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.parent = load_config(self.fixture.controller / "working-settings.json")
        self.spec = json.loads((self.fixture.controller / "working-epic-service.json").read_text())
        self.config = service_config(self.parent, self.spec)

    def test_working_overlay_preserves_quality_and_scopes_independent_children(self):
        parent = copy.deepcopy(self.parent)
        config = service_config(parent, self.spec)
        self.assertEqual(parent, self.parent)
        for key in ("workers", "validation_commands", "allowed_paths", "model_connection_id"):
            self.assertEqual(config[key], parent[key])
        self.assertNotEqual(config["native_broker"], parent["native_broker"])
        self.assertFalse(config["execution_enabled"] or config["broker_enabled"])
        g = graph(config)
        self.assertEqual([n["depends_on"] for n in g["tickets"]], [[], [], ["A", "B"]])
        self.assertEqual(len({n["paths"][0] for n in g["tickets"]}), 3)
        self.assertTrue(all(len(n["paths"]) == 1 for n in g["tickets"]))

    def test_adapter_scope_keeps_working_paths_and_rejects_main_as_integration_base(self):
        stub = types.ModuleType("epic_service_broker")
        with patch.dict(sys.modules, {"epic_service_broker": stub}):
            module = runpy.run_path(str(profiles.ROOT / "scripts/working_epic_broker.py"))
        scope = {k: self.config[k] for k in ("repository", "base_branch", "allowed_paths")}
        policy = broker_policy(self.config, self.spec)
        module["fixed_scope"](scope, policy)
        with self.assertRaises(ValueError):
            module["fixed_scope"]({**scope, "base_branch": "main"}, policy)
        self.assertEqual(len(policy["fixtures"]), 3)
        self.assertEqual(policy["working_paths"], self.parent["allowed_paths"])

    def test_installed_profile_preflight_checks_scope_without_admission_or_workers(self):
        state = self.fixture.root / "state"
        hooks = {
            "cloud_identity": lambda _: {"automation_id": self.config["recovery_store"]["owner"]}
        }
        with (
            patch("collegium_pipeline.epic_service.ScriptTransport.scope") as scope,
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(
                run(
                    {"action": "working-epic-service", "mode": "preflight"},
                    state,
                    self.config,
                    {"PIPELINE_CONTROL_KEY": "fixture"},
                    Mock(),
                    hooks,
                ),
                0,
            )
        scope.assert_called_once()
        result = json.loads(out.getvalue().split("COLLEGIUM_EPIC_SERVICE_PREFLIGHT=")[1])
        self.assertEqual(result["allowed_paths"], self.parent["allowed_paths"])
        self.assertFalse(result["agent_started"])
        self.assertFalse(state.exists())

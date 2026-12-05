"""Basic DEV profile builds independently of the installed PROD profiles."""

import json
import runpy
import tempfile
import unittest
from pathlib import Path

from collegium_pipeline.config import load_config
from collegium_pipeline.credentials import DEV_SERVER, MCP_ENDPOINTS
from collegium_pipeline.domain import PolicyError

ROOT = Path(__file__).resolve().parents[1]
BUILD = runpy.run_path(str(ROOT / "scripts/build_bundle.py"))["build"]


class DevProfileTests(unittest.TestCase):
    def test_dev_build_uses_its_workers_profiles_and_paused_scripts(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            c = json.loads((ROOT / "config/claude-service.json").read_text())
            c.update(
                server=DEV_SERVER,
                mcp_endpoint=MCP_ENDPOINTS[DEV_SERVER],
                project_id="prj_dev",
                space_id="spc_dev",
                github_connection_id="ghc_dev",
                model_connection="platform/litellm",
                model_connection_id="mcn_dev",
            )
            c.pop("recovery_store", None)
            c["native_broker"] = {"automation_id": "aut_dev_broker", "approved_digest": "d" * 64}
            for role, b in c["workers"].items():
                b.update(
                    agent_id="agent_dev_" + role.replace(":", "_"),
                    project_id="prj_dev",
                    model_connection_id="mcn_dev",
                    api_model="anthropic/claude-" + b["selection"]["model"] + "-5-5",
                )
            path = root / "settings.json"
            path.write_text(json.dumps(c))
            policy = json.loads((ROOT / "config/epic-policy.json").read_text())
            policy.pop("working_broker", None)
            policy["epic"]["jira"] = None
            (root / "epic-policy.json").write_text(json.dumps(policy))
            integrations = root / "integrations.json"
            integrations.write_text(
                json.dumps(
                    {"connections": [], "status": [], "bindings": {}, "role_connections": {}}
                )
            )
            output = root / "bundle"
            result = BUILD(path, integrations, output, runtime_cutover=True)
            self.assertEqual(result["agents"], 8)
            manifest = json.loads((output / "lap.yaml").read_text())
            carriers = [a for a in manifest["automations"] if a["name"].startswith("runtime-")]
            self.assertEqual(
                result["automations"],
                2 + len(carriers) + int((output / "controller/runtime-source.json").exists()),
            )
            for carrier in carriers:
                for grant in ("secrets", "variables", "repositories", "mcp_servers"):
                    self.assertEqual(carrier["script"][grant], [])

            self.assertTrue(all(a["start"] == "paused" for a in manifest["automations"]))
            self.assertTrue(all(a["model_connection"] == "litellm" for a in manifest["agents"]))
            self.assertTrue(
                all(a["model"].startswith("anthropic/claude-") for a in manifest["agents"])
            )
            settings = load_config(output / "controller/settings.json")
            self.assertEqual(settings["server"], DEV_SERVER)
            self.assertFalse(settings["execution_enabled"])
            self.assertFalse(settings["broker_enabled"])
            self.assertFalse((output / "controller/investigation-settings.json").exists())

    def test_dev_and_prod_endpoints_must_stay_paired(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            c = json.loads((ROOT / "config/claude-service.json").read_text())
            c["server"] = DEV_SERVER
            path.write_text(json.dumps(c))
            with self.assertRaises(PolicyError):
                load_config(path)
            c["mcp_endpoint"] = MCP_ENDPOINTS[DEV_SERVER]
            path.write_text(json.dumps(c))
            self.assertEqual(load_config(path)["server"], DEV_SERVER)

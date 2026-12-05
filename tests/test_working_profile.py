"""Explicit DEV working authority keeps existing service admissions unchanged."""

import base64
import json
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from collegium_pipeline.config import config_digest, load_config
from collegium_pipeline.recovery import (
    intended_execution,
    recovery_profiles,
    resolve_recovery_profile,
)

ROOT = Path(__file__).resolve().parents[1]
BUILD = runpy.run_path(str(ROOT / "scripts/build_bundle.py"))["build"]
ENTRY = runpy.run_path(str(ROOT / "scripts/bundle_controller.py"))["main"]


class WorkingProfileTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        BUILD(
            ROOT / "config/dev/claude-service.json",
            ROOT / "config/dev/integrations.json",
            self.root,
            runtime_cutover=True,
        )
        self.controller = self.root / "controller"

    def test_separate_profile_and_claim_preserve_existing_settings_and_bindings(self):
        for name in (
            "settings.json",
            "epic-settings.json",
            "epic-service-settings.json",
            "investigation-settings.json",
        ):
            self.assertEqual(
                (self.controller / name).read_bytes(),
                (ROOT / ".github/lap/collegium-pipeline-dev/controller" / name).read_bytes(),
            )
        working = load_config(self.controller / "working-settings.json")
        base = load_config(self.controller / "settings.json")
        policy = json.loads((ROOT / "config/dev/working-policy.json").read_text())
        self.assertEqual(working["workers"], base["workers"])
        self.assertEqual(working["allowed_paths"], policy["allowed_paths"])
        self.assertNotEqual(working["native_broker"], base["native_broker"])
        self.assertNotIn("service_test", working)
        self.assertFalse(working["execution_enabled"] or working["broker_enabled"])
        claims = json.loads((self.root / "claims.json").read_text())
        self.assertEqual(
            claims["automation/" + policy["name"]], policy["native_broker"]["automation_id"]
        )
        manifest = json.loads((self.root / "lap.yaml").read_text())
        target_path = ROOT / "config/dev/target-resources.json"
        targets = json.loads(target_path.read_text())["resources"] if target_path.exists() else []
        for target in targets:
            self.assertEqual(claims["automation/" + target["name"]], target["automation_id"])
        repository_path = ROOT / "config/dev/target-repo-resources.json"
        repository_targets = (
            json.loads(repository_path.read_text())["resources"] if repository_path.exists() else []
        )
        for target in repository_targets:
            self.assertEqual(claims["automation/" + target["name"]], target["automation_id"])
            self.assertEqual(
                [a for a in manifest["automations"] if a["name"] == target["name"]][0]["start"],
                "paused",
            )
        provider_path = ROOT / "config/dev/provider-events-resources.json"
        if provider_path.exists():
            resources = json.loads(provider_path.read_text())
            for kind in ("owner", "store"):
                target = resources[kind]
                self.assertEqual(claims["automation/" + target["name"]], target["automation_id"])
        self.assertEqual(
            len(manifest["automations"]),
            (10 if (ROOT / "config/dev/working-epic-service.json").exists() else 8)
            + int((ROOT / "config/dev/epic-final-pr.json").exists())
            + 2 * int((ROOT / "config/dev/epic-delivery.json").exists())
            + int((ROOT / "config/dev/control-planes.json").exists())
            + int((ROOT / "config/dev/epic-native.json").exists())
            + 2 * int((ROOT / "config/dev/namespace-roles.json").exists())
            + sum(a["name"].startswith("runtime-") for a in manifest["automations"])
            + len(targets)
            + len(repository_targets)
            + 2 * int(provider_path.exists())
            + int((self.controller / "runtime-source.json").exists())
            + 3
            * int(
                (ROOT / "config/dev/mcp-pilot.json").exists()
                and json.loads((ROOT / "config/dev/mcp-pilot.json").read_text())["project_id"]
                == json.loads((self.root / "controller/settings.json").read_text())["project_id"]
            ),
        )
        self.assertTrue(all(a["start"] == "paused" for a in manifest["automations"]))
        registry = recovery_profiles(base, working)
        self.assertEqual(
            resolve_recovery_profile(base, config_digest(intended_execution(working)), registry),
            intended_execution(working),
        )

    def test_jira_writer_binding_keeps_investigation_read_only(self):
        manifest = json.loads((self.root / "lap.yaml").read_text())
        grants = {c["name"]: c["tools"] for c in manifest["connections"]}
        self.assertEqual(
            set(grants["pipeline-jira-export"]),
            {"getJiraIssue", "searchJiraIssuesUsingJql", "executeWrite"},
        )
        self.assertNotIn("executeWrite", grants["atlassian-rovo"])
        scripts = {a["name"]: a["script"] for a in manifest["automations"]}
        self.assertEqual(scripts["pipeline-controller"]["mcp_servers"], ["pipeline-jira-export"])
        self.assertNotIn("pipeline-jira-export", scripts["pipeline-investigate"]["mcp_servers"])
        integrations = json.loads((ROOT / "config/dev/integrations.json").read_text())
        bindings = integrations["bindings"]
        self.assertEqual(bindings["pipeline-jira-export"]["target"], "project/atlassian-rovo")
        self.assertNotEqual(
            bindings["pipeline-jira-export"]["connection_id"],
            bindings["atlassian-rovo"]["connection_id"],
        )

    def test_decision_routes_have_target_and_source_policy_in_installed_files(self):
        manifest = json.loads((self.root / "lap.yaml").read_text())
        for name, module, event in (
            (
                "pipeline-investigate",
                "investigation_cloud",
                {"action": "investigate", "operation": "decision-preview", "run_id": "reviewed"},
            ),
            (
                "pipeline-controller",
                "epic_cloud",
                {
                    "action": "epic",
                    "operation": "import-decision",
                    "profile": "working",
                    "decision": {},
                },
            ),
        ):
            job = self.root / name
            spec = next(a for a in manifest["automations"] if a["name"] == name)
            for path in spec["script"]["files"]:
                target = job / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((self.root / path).read_bytes())
            with patch("collegium_pipeline." + module + ".dispatch", return_value=0) as dispatch:
                ENTRY(event, root=job / "controller", environ={}, http=Mock())
            args, kwargs = dispatch.call_args
            self.assertIs(args[0], event)
            if name == "pipeline-investigate":
                self.assertEqual(
                    kwargs["delivery_config"],
                    load_config(self.controller / "working-settings.json"),
                )
            else:
                self.assertEqual(
                    kwargs["decision_owner"],
                    load_config(self.controller / "investigation-settings.json")["recovery_store"][
                        "owner"
                    ],
                )

    def test_native_event_explicitly_selects_working_without_changing_the_fenced_input(self):
        for selected in (False, True):
            event = {"action": "ticket", "operation": "status", "run_id": "existing"}
            if selected:
                event["profile"] = "working"
            with patch("collegium_pipeline.ticket_cloud.dispatch", return_value=0) as dispatch:
                ENTRY(
                    event,
                    root=self.controller,
                    environ={"ARANARIUM_STATE_DIR": str(self.root)},
                    http=Mock(),
                )
            args, kwargs = dispatch.call_args
            self.assertIs(args[0], event)
            expected = load_config(
                self.controller / ("working-settings.json" if selected else "settings.json")
            )
            self.assertEqual(args[2], expected)
            base = load_config(self.controller / "settings.json")
            self.assertIn(config_digest(intended_execution(base)), kwargs["profiles"])
            self.assertIn(
                config_digest(
                    intended_execution(load_config(self.controller / "working-settings.json"))
                ),
                kwargs["profiles"],
            )

    def test_actual_working_broker_ceiling_accepts_code_and_denies_control_plane_paths(self):
        from test_native_broker_remote import broker

        scope = json.loads((self.root / "working-broker/broker_scope.json").read_text())
        for path, accepted in [
            ("src/collegium_pipeline/epics.py", True),
            ("tests/test_task.py", True),
            ("docs/task.md", True),
            ("README.md", True),
            ("pyproject.toml", True),
            ("uv.lock", True),
            (".github/workflows/ci.yml", False),
            ("config/dev/working-policy.json", False),
            ("scripts/native_github_broker.py", False),
            (".env", False),
        ]:
            payload = {
                "fileChanges": {
                    "additions": [{"path": path, "contents": base64.b64encode(b"text").decode()}],
                    "deletions": [],
                }
            }
            if accepted:
                self.assertEqual(broker.decode_changes(scope, payload), {path: "text"})
            else:
                with self.assertRaises(ValueError):
                    broker.decode_changes(scope, payload)

"""Install/provision use one complete isolated helper closure and exact role claims."""

import copy
import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_epic_templates

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_templates import VALIDATION_ROOT, Template
from collegium_pipeline.namespace_client import role_config
from collegium_pipeline.namespace_package import add_to_bundle, automation, checked
from collegium_pipeline.native_broker import ScriptTransport

SOURCE = Path(__file__).resolve().parents[1]


def provision_receipt(config, role, name):
    body = automation(SOURCE, config, role, name)
    row = {
        "id": config["epic_delivery"]["native_broker" if role == "child" else "integration_broker"][
            "automation_id"
        ],
        "name": name,
        "project_id": config["project_id"],
        "status": "paused",
        "limits": body["limits"],
        "notify": body["notify"],
        "target": {
            **{
                k: body[k]
                for k in (
                    "executor",
                    "environment_ref",
                    "environment",
                    "size",
                    "command",
                    "secrets",
                    "repositories",
                )
            },
            "kind": "script",
            "code": {"source": "files"},
            "mcp_servers": [],
            "variables": [],
        },
        "triggers": [{**body["triggers"][0], "filters": {}, "id": "trg_fixture_" + role}],
    }
    code = {"current": {"files": body["code"]["files"]}}
    return {"name": name, **checked(row, code, body)}


class NamespacePackageTests(unittest.TestCase):
    def setUp(self):
        self.f = test_epic_templates.EpicTemplateTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.parent = {
            **self.f.parent,
            "github_connection_id": "ghc_platform_app",
            "broker_allow_paused_triggers": True,
        }
        initial = Template(self.parent, self.f.definition).profile(VALIDATION_ROOT)
        self.definition = copy.deepcopy(self.f.definition)
        self.receipts = {}
        for role, binding in (("child", "native_broker"), ("integration", "integration_broker")):
            receipt = provision_receipt(initial, role, "pipeline-namespace-" + role + "-v1")
            self.receipts[role] = receipt
            self.definition["delivery"][binding] = {
                k: receipt[k] for k in ("automation_id", "approved_digest")
            }
        self.config = Template(self.parent, self.definition).profile(VALIDATION_ROOT)

    def test_mode_profile_packages_v2_capabilities_and_current_writer(self):
        parent = {**self.parent, "pr_draft": True, "repair_pr_mode": "draft"}
        config = Template(parent, self.definition).profile(VALIDATION_ROOT)
        ceilings = []
        for role in ("child", "integration"):
            body = automation(SOURCE, config, role, "pipeline-namespace-" + role + "-v2")
            prefix = "epic-namespace/" + role + "/"
            files = body["code"]["files"]
            policy = json.loads(files[prefix + "namespace_scope.json"])
            self.assertEqual(policy["schema_version"], "epic-namespace-policy/v2")
            self.assertEqual(policy["child_pr"], {"draft": True, "mode_changes": True})
            scope = json.loads(files[prefix + "broker_scope.json"])
            self.assertTrue(scope["pr_draft"])
            self.assertTrue(scope["pr_mode_changes"])
            self.assertEqual(
                files[prefix + "native_github_broker.py"],
                (SOURCE / "scripts/native_github_broker.py").read_text(),
            )
            self.assertLess(sum(len(v.encode()) for v in files.values()), 256000)
            self.assertEqual(body["status"], "paused")
            ceilings.append({k: v for k, v in policy.items() if k != "role"})
        self.assertEqual(*ceilings)
        legacy = automation(SOURCE, self.config, "child", "legacy")
        self.assertEqual(
            legacy["code"]["files"]["epic-namespace/child/native_github_broker.py"],
            (SOURCE / "scripts/compat/native_github_broker_v1.py").read_text(),
        )

    def test_isolated_helper_closure_imports_both_roles_and_manifest_uses_same_bytes(self):
        manifest, claims, written = {"automations": []}, {}, {}
        roles = {}
        for role in ("child", "integration"):
            name = "pipeline-namespace-" + role + "-v1"
            roles[role] = self.receipts[role]
            body = automation(SOURCE, self.config, role, name)
            profile = role_config(self.config, role)
            aid = roles[role]["automation_id"]
            rows = {
                "/api/automations/" + aid: {**roles[role]["provisioned"], "id": aid, "name": name},
                "/api/automations/" + aid + "/code": {"current": {"files": body["code"]["files"]}},
                "/api/projects/" + profile["project_id"] + "/github-connections": {
                    "connections": [{"id": profile["github_connection_id"], "kind": "github_app"}]
                },
            }
            http = Mock()
            http.request.side_effect = lambda method, path, rows=rows: (rows[path], {})
            self.assertEqual(
                ScriptTransport(profile, http, None, VALIDATION_ROOT).scope()["kind"], "github_app"
            )
            self.assertEqual(body["status"], "paused")
            self.assertEqual(body["secrets"], ["project/PIPELINE_CONTROL_KEY"])
            self.assertLess(sum(len(v.encode()) for v in body["code"]["files"].values()), 256000)
            prefix = "epic-namespace/" + role + "/"
            self.assertIn(
                prefix + "collegium_pipeline/epic_namespace_cache.py", body["code"]["files"]
            )
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for path, text in body["code"]["files"].items():
                    destination = root / path
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_text(text)
                # -I drops cwd/PYTHONPATH, so the repository cannot fill a missing import.
                code = (
                    "import sys,json;sys.path.insert(0," + repr(str(root / prefix)) + ");"
                    "import epic_namespace_broker;"
                    "from collegium_pipeline.epic_namespace import ContextCache,policy_checked;"
                    "policy_checked(json.load(open("
                    + repr(str(root / prefix / "namespace_scope.json"))
                    + ")));"
                    "print(ContextCache.__module__)"
                )
                result = subprocess.run(
                    [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
                )
                self.assertEqual(result.stdout.strip(), "collegium_pipeline.epic_namespace_cache")
        spec = {"schema_version": "epic-namespace-resources/v1", "roles": roles}
        add_to_bundle(SOURCE, self.config, spec, manifest, claims, written.__setitem__)
        for row in manifest["automations"]:
            role = next(role for role, value in roles.items() if value["name"] == row["name"])
            body = automation(SOURCE, self.config, role, row["name"])
            self.assertEqual(
                {name: written[name] for name in row["script"]["files"]}, body["code"]["files"]
            )
            self.assertEqual(row["script"]["command"], body["command"])
            self.assertEqual(claims["automation/" + row["name"]], roles[role]["automation_id"])
        add_to_bundle(
            SOURCE,
            self.config,
            spec,
            {"automations": []},
            {},
            lambda *_: None,
            retained_profiles=[self.config],
        )
        old = copy.deepcopy(self.definition)
        old["delivery"]["native_broker"]["approved_digest"] = "0" * 64
        with self.assertRaisesRegex(PolicyError, "overwrite a retained helper"):
            add_to_bundle(
                SOURCE,
                self.config,
                spec,
                {"automations": []},
                {},
                lambda *_: None,
                retained_profiles=[Template(self.parent, old).profile(VALIDATION_ROOT)],
            )
        changed_files = dict(
            automation(SOURCE, self.config, "child", roles["child"]["name"])["code"]["files"]
        )
        changed_files["epic-namespace/child/epic_namespace_broker.py"] += (
            "\n# Changed after provision\n"
        )
        with (
            patch("collegium_pipeline.namespace_package.files", return_value=changed_files),
            self.assertRaisesRegex(PolicyError, "provision receipt"),
        ):
            add_to_bundle(SOURCE, self.config, spec, {"automations": []}, {}, lambda *_: None)
        bad = copy.deepcopy(spec)
        bad["roles"]["child"]["approved_digest"] = "0" * 64
        with self.assertRaisesRegex(PolicyError, "installed current role"):
            add_to_bundle(SOURCE, self.config, bad, {"automations": []}, {}, lambda *_: None)

    def test_existing_helper_requires_exact_paused_closure_and_target(self):
        checked = runpy.run_path(str(SOURCE / "scripts/provision_epic_namespace.py"))["checked"]
        body = automation(SOURCE, self.config, "child", "pipeline-namespace-child-v1")
        target = {
            **{
                k: body[k]
                for k in (
                    "executor",
                    "environment_ref",
                    "environment",
                    "size",
                    "command",
                    "secrets",
                )
            },
            "kind": "script",
            "code": {"source": "files"},
            "repositories": [{**r, "type": "github_repository"} for r in body["repositories"]],
            "mcp_servers": [],
            "variables": [],
        }
        row = {
            "id": "aut_" + "7" * 32,
            "name": body["name"],
            "project_id": body["project_id"],
            "limits": body["limits"],
            "notify": body["notify"],
            "status": "paused",
            "target": target,
            "triggers": [{**body["triggers"][0], "filters": {}, "id": "trg_fixture"}],
        }
        code = {"current": {"files": body["code"]["files"]}}
        pin = checked(row, code, body)
        self.assertEqual(pin["automation_id"], row["id"])
        definition = copy.deepcopy(self.f.definition)
        definition["delivery"]["native_broker"] = {
            k: pin[k] for k in ("automation_id", "approved_digest")
        }
        profile = Template(self.parent, definition).profile(VALIDATION_ROOT)
        paths = {
            "/api/automations/" + row["id"]: row,
            "/api/automations/" + row["id"] + "/code": code,
            "/api/projects/" + profile["project_id"] + "/github-connections": {
                "connections": [{"id": profile["github_connection_id"], "kind": "github_app"}]
            },
        }
        http = Mock()
        http.request.side_effect = lambda method, path: (paths[path], {})
        self.assertEqual(
            ScriptTransport(profile, http, None, VALIDATION_ROOT).scope()["kind"], "github_app"
        )
        changed = copy.deepcopy(code)
        changed["current"]["files"].pop(
            "epic-namespace/child/collegium_pipeline/epic_namespace_cache.py"
        )
        with self.assertRaisesRegex(PolicyError, "separately reviewed version"):
            checked(row, changed, body)
        with self.assertRaisesRegex(PolicyError, "separately reviewed version"):
            checked({**row, "status": "active"}, code, body)


if __name__ == "__main__":
    unittest.main()

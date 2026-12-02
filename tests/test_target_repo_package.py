"""One frozen repository helper is claimed with the exact installed template grant."""

import copy
import unittest
from pathlib import Path

import test_target_repo

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import target_repo_package
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_templates import VALIDATION_ROOT, Template
from collegium_pipeline.native_broker import binding_digest


class RepositoryPackageTests(unittest.TestCase):
    def test_exact_resource_and_grant_are_installed_together_paused(self):
        fixture = test_target_repo.RepositoryTargetTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        source = Path(__file__).resolve().parents[1]
        policy = fixture.ceiling
        body = target_repo_package.automation(source, policy, "ghc_test", "repo-target")
        row = {
            "id": "aut_" + "9" * 32,
            "name": body["name"],
            "project_id": body["project_id"],
            "status": "paused",
            "running_run_id": None,
            "notify": "none",
            "limits": body["limits"],
            "triggers": [{**body["triggers"][0], "filters": {}}],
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
                "mcp_servers": [],
                "variables": [],
                "code": {"source": "files"},
            },
        }
        binding = {
            "automation_id": row["id"],
            "approved_digest": binding_digest(row, {"current": {"files": body["code"]["files"]}}),
        }
        definition = copy.deepcopy(fixture.f.definition)
        definition["execution"]["target_policy"] = {
            "schema_version": "epic-target-grant/v1",
            "mode": "disjoint_once",
            "max_advances": 1,
            "ceiling_digest": contract.identity(policy),
            "helper_binding": binding,
        }
        fixture.f.parent["github_connection_id"] = "ghc_test"
        template = Template(fixture.f.parent, definition)
        config = {**template.profile(VALIDATION_ROOT), "github_connection_id": "ghc_test"}
        spec = {
            "schema_version": "epic-target-repo-resources/v1",
            "resources": [
                {
                    "name": body["name"],
                    **binding,
                    "files_digest": contract.identity(body["code"]["files"]),
                    "policy": policy,
                    "provisioned": row,
                }
            ],
        }
        manifest, claims, written = {"automations": []}, {}, {}
        target_repo_package.add_to_bundle(
            source,
            config,
            [fixture.legacy, template],
            spec,
            manifest,
            claims,
            lambda path, text: written.update({path: text}),
        )
        self.assertEqual(claims, {"automation/repo-target": row["id"]})
        self.assertEqual(written, body["code"]["files"])
        self.assertEqual(manifest["automations"][0]["start"], "paused")
        self.assertEqual(manifest["automations"][0]["script"]["secrets"], ["PIPELINE_CONTROL_KEY"])
        broken = copy.deepcopy(spec)
        broken["resources"][0]["files_digest"] = "0" * 64
        untouched = {}
        with self.assertRaisesRegex(PolicyError, "exact provisioned closure"):
            target_repo_package.add_to_bundle(
                source,
                config,
                [template],
                broken,
                {"automations": []},
                {},
                lambda path, text: untouched.update({path: text}),
            )
        self.assertEqual(untouched, {})

        foreign = copy.deepcopy(spec)
        foreign["resources"][0]["provisioned"].update(id="aut_" + "a" * 32, name="unrelated-row")
        with self.assertRaisesRegex(PolicyError, "another actual helper"):
            target_repo_package.add_to_bundle(
                source,
                config,
                [template],
                foreign,
                {"automations": []},
                {},
                lambda path, text: untouched.update({path: text}),
            )
        self.assertEqual(untouched, {})

        retained_parent = copy.deepcopy(fixture.f.parent)
        retained_parent["recovery_store"]["owner"] = binding["automation_id"]
        retained = Template(retained_parent, fixture.f.definition)
        with self.assertRaisesRegex(PolicyError, "retained delivery role"):
            target_repo_package.add_to_bundle(
                source,
                config,
                [template, retained],
                spec,
                {"automations": []},
                {},
                lambda path, text: untouched.update({path: text}),
            )
        other_connection = copy.deepcopy(fixture.f.parent)
        other_connection["github_connection_id"] = "ghc_alternate"
        mismatched = Template(other_connection, definition)
        with self.assertRaisesRegex(PolicyError, "frozen GitHub connection"):
            target_repo_package.add_to_bundle(
                source,
                config,
                [mismatched],
                spec,
                {"automations": []},
                {},
                lambda path, text: untouched.update({path: text}),
            )
        self.assertEqual(untouched, {})

"""The new literal helper is an exact paused bundle claim, not an external drift."""

import copy
import unittest
from pathlib import Path

import test_target_registry
import test_target_state

from collegium_pipeline import target_package
from collegium_pipeline.domain import PolicyError, digest
from collegium_pipeline.target_registry import Registry


class ManagedTargetTests(unittest.TestCase):
    def setUp(self):
        self.s = test_target_state.TargetStateTests()
        self.s.setUp()
        self.addCleanup(self.s.doCleanups)
        self.s.probe()
        self.source = Path(__file__).resolve().parents[1]
        f, engine, root = self.s.f, self.s.engine, self.s.root
        entry = test_target_registry.registry_for(f, engine, root).entries[root]
        self.bundle_config = {**engine.config, "github_connection_id": "ghc_test"}
        self.body = target_package.automation(
            self.source,
            f.policy,
            self.bundle_config["github_connection_id"],
            "pipeline-literal-target-v1",
            probe_policy=entry["probe_policy"],
        )
        body = self.body
        row = {
            "id": f.binding["automation_id"],
            "name": body["name"],
            "project_id": body["project_id"],
            "status": body["status"],
            "running_run_id": None,
            "notify": body["notify"],
            "limits": body["limits"],
            "triggers": [{**body["triggers"][0], "filters": {}}],
            "target": {
                "kind": "script",
                "code": {"source": "files"},
                "mcp_servers": [],
                "variables": [],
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
            },
        }
        binding = target_package.checked(row, {"current": {"files": body["code"]["files"]}}, body)
        self.registry = Registry(
            {
                "schema_version": "epic-target-registry/v1",
                "entries": [{**entry, "binding": binding}],
            }
        )
        self.spec = {
            "schema_version": "epic-target-resources/v1",
            "resources": [
                {
                    "root_id": root,
                    "name": body["name"],
                    **binding,
                    "files_digest": digest(body["code"]["files"]),
                    "provisioned": {
                        k: row[k]
                        for k in ("project_id", "target", "status", "triggers", "limits", "notify")
                    },
                }
            ],
        }

    def test_exact_helper_files_and_claim_are_reproducible_and_paused(self):
        manifest, claims, files = {"automations": []}, {}, {}
        target_package.add_to_bundle(
            self.source,
            self.bundle_config,
            self.registry,
            self.spec,
            manifest,
            claims,
            lambda name, text, saved=files: saved.update({name: text}),
        )
        self.assertEqual(files, self.body["code"]["files"])
        self.assertEqual(manifest["automations"][0]["start"], "paused")
        self.assertEqual(manifest["automations"][0]["script"]["files"], list(files))
        self.assertEqual(
            claims, {"automation/" + self.body["name"]: self.s.f.binding["automation_id"]}
        )
        self.assertLess(sum(len(v.encode()) for v in files.values()), 256000)
        self.assertNotIn("repositories", manifest["automations"][0])

    def test_changed_files_or_existing_resource_identity_refuse_before_bundle_writes(self):
        for collision in (False, True):
            with self.subTest(collision=collision):
                spec = copy.deepcopy(self.spec)
                claims = (
                    {"automation/existing": self.s.f.binding["automation_id"]} if collision else {}
                )
                if not collision:
                    spec["resources"][0]["files_digest"] = "0" * 64
                manifest, files = {"automations": []}, {}
                with self.assertRaises(PolicyError):
                    target_package.add_to_bundle(
                        self.source,
                        self.bundle_config,
                        self.registry,
                        spec,
                        manifest,
                        claims,
                        lambda name, text, saved=files: saved.update({name: text}),
                    )
                self.assertEqual(files, {})
                self.assertEqual(manifest["automations"], [])

    def test_unclaimed_retained_role_identity_is_protected(self):
        retained = copy.deepcopy(self.bundle_config)
        retained["epic_delivery"]["final_broker"]["automation_id"] = self.spec["resources"][0][
            "automation_id"
        ]
        files = {}
        with self.assertRaisesRegex(PolicyError, "retained owner or delivery"):
            target_package.add_to_bundle(
                self.source,
                self.bundle_config,
                self.registry,
                self.spec,
                {"automations": []},
                {},
                lambda name, text: files.update({name: text}),
                retained_profiles=[retained],
            )
        self.assertEqual(files, {})

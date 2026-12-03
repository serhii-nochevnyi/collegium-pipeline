"""Closed standalone files stay separate from the near-full controller runtime."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_provider_events

from collegium_pipeline.domain import PolicyError, digest
from collegium_pipeline.provider_package import MODULES, add_to_bundle, files


class ProviderPackageTests(unittest.TestCase):
    def test_controller_changes_retain_exact_receipt_bound_component_sources(self):
        compiled = files(self.root, self.policy, self.binding)
        resources = self.resources()
        changed = {prefix: dict(code) for prefix, code in compiled.items()}
        for prefix, code in changed.items():
            code[prefix + "/collegium_pipeline/domain.py"] += "\n# New controller type\n"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for code in compiled.values():
                for path, text in code.items():
                    target = root / ".github/lap/collegium-pipeline-dev" / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(text)
            written = {}
            with patch("collegium_pipeline.provider_package.files", return_value=changed):
                add_to_bundle(
                    root,
                    self.policy,
                    resources,
                    {"automations": []},
                    {},
                    lambda path, text: written.update({path: text}),
                )
                self.assertEqual(
                    written, {p: t for code in compiled.values() for p, t in code.items()}
                )
                changed["provider-events"]["provider-events/policy.json"] = "{}"
                with self.assertRaises(PolicyError):
                    add_to_bundle(
                        root,
                        self.policy,
                        resources,
                        {"automations": []},
                        {},
                        lambda *_: self.fail("Changed policy must not emit retained files"),
                    )

    def setUp(self):
        fixture = test_provider_events.ProviderEventsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.policy = fixture.policy
        self.binding = {"automation_id": "aut_" + "6" * 32, "approved_digest": "a" * 64}
        self.root = Path(__file__).resolve().parents[1]

    def test_owner_and_store_contain_exact_closed_sources_under_script_limits(self):
        groups = files(self.root, self.policy, self.binding)
        for prefix, code in groups.items():
            self.assertLessEqual(sum(len(s.encode()) for s in code.values()), 256000)
            self.assertEqual(json.loads(code[prefix + "/policy.json"]), self.policy)
            for name in MODULES:
                self.assertEqual(
                    code[prefix + "/collegium_pipeline/" + name + ".py"],
                    (self.root / "src/collegium_pipeline" / (name + ".py")).read_text(),
                )
        self.assertIn("provider-events/store-binding.json", groups["provider-events"])
        self.assertNotIn("provider-store/store-binding.json", groups["provider-store"])

    def test_store_cannot_be_its_own_processor(self):
        with self.assertRaises(PolicyError):
            files(self.root, self.policy, {**self.binding, "automation_id": self.policy["owner"]})

    def resources(self):
        compiled = files(self.root, self.policy, self.binding)
        return {
            "schema_version": "provider-component-resources/v1",
            "policy": self.policy,
            "binding": self.binding,
            **{
                kind: {
                    "automation_id": self.policy["owner"]
                    if kind == "owner"
                    else self.binding["automation_id"],
                    "name": "pipeline-" + prefix + "-v1",
                    "files_digest": digest(compiled[prefix]),
                }
                for kind, prefix in (("owner", "provider-events"), ("store", "provider-store"))
            },
        }

    def test_bundle_claims_exact_paused_native_pair_without_broadening_core(self):
        manifest, claims, written = {"automations": []}, {}, {}
        add_to_bundle(
            self.root,
            self.policy,
            self.resources(),
            manifest,
            claims,
            lambda path, text: written.update({path: text}),
        )
        self.assertEqual(len(claims), 2)
        self.assertEqual(len(written), 31)
        for automation in manifest["automations"]:
            self.assertEqual(automation["start"], "paused")
            self.assertEqual(automation["schedule"], "0 0 1 1 *")
            self.assertNotIn("mcp_servers", automation["script"])
        self.assertEqual(manifest["automations"][0]["script"]["repositories"][0]["access"], "read")
        self.assertNotIn("repositories", manifest["automations"][1]["script"])

    def test_bundle_refuses_changed_frozen_closure_or_cross_project_resource(self):
        resources = self.resources()
        resources["owner"]["files_digest"] = "0" * 64

        def write(path, text):
            self.fail("Invalid resources must not write bundle files")

        with self.assertRaises(PolicyError):
            add_to_bundle(self.root, self.policy, resources, {"automations": []}, {}, write)
        with self.assertRaises(PolicyError):
            add_to_bundle(
                self.root,
                {**self.policy, "project_id": "prj_" + "9" * 32},
                self.resources(),
                {"automations": []},
                {},
                write,
            )

    def test_pair_is_checked_before_writes_and_cannot_alias_existing_authority(self):
        def write(path, text):
            self.fail("Invalid pair must not emit either resource")

        resources = self.resources()
        resources["store"]["files_digest"] = "0" * 64
        manifest, claims = {"automations": []}, {}
        with self.assertRaises(PolicyError):
            add_to_bundle(self.root, self.policy, resources, manifest, claims, write)
        self.assertEqual(manifest, {"automations": []})
        self.assertEqual(claims, {})
        claims = {"automation/existing-core-controller": self.policy["owner"]}
        with self.assertRaises(PolicyError):
            add_to_bundle(self.root, self.policy, self.resources(), manifest, claims, write)

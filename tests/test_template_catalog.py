"""Installed catalog selection and real cloud admission/checkpoint boundaries."""

import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_namespace_publication

from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_cloud import dispatch
from collegium_pipeline.epic_templates import Template
from collegium_pipeline.operator import event_for
from collegium_pipeline.store import Journal
from collegium_pipeline.template_catalog import Catalog


class TemplateCatalogTests(unittest.TestCase):
    def setUp(self):
        self.f = test_namespace_publication.NamespacePublicationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        fixture = self.f.f.f.f
        self.parent, self.definition = (
            copy.deepcopy(fixture.parent),
            copy.deepcopy(fixture.definition),
        )
        self.template = Template(self.parent, self.definition)
        self.value = {
            "schema_version": "epic-template-registry/v1",
            "current": self.template.digest,
            "templates": [self.entry(self.parent)],
        }
        self.catalog = Catalog(self.value, {"working-artifacts": self.parent})
        self.profiles = self.catalog.registry(self.f.f.f.registry)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.graph = copy.deepcopy(self.f.engine.load(self.f.root)["graph"])
        self.graph["epic"]["source_id"] += "-cloud-template"
        for node in self.graph["tickets"]:
            node["task"]["source_id"] += "-cloud-template"
        self.hooks = {
            "cloud_identity": lambda _: self.f.gateway.identity,
            "cloud_fence": Mock(
                return_value=(self.state / "receipt.json", self.f.gateway.identity)
            ),
            "save_receipt": Mock(),
            "reconcile_controller": Mock(),
        }
        self.env = {"PIPELINE_CONTROL_KEY": self.f.f.f.store.key}

    def entry(self, parent):
        return {
            "digest": Template(parent, self.definition).digest,
            "parent_profile": "working-artifacts",
            "parent": copy.deepcopy(parent),
            "definition": copy.deepcopy(self.definition),
        }

    def call(self, operation, *, root=None):
        event = {"action": "epic", "operation": operation, "profile": "epic-template"}
        event.update(
            {"graph": self.graph} if operation in {"prepare", "start"} else {"run_id": root}
        )
        self.f.gateway.event = event
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = dispatch(
                event,
                self.state,
                self.parent,
                self.env,
                self.f.gateway,
                self.hooks,
                profiles=self.profiles,
                template_catalog=self.catalog,
            )
        self.assertEqual(code, 0)
        records = [
            line.split("=", 1)[1]
            for line in output.getvalue().splitlines()
            if line.startswith("COLLEGIUM_EPIC_RESULT=")
        ]
        return json.loads(records[-1])

    def test_prepare_status_and_single_start_use_canonical_root_profile_without_duplicates(self):
        first = self.call("prepare")
        root = first["run_id"]
        expected = self.template.profile(root, execution=True)
        self.assertEqual(first["admission_config_digest"], config_digest(expected))
        self.assertEqual(expected["base_branch"], "collegium-integration/" + root)
        self.assertNotEqual(
            first["admission_config_digest"], config_digest(self.catalog.preflight_profile())
        )
        journal = Journal(self.state / "journal.sqlite3")
        try:
            count = journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0]
            self.assertEqual(count, 4)
        finally:
            journal.close()
        again = self.call("prepare")
        self.assertEqual(again["run_id"], root)
        status = self.call("status", root=root)
        self.assertEqual(status["run_id"], root)
        self.assertFalse(status["paused"])
        with patch(
            "collegium_pipeline.epic_drive.drive",
            side_effect=lambda engine, run, **_: {"run_id": run, **engine.load(run)},
        ) as drive:
            started = self.call("start")
        self.assertEqual(started["run_id"], root)
        self.assertEqual(drive.call_count, 1)
        self.assertEqual(drive.call_args.args[0].config, expected)
        self.assertEqual(self.f.posts, [])
        journal = Journal(self.state / "journal.sqlite3")
        try:
            self.assertEqual(
                journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0], count
            )
        finally:
            journal.close()

    def test_retained_template_is_selected_after_current_version_changes(self):
        first = self.call("prepare")
        newer = {**self.parent, "pr_description": "next installed template"}
        current = self.entry(newer)
        self.catalog = Catalog(
            {
                **self.value,
                "current": current["digest"],
                "templates": [current, self.entry(self.parent)],
            },
            {"working-artifacts": newer},
        )
        self.profiles = self.catalog.registry(self.f.f.f.registry)
        self.assertEqual(self.call("prepare")["run_id"], first["run_id"])
        selected = self.catalog.read_profile(self.state, self.profiles, first["run_id"])
        self.assertEqual(selected, self.template.profile(first["run_id"], execution=True))
        event = event_for("start", "epic", payload=self.graph, profile="epic-template")
        self.assertEqual(event["operation"], "start")

    def test_snapshot_start_refuses_jira_identities_before_admission_or_drive(self):
        self.graph["epic"].update(source="jira", source_id="798330")
        self.graph["tickets"][0]["task"].update(source="jira", source_id="798331")
        with patch("collegium_pipeline.epic_drive.drive") as drive:
            with self.assertRaisesRegex(PolicyError, "canonical Jira intake"):
                self.call("start")
        drive.assert_not_called()
        journal = Journal(self.state / "journal.sqlite3")
        try:
            self.assertEqual(
                journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0], 0
            )
        finally:
            journal.close()

    def test_observation_window_version_preserves_admitted_checkpoint_profile(self):
        from collegium_pipeline.recovery import Checkpoints, checkpoint_origin_profile

        first = self.call("prepare")
        frozen = self.template.profile(first["run_id"], execution=True)
        downloaded = Checkpoints(frozen, self.f.gateway, self.env["PIPELINE_CONTROL_KEY"]).get()
        definition = copy.deepcopy(self.definition)
        definition["execution"]["observation_window_seconds"] = 6600
        template = Template(self.parent, definition)
        current = {**self.entry(self.parent), "definition": definition, "digest": template.digest}
        catalog = Catalog(
            {
                **self.value,
                "current": template.digest,
                "templates": [current, *self.value["templates"]],
            },
            {"working-artifacts": self.parent},
        )
        profiles = catalog.registry(self.f.f.f.registry)
        from collegium_pipeline.epic_drive import observation_seconds

        self.assertEqual(observation_seconds(catalog.preflight_profile()), 6600)
        self.assertEqual(
            catalog.preflight_profile().get("max_delivery_seconds"),
            frozen.get("max_delivery_seconds"),
        )
        self.assertEqual(
            checkpoint_origin_profile(catalog.recovery_profile(), downloaded, profiles), frozen
        )
        self.assertEqual(catalog.read_profile(self.state, profiles, first["run_id"]), frozen)
        self.assertEqual(
            template.profile(first["run_id"], execution=True)["max_total_tokens"],
            frozen["max_total_tokens"],
        )
        for window in (0, 6601, True, "6600"):
            with self.subTest(window=window), self.assertRaises(PolicyError):
                Template(
                    self.parent,
                    {
                        **definition,
                        "execution": {
                            **definition["execution"],
                            "observation_window_seconds": window,
                        },
                    },
                )

    def test_shared_recovery_scope_resolves_retained_root_after_final_broker_pin_changes(self):
        from collegium_pipeline.recovery import (
            Checkpoints,
            ExternalRecoveryRequired,
            checkpoint_origin_profile,
        )

        first = self.call("prepare")
        frozen = self.template.profile(first["run_id"], execution=True)
        downloaded = Checkpoints(frozen, self.f.gateway, self.env["PIPELINE_CONTROL_KEY"]).get()
        definition = copy.deepcopy(self.definition)
        definition["delivery"]["final_broker"]["approved_digest"] = "e" * 64
        current = {
            **self.entry(self.parent),
            "definition": definition,
            "digest": Template(self.parent, definition).digest,
        }
        self.catalog = Catalog(
            {
                **self.value,
                "current": current["digest"],
                "templates": [current, self.entry(self.parent)],
            },
            {"working-artifacts": self.parent},
        )
        self.profiles = self.catalog.registry(self.f.f.f.registry)
        self.assertEqual(
            checkpoint_origin_profile(self.catalog.recovery_profile(), downloaded, self.profiles),
            frozen,
        )
        self.hooks["cloud_fence"].side_effect = [
            ExternalRecoveryRequired("fixture prior owner"),
            (self.state / "receipt.json", self.f.gateway.identity),
        ]
        with patch(
            "collegium_pipeline.epic_drive.drive",
            side_effect=lambda engine, run, **_: {"run_id": run, **engine.load(run)},
        ):
            started = self.call("start")
        self.assertEqual(started["run_id"], first["run_id"])
        self.assertEqual(self.hooks["reconcile_controller"].call_args.args[0], self.parent)
        self.assertEqual(
            self.hooks["reconcile_controller"].call_args.kwargs["current_identity"],
            self.f.gateway.identity,
        )

    def test_mixed_retained_and_current_effects_resume_and_restore_under_exact_profiles(self):
        from collegium_pipeline.domain import digest
        from collegium_pipeline.recovery import Checkpoints, restore_checkpoint
        from collegium_pipeline.store import CheckpointError

        old = self.call("prepare")
        journal = Journal(self.state / "journal.sqlite3")
        try:
            child = next(iter(old["nodes"].values()))["run_id"]
            operation = {
                "kind": "broker",
                "run_id": child,
                "key": "branch",
                "operation": "branch",
                "payload": {"ref": "refs/heads/collegium/" + child, "sha": self.f.git.seed},
            }
            journal.record(
                child,
                "broker_intent",
                {
                    "key": "branch",
                    "operation": "branch",
                    "identity": digest(
                        {
                            "run": child,
                            "key": "branch",
                            "operation": "branch",
                            "payload": operation["payload"],
                        }
                    ),
                },
            )
            journal.before_effect = Mock(
                side_effect=RuntimeError("fixture checkpoint failed before write")
            )
            with self.assertRaises(CheckpointError):
                journal.checkpoint(operation)
        finally:
            journal.close()
        definition = copy.deepcopy(self.definition)
        definition["delivery"]["final_broker"]["approved_digest"] = "e" * 64
        current = {
            **self.entry(self.parent),
            "definition": definition,
            "digest": Template(self.parent, definition).digest,
        }
        self.catalog = Catalog(
            {
                **self.value,
                "current": current["digest"],
                "templates": [current, self.entry(self.parent)],
            },
            {"working-artifacts": self.parent},
        )
        self.profiles = self.catalog.registry(self.f.f.f.registry)
        for task in [self.graph["epic"], *[n["task"] for n in self.graph["tickets"]]]:
            task["source_id"] += "-current"
        new = self.call("prepare")
        with patch(
            "collegium_pipeline.epic_drive.drive",
            side_effect=lambda engine, run, **_: {"run_id": run, **engine.load(run)},
        ):
            resumed = self.call("resume", root=new["run_id"])
        self.assertEqual(resumed["run_id"], new["run_id"])
        current_profile = self.catalog.read_profile(self.state, self.profiles, new["run_id"])
        self.assertNotEqual(
            current_profile["epic_delivery"]["final_broker"],
            self.template.profile(old["run_id"])["epic_delivery"]["final_broker"],
        )
        checkpoints = Checkpoints(
            self.catalog.recovery_profile(), self.f.gateway, self.env["PIPELINE_CONTROL_KEY"]
        )
        downloaded = checkpoints.get()
        self.f.gateway.status = "failed"
        with tempfile.TemporaryDirectory() as folder:
            restored = restore_checkpoint(
                self.catalog.recovery_profile(),
                Path(folder),
                checkpoints,
                self.f.gateway,
                Mock(),
                checkpoint_data=downloaded,
                profiles=self.profiles,
            )
            imported = Journal(Path(folder) / "journal.sqlite3")
            try:
                self.assertEqual(
                    self.profiles.for_run(imported, child),
                    self.template.profile(old["run_id"], execution=True),
                )
                self.assertEqual(self.profiles.for_run(imported, new["run_id"]), current_profile)
            finally:
                imported.close()
        self.assertEqual(restored["workers"], [])
        self.assertEqual(self.f.posts, [])

    def test_imported_jira_snapshot_without_canonical_intake_is_rejected_by_registry(self):
        from collegium_pipeline.epic_templates import validate_membership

        self.graph["epic"].update(source="jira", source_id="798330")
        for index, node in enumerate(self.graph["tickets"]):
            node["task"].update(source="jira", source_id=str(798331 + index))
        # Construct an older unsafe admission at the original validation boundary.
        fixture = self.f.f.f.f
        with patch("collegium_pipeline.epic_templates.validate_membership", return_value=set()):
            engine, result = self.template.admit(self.f.engine.journal, self.graph, fixture.engine)
        with self.assertRaisesRegex(PolicyError, "Snapshot epic"):
            validate_membership(engine.journal, engine.config)
        with self.assertRaisesRegex(PolicyError, "Snapshot epic"):
            self.profiles.for_run(engine.journal, result["run_id"])

    def test_manual_resume_cancel_and_drain_use_the_selected_template_root(self):
        first = self.call("prepare")
        root = first["run_id"]
        with patch(
            "collegium_pipeline.epic_drive.drive",
            side_effect=lambda engine, run, **_: {"run_id": run, **engine.load(run)},
        ) as drive:
            resumed = self.call("resume", root=root)
        self.assertEqual(resumed["run_id"], root)
        self.assertEqual(
            drive.call_args.args[0].config, self.template.profile(root, execution=True)
        )
        cancelled = self.call("cancel", root=root)
        self.assertEqual(cancelled["state"], "cancelled")
        for task in [self.graph["epic"], *[n["task"] for n in self.graph["tickets"]]]:
            task["source_id"] += "-drain"
        second = self.call("prepare")
        drained = self.call("drain", root=second["run_id"])
        self.assertEqual(drained["state"], "drained")
        self.assertEqual(self.f.posts, [])

    def test_builder_validates_catalog_against_generated_parent_not_source_override(self):
        import runpy
        import shutil

        from collegium_pipeline.config import load_config

        source = Path(__file__).resolve().parents[1]
        build = runpy.run_path(str(source / "scripts/build_bundle.py"))["build"]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            profiles = root / "profiles"
            shutil.copytree(source / "config/dev", profiles)
            for optional in (
                "epic-templates.json",
                "namespace-roles.json",
                "decision-policy.json",
                "target-revisions.json",
                "target-resources.json",
                "target-repo-resources.json",
            ):
                (profiles / optional).unlink(missing_ok=True)
            build(
                source / "config/dev/claude-service.json",
                profiles / "integrations.json",
                root / "initial",
                profiles_dir=profiles,
                runtime_cutover=True,
            )
            actual = load_config(root / "initial/controller/working-artifacts-settings.json")
            definition = {
                "schema_version": "epic-template/v1",
                "integration_namespace": "collegium-integration/",
                "delivery": json.loads((profiles / "epic-native.json").read_text()),
                "execution": json.loads((profiles / "epic-execution.json").read_text()),
            }
            definition["delivery"].pop("integration_branch")
            definition["delivery"]["native_broker"] = {
                "automation_id": "aut_" + "6" * 32,
                "approved_digest": "6" * 64,
            }
            definition["delivery"]["integration_broker"] = {
                "automation_id": "aut_" + "7" * 32,
                "approved_digest": "7" * 64,
            }
            from test_namespace_package import provision_receipt

            from collegium_pipeline.epic_templates import VALIDATION_ROOT

            initial_profile = Template(actual, definition).profile(VALIDATION_ROOT)
            namespace_resources = {
                "schema_version": "epic-namespace-resources/v1",
                "roles": {
                    role: provision_receipt(
                        initial_profile, role, "pipeline-namespace-" + role + "-v1"
                    )
                    for role in ("child", "integration")
                },
            }
            for role, binding in (
                ("child", "native_broker"),
                ("integration", "integration_broker"),
            ):
                definition["delivery"][binding] = {
                    k: namespace_resources["roles"][role][k]
                    for k in ("automation_id", "approved_digest")
                }
            changed = {
                **actual,
                "pr_description": "source override must not control packaged parent",
            }
            template = Template(changed, definition)
            (profiles / "working-artifacts-settings.json").write_text(json.dumps(changed))
            (profiles / "epic-templates.json").write_text(
                json.dumps(
                    {
                        "schema_version": "epic-template-registry/v1",
                        "current": template.digest,
                        "templates": [
                            {
                                "digest": template.digest,
                                "parent_profile": "working-artifacts",
                                "parent": changed,
                                "definition": definition,
                            }
                        ],
                    }
                )
            )
            with self.assertRaisesRegex(PolicyError, "Current template parent"):
                build(
                    source / "config/dev/claude-service.json",
                    profiles / "integrations.json",
                    root / "refused",
                    profiles_dir=profiles,
                    runtime_cutover=True,
                )

            # A matching generated parent packages and loads even while the
            # unrelated source override remains present in the input directory.
            from collegium_pipeline.profile_bundle import unpack

            template = Template(actual, definition)
            (profiles / "epic-templates.json").write_text(
                json.dumps(
                    {
                        "schema_version": "epic-template-registry/v1",
                        "current": template.digest,
                        "templates": [
                            {
                                "digest": template.digest,
                                "parent_profile": "working-artifacts",
                                "parent": actual,
                                "definition": definition,
                            }
                        ],
                    }
                )
            )
            # A catalog alone preserves legacy working approvals. Explicit
            # template selection refuses incompatible proposal validation.
            build(
                source / "config/dev/claude-service.json",
                profiles / "integrations.json",
                root / "legacy-decision",
                profiles_dir=profiles,
                runtime_cutover=True,
            )
            policy = json.loads(
                (root / "legacy-decision/controller/decision-policy.json").read_text()
            )
            self.assertNotIn("delivery_profile", policy)
            (profiles / "decision-policy.json").write_text(
                json.dumps({"delivery_profile": "epic-template"})
            )
            with self.assertRaisesRegex(PolicyError, "decision validation policy differ"):
                build(
                    source / "config/dev/claude-service.json",
                    profiles / "integrations.json",
                    root / "incompatible-decision",
                    profiles_dir=profiles,
                    runtime_cutover=True,
                )
            (profiles / "namespace-roles.json").write_text(json.dumps(namespace_resources))
            investigation = json.loads((profiles / "investigation.json").read_text())
            investigation["validation_commands"] = actual["validation_commands"]
            (profiles / "investigation.json").write_text(json.dumps(investigation))
            build(
                source / "config/dev/claude-service.json",
                profiles / "integrations.json",
                root / "accepted",
                profiles_dir=profiles,
                runtime_cutover=True,
            )
            packed = unpack((root / "accepted/controller/profiles.b85").read_text())
            loaded = Catalog(
                json.loads(packed["epic-templates.json"]),
                {"working-artifacts": json.loads(packed["working-artifacts-settings.json"])},
            )
            self.assertEqual(loaded.current.digest, template.digest)
            policy = json.loads((root / "accepted/controller/decision-policy.json").read_text())
            self.assertEqual(policy["delivery_profile"], "epic-template")
            manifest = json.loads((root / "accepted/lap.yaml").read_text())
            claims = json.loads((root / "accepted/claims.json").read_text())
            for role, entry in namespace_resources["roles"].items():
                helper = next(
                    row for row in manifest["automations"] if row["name"] == entry["name"]
                )
                self.assertEqual(helper["start"], "paused")
                self.assertEqual(claims["automation/" + entry["name"]], entry["automation_id"])
                self.assertIn(
                    "epic-namespace/" + role + "/collegium_pipeline/epic_namespace_cache.py",
                    helper["script"]["files"],
                )
            investigator = next(
                row for row in manifest["automations"] if row["name"] == "pipeline-investigate"
            )
            self.assertIn("controller/profiles.b85", investigator["script"]["files"])
            self.assertIn("controller/decision-policy.json", investigator["script"]["files"])
            self.assertLess(
                sum(
                    len((root / "accepted" / name).read_bytes())
                    for name in investigator["script"]["files"]
                ),
                256000,
            )

    def test_event_cannot_supply_a_template_and_unbound_jira_is_refused(self):
        bad = copy.deepcopy(self.value)
        bad["templates"][0]["digest"] = "f" * 64
        with self.assertRaises(PolicyError):
            Catalog(bad, {"working-artifacts": self.parent})
        event = {
            "action": "epic",
            "operation": "start-jira",
            "profile": "epic-template",
            "key": "PDF-1",
        }
        self.f.gateway.event = event
        with self.assertRaisesRegex(PolicyError, "Configure.*mapping"):
            dispatch(
                event,
                self.state,
                self.parent,
                self.env,
                self.f.gateway,
                self.hooks,
                profiles=self.profiles,
                template_catalog=self.catalog,
            )
        journal = Journal(self.state / "journal.sqlite3")
        try:
            self.assertEqual(
                journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0], 0
            )
        finally:
            journal.close()


if __name__ == "__main__":
    unittest.main()

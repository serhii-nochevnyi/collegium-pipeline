"""Actual preview/approval seals into paused template delivery; no live model runs."""

import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_investigations
import test_template_catalog

from collegium_pipeline.credentials import DEV_SERVER
from collegium_pipeline.decision_handoff import approve, preview
from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.epic_cloud import dispatch
from collegium_pipeline.epic_templates import Template
from collegium_pipeline.operator import event_for
from collegium_pipeline.platform import agent_digest
from collegium_pipeline.recovery import Checkpoints, restore_checkpoint
from collegium_pipeline.store import Journal
from collegium_pipeline.template_catalog import Catalog


class TemplateDecisionTests(unittest.TestCase):
    def setUp(self):
        self.f = test_template_catalog.TemplateCatalogTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.inv = test_investigations.InvestigationTests()
        self.inv.setUp()
        self.addCleanup(self.inv.tearDown)
        self.inv.config.update(
            server=DEV_SERVER,
            project_id=self.f.parent["project_id"],
            allowed_paths=["src/", "tests/"],
            validation_commands=self.f.parent["validation_commands"],
        )
        for binding in self.inv.config["workers"].values():
            binding["project_id"] = self.f.parent["project_id"]
            agent = self.inv.http.agents[binding["agent_id"]]
            agent["project_id"] = binding["project_id"]
            binding["approved_agent_digest"] = agent_digest(agent)
        original_payload = self.inv.http.mutate

        def payload(packet, observed):
            observed["session"]["project_id"] = self.f.parent["project_id"]
            original_payload(packet, observed)

        self.inv.http.mutate = payload
        original = self.inv.synthesis

        def proposal():
            value = original()
            value["tickets"][0]["paths"] = ["src/approved.py"]
            return value

        self.inv.synthesis = proposal
        self.inv.intake["task"]["source_id"] += "-template-decision"
        self.inv.root = self.inv.engine.admit(self.inv.intake, self.inv.sources)["run_id"]
        self.inv.until("ready_for_decision")
        self.approver = {
            "automation_id": "aut_" + "9" * 32,
            "run_id": "run_template_approval",
            "attempt_id": "att_template_approval",
        }
        self.rows = {}
        gateway = self.f.f.gateway
        actual = gateway.request

        def request(method, path, payload=None):
            if path in self.rows:
                self.assertEqual(method, "GET")
                return self.rows[path], {}
            return actual(method, path, payload)

        self.gateway_patch = patch.object(gateway, "request", side_effect=request)
        self.gateway_patch.start()
        self.addCleanup(self.gateway_patch.stop)

    def seal(self, target=None):
        target = self.f.catalog.preflight_profile() if target is None else target
        view = preview(self.inv.engine, self.inv.root, target)
        request = {k: view[k] for k in ("subject_digest", "graph_digest")}
        request.update(
            target_config_digest=view["target"]["config_digest"],
            reason="Approve exact scoped graph",
        )
        event = event_for("approve-decision", "investigate", root=self.inv.root, payload=request)
        path = (
            "/api/automations/"
            + self.approver["automation_id"]
            + "/runs/"
            + self.approver["run_id"]
        )
        row = {
            "id": self.approver["run_id"],
            "automation_id": self.approver["automation_id"],
            "status": "running",
            "started_at": 1000,
            "started_by": {"kind": "person", "id": "usr_fixture"},
            "attempts": [{"id": self.approver["attempt_id"], "n": 1, "status": "running"}],
            "item": {"source": "manual", "event": {"type": "lap.automation.manual", "data": event}},
        }
        self.rows[path] = row
        envelope = approve(
            self.inv.engine,
            self.inv.root,
            target,
            request,
            self.f.f.gateway,
            self.approver,
            event,
            self.f.env["PIPELINE_CONTROL_KEY"],
        )
        row["status"] = row["attempts"][0]["status"] = "succeeded"
        return envelope

    def call(self, envelope):
        event = event_for("handoff", "epic", profile="epic-template", payload=envelope)
        self.f.f.gateway.event = event
        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            patch("collegium_pipeline.epic_drive.drive") as drive,
        ):
            code = dispatch(
                event,
                self.f.state,
                self.f.parent,
                self.f.env,
                self.f.f.gateway,
                self.f.hooks,
                profiles=self.f.profiles,
                template_catalog=self.f.catalog,
                decision_owner=self.approver["automation_id"],
            )
        self.assertEqual(code, 0)
        drive.assert_not_called()
        result = next(
            line
            for line in reversed(output.getvalue().splitlines())
            if line.startswith("COLLEGIUM_EPIC_RESULT=")
        )
        return json.loads(result.split("=", 1)[1])

    def test_preview_sealed_approval_import_repeat_and_cold_restore_keep_exact_paused_graph(self):
        envelope = self.seal()
        self.assertEqual(envelope["body"]["target"]["profile"], "epic-template")
        self.assertEqual(envelope["body"]["graph"]["strategy"], "integration_branch")
        first = self.call(envelope)
        again = self.call(envelope)
        self.assertEqual(again["run_id"], first["run_id"])
        self.assertTrue(first["paused"])
        self.assertEqual(first["epic_intake"]["approval_id"], envelope["approval_id"])
        profile = self.f.catalog.read_profile(self.f.state, self.f.profiles, first["run_id"])
        journal = Journal(self.f.state / "journal.sqlite3")
        try:
            self.assertEqual(
                journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0], 2
            )
            document = json.loads(
                journal.connection.execute(
                    "SELECT document FROM epics WHERE run_id=?", (first["run_id"],)
                ).fetchone()[0]
            )
            self.assertEqual(document["graph"], envelope["body"]["graph"])
        finally:
            journal.close()
        checkpoints = Checkpoints(profile, self.f.f.gateway, self.f.env["PIPELINE_CONTROL_KEY"])
        downloaded = checkpoints.get()
        self.f.f.gateway.status = "failed"
        with tempfile.TemporaryDirectory() as folder:
            restored = restore_checkpoint(
                self.f.catalog.recovery_profile(),
                Path(folder),
                checkpoints,
                self.f.f.gateway,
                None,
                checkpoint_data=downloaded,
                profiles=self.f.profiles,
            )
            self.assertEqual(
                self.f.catalog.read_profile(Path(folder), self.f.profiles, first["run_id"]), profile
            )
        self.assertEqual(restored["workers"], [])
        self.assertEqual(self.f.f.posts, [])

    def test_snapshot_cannot_reserve_a_decision_identity_before_approval(self):
        proposal = preview(self.inv.engine, self.inv.root, self.f.catalog.preflight_profile())
        self.f.graph = proposal["graph"]
        # Every ordinary task route shares Journal.admit; neither the epic nor
        # a child identity can be occupied through ticket/legacy prepare first.
        journal = Journal(self.f.state / "journal.sqlite3")
        try:
            for task in [proposal["graph"]["epic"], proposal["graph"]["tickets"][0]["task"]]:
                with self.assertRaisesRegex(PolicyError, "verified approved handoff"):
                    journal.admit(Task(**task), "ordinary-profile")
        finally:
            journal.close()
        with (
            patch("collegium_pipeline.epic_drive.drive") as drive,
            self.assertRaisesRegex(PolicyError, "canonical Jira intake and decision intake"),
        ):
            self.f.call("start")
        drive.assert_not_called()
        result = self.call(self.seal())
        self.assertTrue(result["paused"])
        self.assertEqual(result["epic_intake"]["source"], "decision")

    def test_modified_seal_or_legacy_working_strategy_does_not_admit_template(self):
        legacy = self.seal(self.f.parent)
        self.assertEqual(legacy["body"]["graph"]["strategy"], "direct_to_base")
        with self.assertRaisesRegex(PolicyError, "installed epic template"):
            self.call(legacy)
        # A valid template lookup never substitutes for the shared signature check.
        changed = copy.deepcopy(legacy)
        changed["body"]["target"] = preview(
            self.inv.engine, self.inv.root, self.f.catalog.preflight_profile()
        )["target"]
        with self.assertRaisesRegex(PolicyError, "seal or target"):
            self.call(changed)
        journal = Journal(self.f.state / "journal.sqlite3")
        try:
            self.assertEqual(
                journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0], 0
            )
        finally:
            journal.close()

    def test_sealed_retained_template_is_used_when_current_version_changed_before_import(self):
        envelope = self.seal()
        definition = copy.deepcopy(self.f.definition)
        definition["delivery"]["final_broker"]["approved_digest"] = "e" * 64
        current = {
            **self.f.entry(self.f.parent),
            "definition": definition,
            "digest": Template(self.f.parent, definition).digest,
        }
        self.f.catalog = Catalog(
            {
                **self.f.value,
                "current": current["digest"],
                "templates": [current, self.f.entry(self.f.parent)],
            },
            {"working-artifacts": self.f.parent},
        )
        self.f.profiles = self.f.catalog.registry(self.f.f.f.f.registry)
        result = self.call(envelope)
        actual = self.f.catalog.read_profile(self.f.state, self.f.profiles, result["run_id"])
        self.assertEqual(
            actual["epic_origin"]["template_digest"], envelope["body"]["target"]["template_digest"]
        )
        self.assertNotEqual(actual["epic_origin"]["template_digest"], self.f.catalog.current.digest)


if __name__ == "__main__":
    unittest.main()

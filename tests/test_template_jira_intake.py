"""Canonical Jira graph/source binding through the manual template cloud route."""

import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_jira_epics
import test_template_catalog

from collegium_pipeline.artifacts import Artifacts
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_cloud import dispatch
from collegium_pipeline.epic_templates import Template
from collegium_pipeline.jira_epics import read_graph_binding
from collegium_pipeline.namespace_client import Contexts
from collegium_pipeline.recovery import Checkpoints, WriteAhead, restore_checkpoint
from collegium_pipeline.store import Journal
from collegium_pipeline.template_catalog import Catalog


class TemplateJiraIntakeTests(unittest.TestCase):
    def setUp(self):
        self.f = test_template_catalog.TemplateCatalogTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.jira = test_jira_epics.JiraEpicTests()
        self.jira.setUp()
        self.f.parent["epic"]["jira"] = self.jira.config["epic"]["jira"]
        self.install(self.f.definition)
        self.calls = []
        self.jira.b["fields"]["issuelinks"] = []
        third = self.jira.issue("103", "P-4")
        third["fields"]["issuelinks"] = [
            {"type": {"id": "blocks"}, "inwardIssue": {"key": key}} for key in ("P-2", "P-3")
        ]
        self.issues = [self.jira.a, self.jira.b, third]

        def mcp(name, **args):
            self.calls.append((name, args))
            if name == "getJiraIssue":
                self.assertIn(args["issueIdOrKey"], {"P-1", "100"})
                return copy.deepcopy(self.jira.epic)
            self.assertEqual(name, "searchJiraIssuesUsingJql")
            return {"issues": copy.deepcopy(self.issues), "isLast": True}

        self.jira.connection.call.side_effect = mcp

    def install(self, definition):
        self.f.definition = copy.deepcopy(definition)
        self.f.template = Template(self.f.parent, self.f.definition)
        self.f.value = {
            "schema_version": "epic-template-registry/v1",
            "current": self.f.template.digest,
            "templates": [self.f.entry(self.f.parent)],
        }
        self.f.catalog = Catalog(self.f.value, {"working-artifacts": self.f.parent})
        self.f.profiles = self.f.catalog.registry(self.f.f.f.f.registry)

    def call(self, operation, *, key="P-1", root=None):
        event = {"action": "epic", "operation": operation, "profile": "epic-template"}
        event.update(
            {"key": key} if operation in {"import-jira", "start-jira"} else {"run_id": root}
        )
        self.f.f.gateway.event = event
        with (
            patch(
                "collegium_pipeline.jira_epics.read_graph_binding",
                side_effect=lambda key, cfg: read_graph_binding(key, cfg, self.jira.connection),
            ),
            patch(
                "collegium_pipeline.epic_cloud.read_graph",
                side_effect=lambda key, cfg: read_graph_binding(key, cfg, self.jira.connection)[0],
            ),
            patch(
                "collegium_pipeline.epic_drive.drive",
                side_effect=lambda engine, run, **_: {"run_id": run, **engine.load(run)},
            ) as drive,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            result = dispatch(
                event,
                self.f.state,
                self.f.parent,
                self.f.env,
                self.f.f.gateway,
                self.f.hooks,
                profiles=self.f.profiles,
                template_catalog=self.f.catalog,
            )
        self.assertEqual(result, 0)
        record = next(
            line
            for line in reversed(output.getvalue().splitlines())
            if line.startswith("COLLEGIUM_EPIC_RESULT=")
        )
        return json.loads(record.split("=", 1)[1]), drive.call_count

    def test_jira_key_and_id_share_one_root_and_signed_cold_restore_keeps_intake(self):
        first, drove = self.call("start-jira", key="100")
        self.assertEqual(drove, 1)
        self.assertEqual(first["epic_intake"], {"source": "jira", "key": "P-1", "issue_id": "100"})
        self.assertEqual(first["dependencies"], {"P-2": [], "P-3": [], "P-4": ["P-2", "P-3"]})
        repeated, _ = self.call("start-jira", key="P-1")
        self.assertEqual(repeated["run_id"], first["run_id"])
        profile = self.f.catalog.read_profile(self.f.state, self.f.profiles, first["run_id"])
        journal = Journal(self.f.state / "journal.sqlite3")
        try:
            self.assertEqual(
                journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0], 4
            )
            artifacts = Artifacts(self.f.state / "artifacts")
            journal.before_effect = WriteAhead(
                profile,
                journal,
                artifacts.directory,
                Checkpoints(profile, self.f.f.gateway, self.f.env["PIPELINE_CONTROL_KEY"]),
                self.f.f.gateway.identity,
                profiles=self.f.profiles,
            ).save
            contexts = Contexts(
                profile,
                journal,
                self.f.f.gateway,
                artifacts,
                first["run_id"],
                self.f.env["PIPELINE_CONTROL_KEY"],
                self.f.f.gateway.identity,
            )
            contexts.prepare()
            self.assertEqual(contexts.ref["intake"], first["epic_intake"])
            from collegium_pipeline import epic_namespace as namespace

            value = Checkpoints(
                profile, self.f.f.gateway, self.f.env["PIPELINE_CONTROL_KEY"]
            ).get()[1]
            source_graph = json.loads(
                journal.connection.execute(
                    "SELECT document FROM epics WHERE run_id=?", (first["run_id"],)
                ).fetchone()[0]
            )["graph"]
            snapshot_event = {
                "action": "epic",
                "operation": "start",
                "profile": "epic-template",
                "graph": source_graph,
            }
            with self.assertRaisesRegex(PolicyError, "Snapshot native start"):
                self.f.profiles.validate_checkpoint(journal, value, origin_event=snapshot_event)
            original_event = self.f.f.gateway.event
            self.f.f.gateway.event = snapshot_event
            try:
                with self.assertRaisesRegex(ValueError, "Snapshot native start"):
                    namespace.parent_checked(
                        contexts.reference["observations"]["child"]["body"],
                        namespace.policy_checked(
                            self.f.f.gateway.helpers[profile["native_broker"]["automation_id"]][
                                "policy"
                            ]
                        ),
                        self.f.f.gateway,
                    )
            finally:
                self.f.f.gateway.event = original_event
        finally:
            journal.close()
        checkpoints = Checkpoints(profile, self.f.f.gateway, self.f.env["PIPELINE_CONTROL_KEY"])
        downloaded = checkpoints.get()
        self.f.f.gateway.status = "failed"
        before = list(self.f.f.gateway.effects)
        with tempfile.TemporaryDirectory() as folder:
            restored = restore_checkpoint(
                self.f.catalog.recovery_profile(),
                Path(folder),
                checkpoints,
                self.f.f.gateway,
                Mock(),
                checkpoint_data=downloaded,
                profiles=self.f.profiles,
            )
            actual = self.f.catalog.read_profile(Path(folder), self.f.profiles, first["run_id"])
            self.assertEqual(actual, profile)
        self.assertEqual(restored["workers"], [])
        self.assertEqual(self.f.f.gateway.effects, before)
        self.assertTrue(restored["broker"]["observed"])
        self.assertEqual(self.f.f.posts, [])
        self.assertTrue(all(call[1]["cloudId"] == "site-id" for call in self.calls))

    def test_replay_uses_retained_jira_link_mapping_after_current_template_changes(self):
        first, _ = self.call("start-jira")
        old_parent = copy.deepcopy(self.f.parent)
        old_definition = copy.deepcopy(self.f.definition)
        self.f.parent["epic"]["jira"]["blocks_link_type_id"] = "new-blocks"
        current = self.f.entry(self.f.parent)
        retained = {
            "digest": Template(old_parent, old_definition).digest,
            "parent_profile": "working-artifacts",
            "parent": old_parent,
            "definition": old_definition,
        }
        self.f.catalog = Catalog(
            {
                "schema_version": "epic-template-registry/v1",
                "current": current["digest"],
                "templates": [current, retained],
            },
            {"working-artifacts": self.f.parent},
        )
        self.f.profiles = self.f.catalog.registry(self.f.f.f.f.registry)
        replay, _ = self.call("start-jira", key="100")
        self.assertEqual(replay["run_id"], first["run_id"])
        self.assertEqual(replay["dependencies"]["P-4"], ["P-2", "P-3"])
        actual = self.f.catalog.read_profile(self.f.state, self.f.profiles, first["run_id"])
        self.assertEqual(actual["epic"]["jira"]["blocks_link_type_id"], "blocks")

    def test_canonical_key_cannot_be_reused_for_another_immutable_epic_id(self):
        first, _ = self.call("import-jira")
        self.jira.epic["id"] = "200"
        for index, issue in enumerate(self.issues):
            issue["id"] = str(201 + index)
            issue["fields"]["parent"]["id"] = "200"
        # The same immutable/key binding is checked for either request spelling.
        original_call = self.jira.connection.call.side_effect

        def changed_call(name, **args):
            if name == "getJiraIssue":
                self.assertIn(args["issueIdOrKey"], {"P-1", "200"})
                return copy.deepcopy(self.jira.epic)
            return original_call(name, **args)

        self.jira.connection.call.side_effect = changed_call
        for key in ("P-1", "200"):
            with self.subTest(key=key), self.assertRaisesRegex(PolicyError, "admitted intake"):
                self.call("start-jira", key=key)
        journal = Journal(self.f.state / "journal.sqlite3")
        try:
            self.assertEqual(
                journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0], 4
            )
            stored = json.loads(
                journal.connection.execute(
                    "SELECT document FROM epics WHERE run_id=?", (first["run_id"],)
                ).fetchone()[0]
            )
            self.assertEqual(stored["epic_intake"]["issue_id"], "100")
        finally:
            journal.close()
        self.assertEqual(self.f.f.posts, [])

    def test_changed_jira_graph_is_refused_and_wrong_intake_cannot_replace_existing_binding(self):
        first, _ = self.call("import-jira")
        self.issues[0]["fields"]["description"] = "Changed acceptance"
        with self.assertRaisesRegex(PolicyError, "graph changed"):
            self.call("start-jira")
        journal = Journal(self.f.state / "journal.sqlite3")
        try:
            self.assertEqual(
                journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0], 4
            )
            from collegium_pipeline.epics import Epics

            row = journal.connection.execute(
                "SELECT document FROM epics WHERE run_id=?", (first["run_id"],)
            ).fetchone()
            graph = json.loads(row[0])["graph"]

            def factory(config):
                return Epics(
                    config, journal, lambda _: Mock(), self.f.f.gateway, self.f.state / "artifacts"
                )

            with self.assertRaisesRegex(PolicyError, "intake cannot change"):
                self.f.template.admit(
                    journal,
                    graph,
                    factory,
                    intake={"source": "jira", "key": "P-9", "issue_id": "100"},
                )
        finally:
            journal.close()
        self.assertEqual(first["epic_intake"]["issue_id"], "100")
        self.assertEqual(self.f.f.posts, [])


if __name__ == "__main__":
    unittest.main()

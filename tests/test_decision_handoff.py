import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import test_investigations

from collegium_pipeline.credentials import DEV_SERVER
from collegium_pipeline.decision_handoff import approve, import_graph, preview
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epics import Epics
from collegium_pipeline.operator import event_for
from collegium_pipeline.recovery import intended_execution
from collegium_pipeline.store import Journal


class DecisionHandoffTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_investigations.InvestigationTests()
        self.fixture.setUp()
        self.fixture.config["server"] = DEV_SERVER
        self.fixture.intake["task"]["source_id"] = "reviewed-decision-service"
        self.fixture.root = self.fixture.engine.admit(self.fixture.intake, self.fixture.sources)[
            "run_id"
        ]
        self.fixture.until("ready_for_decision")
        self.engine, self.root = self.fixture.engine, self.fixture.root
        self.target = copy.deepcopy(self.fixture.config)
        self.target.pop("investigation")
        self.target.update(
            execution_enabled=False,
            broker_enabled=False,
            recovery_store={"owner": "aut_delivery"},
            epic={"max_tickets": 16},
            scheduling={"project": 2, "repository": 2, "epic": 2},
        )
        self.folder = tempfile.TemporaryDirectory()
        self.journal = Journal(Path(self.folder.name) / "journal.sqlite3")
        self.delivery = Epics(
            intended_execution(self.target),
            self.journal,
            Mock(),
            Mock(),
            Path(self.folder.name) / "artifacts",
        )
        self.identity = {
            "automation_id": "aut_investigate",
            "run_id": "run_approve",
            "attempt_id": "att_approve",
        }
        self.import_identity = {
            "automation_id": "aut_delivery",
            "run_id": "run_import",
            "attempt_id": "att_import",
        }
        self.rows = {}
        self.http = Mock()
        self.http.request.side_effect = lambda method, path: (self.rows[path], {})

    def tearDown(self):
        self.journal.close()
        self.folder.cleanup()
        self.fixture.tearDown()

    def native(self, identity, event, *, status="running", actor="person"):
        row = {
            "id": identity["run_id"],
            "automation_id": identity["automation_id"],
            "status": status,
            "started_by": {"kind": actor, "id": "usr_operator"},
            "started_at": 1000,
            "item": {"source": "manual", "event": {"type": "lap.automation.manual", "data": event}},
            "attempts": [{"id": identity["attempt_id"], "status": status}],
        }
        self.rows[
            "/api/automations/" + identity["automation_id"] + "/runs/" + identity["run_id"]
        ] = row
        return row

    def approval(self, *, actor="person"):
        view = preview(self.engine, self.root, self.target)
        request = {k: view[k] for k in ["subject_digest", "graph_digest"]}
        request["target_config_digest"] = view["target"]["config_digest"]
        request["reason"] = "Owner authorized the paused service handoff"
        event = event_for("approve-decision", "investigate", root=self.root, payload=request)
        self.native(self.identity, event, actor=actor)
        return approve(
            self.engine,
            self.root,
            self.target,
            request,
            self.http,
            self.identity,
            event,
            "service-key",
        ), event

    def import_decision(self, envelope):
        event = event_for("handoff", "epic", profile="working", payload=envelope)
        self.native(self.import_identity, event)
        return import_graph(
            self.delivery,
            event["decision"],
            self.target,
            self.http,
            self.import_identity,
            event,
            "service-key",
            "aut_investigate",
        )

    def complete_approval_run(self):
        row = self.rows["/api/automations/aut_investigate/runs/run_approve"]
        row["status"] = row["attempts"][0]["status"] = "succeeded"

    def test_reviewed_decision_admits_same_paused_graph_without_new_worker_or_duplicate(self):
        before = self.engine.status(self.root)
        envelope, event = self.approval()
        repeated = approve(
            self.engine,
            self.root,
            self.target,
            event["decision"],
            self.http,
            self.identity,
            event,
            "service-key",
        )
        self.assertEqual(repeated, envelope)
        self.complete_approval_run()
        result = self.import_decision({"status": "succeeded", "result": {"approval": envelope}})
        again = self.import_decision(envelope)
        self.assertEqual(again["run_id"], result["run_id"])
        self.assertEqual(again["nodes"], result["nodes"])
        self.assertTrue(result["paused"])
        self.assertEqual(result["state"], "queued")
        self.assertFalse(result["delivered"])
        self.assertEqual(result["investigation_handoff"]["approval_id"], envelope["approval_id"])
        requirements = json.loads(result["graph"]["tickets"][0]["task"]["requirements"])
        self.assertEqual(requirements["acceptance"], ["Configured tests pass"])
        self.assertEqual(requirements["validation_commands"], self.target["validation_commands"])
        self.assertEqual(
            self.journal.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 2
        )
        self.assertEqual(
            len(
                [
                    e
                    for e in self.journal.events(result["run_id"])
                    if e["kind"] == "approved_graph_imported"
                ]
            ),
            1,
        )
        after = self.engine.status(self.root)
        self.assertTrue(after["decision_approved"])
        self.assertEqual(after["state"], "decision_approved")
        self.assertEqual(before["workers"], after["workers"])
        self.assertEqual(before["tokens"], after["tokens"])
        self.assertEqual(self.engine.step(self.root)["state"], "decision_approved")
        # Reimport cannot change an operator's later pause decision.
        self.delivery.pause(result["run_id"], False)
        self.assertFalse(self.import_decision(envelope)["paused"])

    def test_agent_cannot_approve_using_a_valid_proposal_or_self_declared_flag(self):
        with self.assertRaisesRegex(PolicyError, "person-started"):
            self.approval(actor="session")
        self.assertFalse(self.engine.status(self.root)["decision_approved"])
        self.assertEqual(self.engine.status(self.root)["state"], "ready_for_decision")

    def test_changed_graph_and_wrong_target_are_refused_before_delivery_admission(self):
        envelope, _ = self.approval()
        self.complete_approval_run()
        changed = copy.deepcopy(envelope)
        changed["body"]["graph"]["tickets"][0]["paths"] = ["outside/"]
        with self.assertRaisesRegex(PolicyError, "seal"):
            self.import_decision(changed)
        self.target["base_branch"] = "another-base"
        with self.assertRaisesRegex(PolicyError, "policy"):
            self.import_decision(envelope)
        self.assertEqual(
            self.journal.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0
        )

    def test_approval_needs_the_exact_preview_and_completed_source_run(self):
        envelope, event = self.approval()
        bad = {**event["decision"], "graph_digest": "0" * 64}
        altered = {**event, "decision": bad}
        self.native(self.identity, altered)
        with self.assertRaisesRegex(PolicyError, "changed since"):
            approve(
                self.engine,
                self.root,
                self.target,
                bad,
                self.http,
                self.identity,
                altered,
                "service-key",
            )
        self.native(self.identity, event, status="running")
        with self.assertRaisesRegex(PolicyError, "person-started"):
            self.import_decision(envelope)
        self.assertEqual(
            self.journal.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0
        )

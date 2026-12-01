import contextlib
import copy
import io
import json
import unittest
from dataclasses import asdict
from unittest.mock import Mock, patch

from collegium_pipeline.delivery import Delivery
from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.operator import event_for, main, observe, submit
from collegium_pipeline.ticket_cloud import dispatch


class ManualOperatorTests(unittest.TestCase):
    def setUp(self):
        from test_epic_cloud import EpicCloudTests

        self.fixture = EpicCloudTests()
        self.fixture.setUp()
        self.state, self.config = self.fixture.state, copy.deepcopy(self.fixture.config)
        self.task = asdict(
            Task(
                "text",
                "manual-service",
                self.config["repository"],
                "Queued service",
                "No product work",
            )
        )

    def tearDown(self):
        self.fixture.tearDown()

    def call(self, operation, **args):
        with (
            patch("collegium_pipeline.ticket_cloud.Checkpoints"),
            patch("collegium_pipeline.ticket_cloud.WriteAhead"),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            dispatch(
                {"action": "ticket", "operation": operation, **args},
                self.state,
                self.config,
                self.fixture.environ,
                self.fixture.http,
                self.fixture.hooks,
            )
        return json.loads(out.getvalue().split("COLLEGIUM_TICKET_RESULT=")[1])

    def test_manual_ticket_start_status_pause_resume_reuses_admission_without_dispatch(self):
        first = self.call("prepare", task=self.task)
        root = first["run_id"]
        self.assertEqual(self.call("prepare", task=self.task)["run_id"], root)
        self.assertEqual(self.call("status", run_id=root)["state"], "queued")
        self.assertTrue(self.call("pause", run_id=root)["paused"])
        from collegium_pipeline.recovery import intended_execution
        from collegium_pipeline.store import Journal

        journal = Journal(self.state / "journal.sqlite3")
        try:
            driver = Delivery(
                intended_execution(self.config), journal, Mock(), Mock(), self.state / "artifacts"
            )
            self.assertEqual(driver.step(root)["action"], "paused")
            driver.github.scope.assert_not_called()
            driver.workers.http.request.assert_not_called()
            self.assertEqual(
                journal.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1
            )
        finally:
            journal.close()
        result = self.call("resume", run_id=root)
        self.assertFalse(result["paused"])
        self.assertEqual(result["run_id"], root)
        self.assertFalse(result["agent_started"])
        self.fixture.http.request.assert_not_called()

    def test_remote_client_observes_original_ack_and_never_reposts_existing_receipt(self):
        http = Mock()
        from collegium_pipeline.operator import PROJECT

        http.request.side_effect = [
            ({"status": "paused", "project_id": PROJECT}, None),
            ({"item": {"id": "item_1"}}, None),
            ({"runs": [{"id": "run_1", "item_id": "item_1"}]}, None),
            (
                {"status": "succeeded", "output_tail": 'COLLEGIUM_TICKET_RESULT={"run_id":"root"}'},
                None,
            ),
        ]
        receipt = self.fixture.fixture.fixture.path / "receipt.json"
        event = event_for("start", "ticket", payload=self.task)
        submit(http, receipt, "ticket", event)
        result = observe(http, receipt)
        self.assertEqual(result["result"]["run_id"], "root")
        http.request.side_effect = None
        http.request.return_value = ({"status": "paused", "project_id": PROJECT}, None)
        with self.assertRaises(FileExistsError):
            submit(http, receipt, "ticket", event)
        self.assertEqual(sum(c.args[0] == "POST" for c in http.request.call_args_list), 1)

    def test_explicit_config_targets_pinned_service_controller_and_rejects_drift(self):
        from collegium_pipeline.config import load_config

        config = load_config("config/dev/review-gates-service.json")
        owner = config["recovery_store"]["owner"]
        http = Mock()
        http.request.side_effect = [
            ({"current": {"files": {"controller/settings.json": json.dumps(config)}}}, None),
            ({"status": "paused", "project_id": config["project_id"]}, None),
            ({"run": {"id": "run_service"}, "item": {"id": "item_service"}}, None),
        ]
        receipt = self.fixture.fixture.fixture.path / "service-receipt.json"
        event = event_for(
            "review-findings",
            "ticket",
            root="service-root",
            payload={
                "head": "a" * 40,
                "check": "service-review",
                "report": {},
                "accepted_ids": ["r1"],
            },
        )
        result = submit(http, receipt, "ticket", event, config=config)
        self.assertEqual(result["automation_id"], owner)
        self.assertEqual(http.request.call_args.args[1], "/api/automations/" + owner + "/run")
        drift = {**config, "base_branch": "wrong"}
        http.request.side_effect = None
        http.request.return_value = (
            {"current": {"files": {"controller/settings.json": json.dumps(drift)}}},
            None,
        )
        with self.assertRaises(PolicyError):
            submit(http, receipt.with_name("drift.json"), "ticket", event, config=config)
        self.assertFalse(receipt.with_name("drift.json").exists())

    def test_start_dispatches_remote_loop_and_prepare_stays_admission_only(self):
        from collegium_pipeline.credentials import DEV_SERVER

        self.config["server"] = DEV_SERVER
        self.fixture.http.request.return_value = ({"status": "paused"}, None)
        with (
            patch("collegium_pipeline.decision_handoff.person_run") as person,
            patch("collegium_pipeline.recovery.reconcile_existing"),
            patch("collegium_pipeline.manual_delivery.drive") as drive,
            patch("collegium_pipeline.native_broker.NativeGithubApp"),
        ):
            started = self.call("start", task=self.task)
        person.assert_called_once()
        drive.assert_called_once()
        self.assertEqual(drive.call_args.args[2], started["run_id"])
        self.assertEqual(self.call("prepare", task=self.task)["run_id"], started["run_id"])
        self.assertEqual(event_for("start", "ticket", payload=self.task)["operation"], "start")
        self.assertEqual(event_for("prepare", "ticket", payload=self.task)["operation"], "prepare")
        self.assertEqual(event_for("start", "ticket", jira="PDF-1")["operation"], "start-jira")

    def test_review_findings_operator_dispatches_existing_root_without_new_admission(self):
        from collegium_pipeline.credentials import DEV_SERVER

        self.config["server"] = DEV_SERVER
        root = self.call("prepare", task=self.task)["run_id"]
        payload = {
            "head": "a" * 40,
            "check": "service-review",
            "report": {"findings": []},
            "accepted_ids": ["service-1"],
        }
        event = event_for("review-findings", "ticket", root=root, payload=payload)
        self.assertEqual(
            event, {"action": "ticket", "operation": "review-findings", "run_id": root, **payload}
        )
        for lane in ("epic", "investigate"):
            with self.assertRaises(PolicyError):
                event_for("review-findings", lane, root=root, payload=payload)
        with self.assertRaises(PolicyError):
            event_for(
                "review-findings", "ticket", root=root, payload={**payload, "accepted_ids": []}
            )
        self.fixture.http.request.return_value = ({"status": "paused"}, None)
        with (
            patch("collegium_pipeline.decision_handoff.person_run") as person,
            patch("collegium_pipeline.recovery.reconcile_existing"),
            patch("collegium_pipeline.native_broker.NativeGithubApp"),
            patch("collegium_pipeline.external_review.accept") as accept,
            patch("collegium_pipeline.manual_delivery.drive") as drive,
        ):
            result = self.call("review-findings", run_id=root, **payload)
        person.assert_called_once()
        accept.assert_called_once()
        self.assertEqual(accept.call_args.args[1], root)
        self.assertEqual(accept.call_args.kwargs, payload)
        self.assertEqual(drive.call_args.args[2], root)
        self.assertEqual(result["run_id"], root)
        self.assertEqual(self.call("prepare", task=self.task)["run_id"], root)

    def test_blocked_start_emits_reason_and_fails_native_run(self):
        from collegium_pipeline.credentials import DEV_SERVER

        self.config["server"] = DEV_SERVER
        self.fixture.http.request.return_value = ({"status": "paused"}, None)

        def blocked(driver, journal, root, **kwargs):
            driver._save(
                root,
                {
                    "state": "blocked",
                    "reason": "Service cannot pass CI",
                    "cycle": 0,
                    "head": "b" * 40,
                },
            )

        with (
            patch("collegium_pipeline.ticket_cloud.Checkpoints"),
            patch("collegium_pipeline.ticket_cloud.WriteAhead"),
            patch("collegium_pipeline.decision_handoff.person_run"),
            patch("collegium_pipeline.recovery.reconcile_existing"),
            patch("collegium_pipeline.native_broker.NativeGithubApp"),
            patch("collegium_pipeline.manual_delivery.drive", side_effect=blocked),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            code = dispatch(
                {"action": "ticket", "operation": "start", "task": self.task},
                self.state,
                self.config,
                self.fixture.environ,
                self.fixture.http,
                self.fixture.hooks,
            )
        self.assertEqual(code, 2)
        result = json.loads(out.getvalue().split("COLLEGIUM_TICKET_RESULT=")[1])
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["reason"], "Service cannot pass CI")

    def test_live_status_routes_to_independent_automation_not_busy_start_queue(self):
        from collegium_pipeline.operator import PROJECT

        binding = json.loads(
            (
                __import__("pathlib").Path(__file__).resolve().parents[1]
                / "config/dev/control-planes.json"
            ).read_text()
        )[PROJECT]
        http = Mock()
        http.request.side_effect = [
            ({"status": "paused", "project_id": PROJECT, "running_run_id": "run_busy"}, None),
            ({"status": "paused", "project_id": PROJECT}, None),
            ({"run": {"id": "run_control"}, "item": {"id": "item_control"}}, None),
        ]
        receipt = self.fixture.fixture.fixture.path / "live-status.json"
        result = submit(http, receipt, "ticket", event_for("status", "ticket", root="root"))
        self.assertEqual(result["automation_id"], binding["automation_id"])
        self.assertEqual(result["event"]["action"], "delivery-control")
        self.assertEqual(
            http.request.call_args.args[1], "/api/automations/" + binding["automation_id"] + "/run"
        )
        self.assertEqual(sum(c.args[0] == "POST" for c in http.request.call_args_list), 1)

    def test_all_lanes_use_canonical_events_without_live_or_authority_overrides(self):
        for lane in ("ticket", "epic", "investigate"):
            self.assertEqual(
                event_for("resume", lane, root="root"),
                {"action": lane, "operation": "resume", "run_id": "root"},
            )
            self.assertNotIn("live", event_for("start", lane, payload={}))

    def test_native_preflights_and_evidence_use_read_only_canonical_operations(self):
        self.assertEqual(
            event_for("preflight", "ticket", profile="working"),
            {"action": "working-preflight"},
        )
        self.assertEqual(
            event_for("preflight", "epic", profile="working"),
            {"action": "epic", "operation": "preflight", "profile": "working"},
        )
        for command in ("preflight", "mcp-preflight"):
            self.assertEqual(
                event_for(command, "investigate"),
                {"action": "investigate", "operation": command},
            )
        self.assertEqual(
            event_for("evidence", "investigate", root="root", source_id="source"),
            {
                "action": "investigate",
                "operation": "evidence",
                "run_id": "root",
                "source_id": "source",
            },
        )
        with self.assertRaises(PolicyError):
            event_for("preflight", "ticket", profile="working", payload=self.task)

    def test_operator_returns_structured_preflight_and_rejects_missing_results(self):
        receipt = self.fixture.fixture.fixture.path / "preflight.json"
        receipt.write_text(json.dumps({"automation_id": "aut_test", "remote_run": "run_test"}))
        http = Mock()
        for marker in ("WORKING", "EPIC", "INVESTIGATION"):
            http.request.return_value = (
                {
                    "status": "succeeded",
                    "output_tail": "COLLEGIUM_" + marker + '_PREFLIGHT={"agent_started":false}',
                },
                None,
            )
            with (
                patch("collegium_pipeline.operator.local_platform", return_value=http),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                self.assertEqual(main(["observe", "--receipt", str(receipt)]), 0)
            self.assertFalse(json.loads(out.getvalue())["result"]["agent_started"])
        receipt.write_text(json.dumps({"automation_id": "aut_test", "remote_run": "run_test"}))
        http.request.return_value = ({"status": "succeeded", "output_tail": "No result"}, None)
        with (
            patch("collegium_pipeline.operator.local_platform", return_value=http),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(["observe", "--receipt", str(receipt)]), 1)
        self.assertTrue(all(call.args[0] == "GET" for call in http.request.call_args_list))

    def test_ticket_status_exposes_current_pr_quality_and_ci_without_raw_worker_payload(self):
        root = self.call("prepare", task=self.task)["run_id"]
        from collegium_pipeline.recovery import intended_execution
        from collegium_pipeline.store import Journal

        journal = Journal(self.state / "journal.sqlite3")
        try:
            driver = Delivery(
                intended_execution(self.config), journal, Mock(), Mock(), self.state / "artifacts"
            )
            result = {
                "verdict": "pass",
                "revision": {"head": "b" * 40},
                "session_id": "ses_validation",
                "payload": {"raw": "private-log"},
            }
            driver._save(
                root,
                {
                    "state": "waiting_ci",
                    "head": "b" * 40,
                    "base": "a" * 40,
                    "cycle": 1,
                    "branch": "collegium/" + root,
                    "pr": {"number": 42, "url": "https://pr"},
                    "validation": result,
                    "review": {**result, "session_id": "ses_review"},
                    "tokens": 100,
                    "delivered": False,
                },
            )
            journal.record(root, "ci_observed", {"head": "a" * 40, "state": "green"})
            journal.record(root, "ci_observed", {"head": "b" * 40, "state": "red"})
        finally:
            journal.close()
        status = self.call("status", run_id=root)
        self.assertEqual(status["pr"]["number"], 42)
        self.assertEqual(status["ci"], {"head": status["head"], "state": "red"})
        self.assertEqual(status["quality"]["review"]["session_id"], "ses_review")
        self.assertTrue(status["evidence_is_snapshot"])
        self.assertFalse(status["delivered"])
        self.assertNotIn("private-log", json.dumps(status))
        self.fixture.http.request.assert_not_called()

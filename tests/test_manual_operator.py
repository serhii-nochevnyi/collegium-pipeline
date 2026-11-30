import contextlib
import copy
import io
import json
import unittest
from dataclasses import asdict
from unittest.mock import Mock, patch

from collegium_pipeline.delivery import Delivery
from collegium_pipeline.domain import Task
from collegium_pipeline.operator import event_for, observe, submit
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

    def test_all_lanes_use_canonical_events_without_live_or_authority_overrides(self):
        for lane in ("ticket", "epic", "investigate"):
            self.assertEqual(
                event_for("resume", lane, root="root"),
                {"action": lane, "operation": "resume", "run_id": "root"},
            )
            self.assertNotIn("live", event_for("start", lane, payload={}))

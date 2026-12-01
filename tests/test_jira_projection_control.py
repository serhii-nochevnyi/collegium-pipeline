import contextlib
import copy
import io
import json
import sys
import types
import unittest
from dataclasses import asdict
from unittest.mock import Mock, patch

from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.operator import event_for
from collegium_pipeline.store import Journal
from collegium_pipeline.ticket_cloud import dispatch


class ProjectionControlTests(unittest.TestCase):
    def setUp(self):
        from test_epic_cloud import EpicCloudTests
        from test_jira_projection import JiraProjectionTests

        self.fixture = EpicCloudTests()
        self.fixture.setUp()
        projection = JiraProjectionTests()
        projection.setUp()
        self.policy = copy.deepcopy(projection.policy)
        self.policy["projects"]["1"]["queued"] = self.policy["projects"]["1"].pop(
            "ready_for_acceptance"
        )
        self.issue = projection.issue
        self.task = asdict(projection.task)

    def tearDown(self):
        self.fixture.tearDown()

    def call(self, operation, *, policy=None, **args):
        f = self.fixture
        with (
            patch("collegium_pipeline.ticket_cloud.Checkpoints"),
            patch("collegium_pipeline.ticket_cloud.WriteAhead"),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            result = dispatch(
                {"action": "ticket", "operation": operation, **args},
                f.state,
                f.config,
                f.environ,
                f.http,
                f.hooks,
                projection_policy=policy,
                jira_config={"epic": {"jira": {"cloud_id": self.policy["cloud_id"]}}},
            )
        self.assertEqual(result, 0)
        return json.loads(out.getvalue().split("COLLEGIUM_TICKET_RESULT=")[1])

    def test_jira_preview_reads_once_without_dispatch_or_changing_the_ticket(self):
        root = self.call("prepare", task=self.task)["run_id"]
        journal = Journal(self.fixture.state / "journal.sqlite3")
        before = journal.get(root)
        connection = Mock()
        connection.call.return_value = self.issue
        factory = Mock(return_value=connection)
        with patch.dict(sys.modules, {"lap_mcp": types.SimpleNamespace(connection=factory)}):
            result = self.call("projection-preview", run_id=root, policy=self.policy)
        self.assertEqual(result["state"], "queued")
        self.assertEqual(result["jira_projection"]["status"], "ready")
        self.assertFalse(result["jira_projection"]["writes"])
        self.assertFalse(result["agent_started"])
        self.assertEqual(journal.get(root), before)
        journal.close()
        factory.assert_called_once_with("atlassian-rovo")
        self.assertEqual(connection.call.call_args.args[0], "getJiraIssue")
        connection.call.assert_called_once()
        self.fixture.http.request.assert_not_called()

    def test_missing_policy_and_text_task_need_no_connector_or_worker(self):
        root = self.call("prepare", task=self.task)["run_id"]
        result = self.call("projection-preview", run_id=root)
        self.assertEqual(
            result["jira_projection"], {"status": "needs_configuration", "writes": False}
        )
        text = asdict(Task("text", "fixture", self.task["repository"], "Text task", "Requirements"))
        root = self.call("prepare", task=text)["run_id"]
        result = self.call("projection-preview", run_id=root, policy=self.policy)
        self.assertEqual(result["jira_projection"], {"status": "not_applicable", "writes": False})
        self.fixture.http.request.assert_not_called()

    def test_operator_maps_preview_to_existing_root_only(self):
        self.assertEqual(
            event_for("projection-preview", "ticket", root="root", profile="working"),
            {
                "action": "ticket",
                "operation": "projection-preview",
                "run_id": "root",
                "profile": "working",
            },
        )

    def test_projection_cannot_switch_cloud_behind_an_existing_issue_id(self):
        root = self.call("prepare", task=self.task)["run_id"]
        policy = {**self.policy, "cloud_id": "22222222-2222-2222-2222-222222222222"}
        factory = Mock()
        with patch.dict(sys.modules, {"lap_mcp": types.SimpleNamespace(connection=factory)}):
            with self.assertRaisesRegex(PolicyError, "cloud differs"):
                self.call("projection-preview", run_id=root, policy=policy)
        factory.assert_not_called()

    def test_interrupted_preview_does_not_poison_later_delivery_fence(self):
        from test_bundle import FENCE, BundleTests

        fixture = BundleTests()
        fixture.setUp()
        try:
            prior = fixture.previous(status="failed")
            prior["item"]["event"]["data"] = {
                "action": "ticket",
                "operation": "projection-preview",
                "run_id": "root",
            }
            event, env, http = fixture.fence_fixture([prior])
            FENCE(event, fixture.path, env, http)
            prior["item"]["event"]["data"]["operation"] = "start"
            event, env, http = fixture.fence_fixture([prior])
            with self.assertRaisesRegex(PolicyError, "Uncheckpointed"):
                FENCE(event, fixture.path, env, http)
        finally:
            fixture.tearDown()

import contextlib
import copy
import io
import json
import sys
import types
import unittest
from dataclasses import asdict
from unittest.mock import patch

from collegium_pipeline.credentials import DEV_SERVER
from collegium_pipeline.domain import PolicyError, Task, digest
from collegium_pipeline.jira_projection import preview
from collegium_pipeline.operator import event_for
from collegium_pipeline.ticket_cloud import dispatch


class ProjectionApplyControlTests(unittest.TestCase):
    def setUp(self):
        from test_jira_projection_apply import Jira
        from test_jira_projection_control import ProjectionControlTests

        self.control = ProjectionControlTests()
        self.control.setUp()
        self.fixture = self.control.fixture
        self.fixture.config["server"] = DEV_SERVER
        self.jira = Jira()
        self.task = Task(
            "jira", "123", self.fixture.config["repository"], "Example", "<p>Requirement</p>"
        )
        self.root = self.control.call("prepare", task=asdict(self.task))["run_id"]
        self.policy = self.control.policy
        self.permission = {
            "schema_version": "jira-projection-write/v1",
            "enabled": True,
            "issue_ids": ["123"],
        }
        self.plan = preview(
            self.task,
            {"run_id": self.root, "state": "queued", "head": None},
            self.policy,
            self.jira.issue,
        )
        self.key = digest(self.plan)
        self.actor = "person"

    def tearDown(self):
        self.control.tearDown()

    def call(self, operation="projection-apply"):
        f = self.fixture
        event = {
            "action": "ticket",
            "operation": operation,
            "run_id": self.root,
            "plan_digest": self.key,
        }
        native = {
            "id": "run_test",
            "automation_id": "aut_test",
            "status": "running",
            "started_by": {"kind": self.actor, "id": "usr_owner"},
            "item": {"source": "manual", "event": {"type": "lap.automation.manual", "data": event}},
            "attempts": [{"id": "att_test", "n": 1, "status": "running"}],
        }

        def request(method, path, *args, **kwargs):
            if method != "GET":
                raise AssertionError("No worker may be launched by projection")
            return (
                copy.deepcopy(native)
                if "/runs/" in path
                else {"status": "paused", "project_id": f.config["project_id"]}
            ), {}

        f.http.request.side_effect = request
        with (
            patch("collegium_pipeline.ticket_cloud.Checkpoints"),
            patch("collegium_pipeline.ticket_cloud.WriteAhead"),
            patch.dict(
                sys.modules, {"lap_mcp": types.SimpleNamespace(connection=lambda _: self.jira)}
            ),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            code = dispatch(
                event,
                f.state,
                f.config,
                f.environ,
                f.http,
                f.hooks,
                jira_config={"epic": {"jira": {"cloud_id": self.policy["cloud_id"]}}},
                projection_policy=self.policy,
                projection_write_policy=self.permission,
            )
        self.assertEqual(code, 0)
        return json.loads(out.getvalue().split("COLLEGIUM_TICKET_RESULT=")[1])

    def test_native_apply_and_repeat_preserve_queued_delivery_without_workers(self):
        first = self.call()
        self.assertEqual(first["jira_projection"]["status"], "projected")
        second = self.call()
        self.assertEqual(second["jira_projection"]["status"], "already_projected")
        self.assertEqual(first["state"], "queued")
        self.assertEqual(first["tokens"], 0)
        self.assertFalse(first["agent_started"])
        self.assertEqual(len(self.jira.posts), 1)

    def test_service_actor_cannot_authorize_a_transition(self):
        self.actor = "automation"
        with self.assertRaisesRegex(PolicyError, "person-started"):
            self.call()
        self.assertEqual(self.jira.posts, [])

    def test_native_terminal_mapping_requires_an_actual_delivery_target(self):
        self.jira.issue["transitions"][0]["to"]["statusCategory"]["key"] = "done"
        self.key = digest(
            preview(
                self.task,
                {"run_id": self.root, "state": "queued", "head": None},
                self.policy,
                self.jira.issue,
            )
        )
        with self.assertRaisesRegex(PolicyError, "accepted configured delivery target"):
            self.call()
        self.assertEqual(self.jira.posts, [])

    def test_operator_needs_exact_plan_input_and_exposes_reconcile_without_apply(self):
        self.assertEqual(
            event_for(
                "projection-reconcile", "ticket", root=self.root, payload={"plan_digest": self.key}
            ),
            {
                "action": "ticket",
                "operation": "projection-reconcile",
                "run_id": self.root,
                "plan_digest": self.key,
            },
        )
        with self.assertRaises(PolicyError):
            event_for("projection-apply", "ticket", root=self.root, payload={"force": True})

    def test_public_reconcile_forwards_the_explicit_platform_http(self):
        self.call()
        with patch(
            "collegium_pipeline.jira_projection_apply.reconcile",
            return_value={"kind": "jira_projection", "not_started": True},
        ) as reconciled:
            result = self.call("projection-reconcile")
        self.assertIs(reconciled.call_args.kwargs["http"], self.fixture.http)
        self.assertTrue(result["jira_projection"]["not_started"])
        self.assertFalse(result["agent_started"])

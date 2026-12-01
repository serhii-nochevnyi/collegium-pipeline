import copy
import unittest
from unittest.mock import Mock

from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.jira_projection import preview, read_preview


class JiraProjectionTests(unittest.TestCase):
    def setUp(self):
        self.task = Task("jira", "123", "owner/repo", "Example task", "private requirements")
        self.run = {"run_id": "root", "state": "ready_for_acceptance", "head": "a" * 40}
        self.policy = {
            "schema_version": "jira-projection/v1",
            "cloud_id": "11111111-1111-1111-1111-111111111111",
            "repository": "owner/repo",
            "projects": {
                "1": {
                    "ready_for_acceptance": {
                        "from_status_ids": ["10"],
                        "status_id": "20",
                        "transition_id": "31",
                    }
                }
            },
        }
        self.issue = {
            "id": "123",
            "key": "EX-1",
            "fields": {
                "project": {"id": "1"},
                "status": {"id": "10", "statusCategory": {"key": "indeterminate"}},
                "updated": "2026-12-01T10:00:00.000+0000",
                "description": "private issue text",
            },
            "transitions": [
                {
                    "id": "31",
                    "to": {"id": "20", "statusCategory": {"key": "new"}},
                    "hasScreen": False,
                }
            ],
        }

    def test_preview_selects_transition_id_without_authorizing_write_or_copying_requirements(self):
        before = copy.deepcopy(self.issue)
        plan = preview(self.task, self.run, self.policy, self.issue)
        self.assertEqual((plan["status"], plan["transition"]), ("ready", {"id": "31"}))
        self.assertEqual(plan["target_status_id"], "20")
        self.assertFalse(plan["writes"])
        self.assertEqual(plan["expected"]["updated"], self.issue["fields"]["updated"])
        self.assertEqual(self.issue, before)
        self.assertNotIn("private", str(plan))

    def test_already_target_is_noop_and_human_completion_is_not_reopened(self):
        self.issue["fields"]["status"] = {"id": "20", "statusCategory": {"key": "done"}}
        self.assertEqual(
            preview(self.task, self.run, self.policy, self.issue)["status"], "already_at_target"
        )
        self.issue["fields"]["status"]["id"] = "99"
        self.assertEqual(
            preview(self.task, self.run, self.policy, self.issue)["reason"],
            "human_completion_conflict",
        )

    def test_missing_mapping_or_transition_metadata_remains_non_executable(self):
        self.policy["projects"] = {}
        self.assertEqual(
            preview(self.task, self.run, self.policy, self.issue)["status"], "needs_mapping"
        )
        self.setUp()
        self.issue.pop("transitions")
        self.assertEqual(
            preview(self.task, self.run, self.policy, self.issue)["status"],
            "needs_transition_discovery",
        )

    def test_required_screen_fields_and_unavailable_transition_need_operator_policy(self):
        transition = self.issue["transitions"][0]
        transition.pop("hasScreen")
        self.assertEqual(
            preview(self.task, self.run, self.policy, self.issue)["status"],
            "needs_transition_fields",
        )
        transition.update(hasScreen=True, fields={"resolution": {"required": True}})
        self.assertEqual(
            preview(self.task, self.run, self.policy, self.issue)["status"],
            "needs_transition_fields",
        )
        transition["isAvailable"] = False
        self.assertEqual(
            preview(self.task, self.run, self.policy, self.issue)["reason"],
            "transition_not_available",
        )

    def test_read_adapter_uses_explicit_cloud_issue_and_metadata_only(self):
        connection = Mock()
        connection.call.return_value = {"issues": {"nodes": [self.issue]}}
        self.assertEqual(
            read_preview(self.task, self.run, self.policy, connection)["status"], "ready"
        )
        connection.call.assert_called_once_with(
            "getJiraIssue",
            cloudId=self.policy["cloud_id"],
            issueIdOrKey="123",
            fields=["project", "status", "updated"],
            expand="transitions.fields",
            view="full",
            responseContentFormat="html",
        )
        connection.reset_mock()
        policy = {**self.policy, "repository": "other/repo"}
        with self.assertRaises(PolicyError):
            read_preview(self.task, self.run, policy, connection)
        connection.call.assert_not_called()


if __name__ == "__main__":
    unittest.main()

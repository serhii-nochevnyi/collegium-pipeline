import copy
import json
import unittest
from pathlib import Path
from unittest.mock import Mock

from collegium_pipeline.domain import PolicyError, digest
from collegium_pipeline.jira_export import Export, preview
from collegium_pipeline.store import Journal


class JiraExportTests(unittest.TestCase):
    def setUp(self):
        self.policy = json.loads(Path("config/dev/jira-export.json").read_text())
        task = {"title": "service", "requirements": "Verify service graph"}
        graph = {
            "epic": task,
            "tickets": [
                {"key": "A", "task": task, "depends_on": []},
                {"key": "B", "task": task, "depends_on": ["A"]},
            ],
        }
        self.doc = {
            "paused": True,
            "graph": graph,
            "investigation_handoff": {
                "approval_id": self.policy["approval_ids"][0],
                "graph_digest": digest(graph),
            },
        }
        self.engine = Mock()
        self.engine.journal.events.return_value = []
        metadata = Journal(":memory:")
        self.addCleanup(metadata.close)
        self.engine.journal.connection = metadata.connection
        self.engine.load.side_effect = lambda _: copy.deepcopy(self.doc)
        self.engine.save.side_effect = self.save
        self.engine.journal.checkpoint.side_effect = lambda _: self.timeline.append("checkpoint")
        self.timeline, self.issues, self.links = [], {}, []
        self.writes = 0
        self.lost = False
        self.hidden = False
        self.connection = Mock()
        self.connection.call.side_effect = self.call

    def save(self, _, doc):
        self.doc = copy.deepcopy(doc)

    def call(self, tool, **args):
        if tool == "getJiraIssue":
            issue = copy.deepcopy(self.issues[args["issueIdOrKey"]])
            issue["fields"]["issuelinks"] = [
                {"type": {"id": "10000"}, "outwardIssue": {"key": b}}
                for a, b in self.links
                if a == issue["key"]
            ]
            return issue
        if tool == "searchJiraIssuesUsingJql":
            marker = args["jql"].split('labels = "')[1][:-1]
            return {
                "issues": []
                if self.hidden
                else [i for i in self.issues.values() if marker in i["fields"]["labels"]],
                "isLast": True,
            }
        assert tool == "executeWrite"
        assert self.timeline[-1] == "checkpoint"
        self.writes += 1
        self.timeline.append("write")
        data = args["inputs"]
        if args["name"] == "createJiraIssueLink":
            self.links.append((data["inwardIssue"], data["outwardIssue"]))
            return {}
        key = "SNTEST1-" + str(len(self.issues) + 1)
        self.issues[key] = {
            "id": str(len(self.issues) + 1),
            "key": key,
            "fields": {
                "project": {"id": "16981"},
                "issuetype": {"id": "10000" if data["issueType"] == "Epic" else "10002"},
                "labels": data["labels"],
                "parent": {"key": data.get("parent")},
            },
        }
        if self.lost:
            self.lost = False
            raise TimeoutError("lost reply after create")
        return {"id": self.issues[key]["id"], "key": key}

    def run_export(self):
        return Export(self.engine, "root", self.policy, self.connection).run()

    def test_normal_export_and_repeat_have_same_ids_and_single_link(self):
        first = copy.deepcopy(self.run_export())
        self.assertEqual(first["state"], "verified")
        self.assertEqual(self.writes, 4)
        self.assertEqual(self.run_export(), first)
        self.assertEqual(self.writes, 4)
        self.assertEqual(self.links, [("SNTEST1-2", "SNTEST1-3")])
        self.assertTrue(self.doc["paused"])

    def test_rest_projection_omits_empty_links_but_retains_created_link(self):
        def projected(tool, **args):
            value = self.call(tool, **args)
            if tool == "getJiraIssue" and not value["fields"]["issuelinks"]:
                del value["fields"]["issuelinks"]
            return value

        self.connection.call.side_effect = projected
        first = copy.deepcopy(self.run_export())
        self.assertEqual(first["state"], "verified")
        self.assertEqual(self.run_export(), first)
        self.assertEqual(self.writes, 4)

    def test_native_atlassian_structured_entities_and_pagination(self):
        def native(tool, **args):
            value = self.call(tool, **args)
            if tool == "searchJiraIssuesUsingJql":
                return {
                    "issues": {
                        "nodes": value["issues"],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            if tool == "getJiraIssue" or args.get("name") == "createJiraIssue":
                return {"issues": {"nodes": [value]}}
            return value

        self.connection.call.side_effect = native
        first = copy.deepcopy(self.run_export())
        self.assertEqual(first["state"], "verified")
        self.assertEqual(self.run_export(), first)
        self.assertEqual(self.writes, 4)

    def test_lost_reply_reconciles_without_blind_create_on_index_lag(self):
        self.lost = True
        with self.assertRaises(TimeoutError):
            self.run_export()
        self.hidden = True
        self.assertEqual(self.run_export()["state"], "reconciling")
        self.assertEqual(self.writes, 1)
        self.hidden = False
        self.assertEqual(self.run_export()["state"], "verified")
        self.assertEqual(self.writes, 4)
        self.assertEqual(len(self.issues), 3)

    def test_unapproved_changed_or_running_graph_refused(self):
        for field, value in [("paused", False), ("investigation_handoff", {})]:
            old = self.doc[field]
            self.doc[field] = value
            with self.assertRaises(PolicyError):
                preview(self.engine, "root", self.policy)
            self.doc[field] = old
        self.run_export()
        altered = copy.deepcopy(self.policy)
        altered["link_type"] = "Other"
        with self.assertRaises(PolicyError):
            Export(self.engine, "root", altered, self.connection)
        self.assertEqual(self.writes, 4)

    def test_native_scope_denial_reconciles_only_its_checkpoint_and_reuses_plan(self):
        from unittest.mock import patch

        from collegium_pipeline.jira_export import reconcile_denial

        self.lost = True
        with self.assertRaises(TimeoutError):
            self.run_export()
        # Model a definitive native refusal, rather than an uncertain accepted create.
        self.issues.clear()
        origin = {
            "automation_id": "aut_delivery",
            "run_id": "run_denied",
            "attempt_id": "att_denied",
        }
        checkpoint = {"identity": origin, "operation": {"kind": "tick", "run_id": "root"}}
        plan = preview(self.engine, "root", self.policy)
        event = {
            "action": "epic",
            "operation": "reconcile-jira",
            "profile": "working",
            "run_id": "root",
            "plan_digest": digest(plan),
            "denied_run": "run_denied",
        }
        prefix = "lap_mcp.HttpError: HTTP 403: "
        error = {
            "error": {
                "code": -32000,
                "message": (
                    'Insufficient scope for "createJiraIssue". '
                    "Re-authorize the Atlassian MCP server to grant: write:jira:agent-interface."
                ),
            }
        }
        with patch("collegium_pipeline.decision_handoff.person_run") as person:
            person.return_value = {"output_tail": "TimeoutError: lost reply"}
            with self.assertRaises(PolicyError):
                reconcile_denial(self.engine, event, self.policy, checkpoint, Mock(), origin)
            self.assertEqual(self.doc["jira_export"]["issues"]["epic"]["state"], "creating")
            person.return_value = {"output_tail": prefix + json.dumps(error)}
            proof = reconcile_denial(self.engine, event, self.policy, checkpoint, Mock(), origin)
            self.assertEqual(proof["node"], "epic")
            self.assertEqual(self.doc["jira_export"]["issues"]["epic"]["state"], "not_started")
        self.writes = 0
        result = self.run_export()
        self.assertEqual(result["state"], "verified")
        self.assertEqual(self.writes, 4)
        self.assertEqual(result["refused_creates"]["run_denied"], proof)

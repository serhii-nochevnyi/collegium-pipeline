import copy
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import PolicyError, Task, digest
from collegium_pipeline.jira_projection import preview
from collegium_pipeline.jira_projection_apply import apply, pending, reconcile
from collegium_pipeline.recovery import _reconcile_effects
from collegium_pipeline.store import CheckpointError, Journal


class Jira:
    def __init__(self):
        self.issue = {
            "id": "123",
            "key": "EX-1",
            "fields": {
                "summary": "Example",
                "description": "<p>Requirement</p>",
                "issuetype": {"id": "2"},
                "project": {"id": "1"},
                "status": {"id": "10", "statusCategory": {"key": "new"}},
                "updated": "2026-12-01T10:00:00Z",
            },
            "transitions": [
                {
                    "id": "31",
                    "to": {"id": "20", "statusCategory": {"key": "new"}},
                    "hasScreen": False,
                }
            ],
        }
        self.posts = []
        self.lose = False

    def call(self, tool, **args):
        if tool == "getJiraIssue":
            return copy.deepcopy(self.issue)
        if tool != "executeWrite" or args["name"] != "transitionJiraIssue":
            raise AssertionError(tool)
        self.posts.append(copy.deepcopy(args))
        self.issue["fields"]["status"]["id"] = "20"
        self.issue["fields"]["updated"] = "2026-12-01T10:01:00Z"
        if self.lose:
            raise RuntimeError("Reply lost")
        return {"success": True}


class JiraProjectionApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.journal = Journal(self.path / "journal.sqlite3")
        self.config = {
            "repository": "owner/repo",
            "execution_enabled": True,
            "broker_enabled": True,
            "repository_id": 123,
            "base_branch": "main",
            "required_checks": ["quality"],
            "recovery_store": {"owner": "aut_owner"},
        }
        self.task = Task("jira", "123", "owner/repo", "Example", "<p>Requirement</p>")
        self.root = self.journal.admit(self.task, config_digest(self.config))
        self.run = {"run_id": self.root, "state": "queued", "head": None}
        self.policy = {
            "schema_version": "jira-projection/v1",
            "cloud_id": "11111111-1111-1111-1111-111111111111",
            "repository": "owner/repo",
            "projects": {
                "1": {
                    "queued": {
                        "from_status_ids": ["10"],
                        "status_id": "20",
                        "transition_id": "31",
                    }
                }
            },
        }
        self.permission = {
            "schema_version": "jira-projection-write/v1",
            "enabled": True,
            "issue_ids": ["123"],
        }
        self.jira = Jira()
        self.plan = preview(self.task, self.run, self.policy, self.jira.issue)
        self.key = digest(self.plan)
        self.saved = []
        self.journal.before_effect = lambda op: self.saved.append(copy.deepcopy(op))

    def tearDown(self):
        self.journal.close()
        self.tmp.cleanup()

    def apply(self, permission=None):
        return apply(
            self.journal, self.run, self.policy, permission or self.permission, self.key, self.jira
        )

    def test_checkpoint_precedes_one_post_and_repeat_only_observes(self):
        before = self.journal.get(self.root)
        result = self.apply()
        self.assertEqual(result["status"], "projected")
        self.assertEqual(len(self.saved), 1)
        self.assertEqual(self.saved[0]["kind"], "jira_projection")
        self.assertEqual(
            self.jira.posts[0]["inputs"]["historyMetadata"]["extraData"]["collegium_action"],
            result["action_id"],
        )
        self.assertEqual(self.apply()["status"], "already_projected")
        self.assertEqual(len(self.jira.posts), 1)
        self.assertEqual(self.journal.get(self.root), before)
        self.assertEqual(pending(self.journal), [])

    def test_intent_without_attempt_resumes_once(self):
        operation = {
            "kind": "jira_projection",
            "run_id": self.root,
            "key": digest({"root": self.root, "plan_digest": self.key}),
            "plan": self.plan,
        }
        self.journal.record(self.root, "jira_projection_intent", {"operation": operation})
        self.assertEqual(self.apply()["status"], "projected")
        self.assertEqual(self.apply()["status"], "already_projected")
        self.assertEqual(len(self.jira.posts), 1)

    def test_changed_acceptance_and_disabled_policy_cannot_post(self):
        self.jira.issue["fields"]["description"] = "Human changed acceptance"
        with self.assertRaisesRegex(PolicyError, "acceptance changed"):
            self.apply()
        with self.assertRaisesRegex(PolicyError, "disabled"):
            self.apply({**self.permission, "enabled": False})
        self.assertEqual(self.jira.posts, [])
        self.assertEqual(self.saved, [])

    def test_changed_update_requires_a_new_exact_preview(self):
        self.jira.issue["fields"]["updated"] = "2026-12-01T10:02:00Z"
        with self.assertRaisesRegex(PolicyError, "plan changed"):
            self.apply()
        self.assertEqual(self.jira.posts, [])

    def test_already_target_is_a_noop_without_an_intent(self):
        self.jira.issue["fields"]["status"]["id"] = "20"
        self.key = digest(preview(self.task, self.run, self.policy, self.jira.issue))
        self.assertEqual(self.apply()["status"], "already_at_target")
        self.assertEqual(self.jira.posts, [])
        self.assertEqual(self.saved, [])

    def test_terminal_target_cannot_be_inferred_from_a_status_mapping(self):
        self.jira.issue["transitions"][0]["to"]["statusCategory"]["key"] = "done"
        self.key = digest(preview(self.task, self.run, self.policy, self.jira.issue))
        with self.assertRaisesRegex(PolicyError, "fresh configured-target"):
            self.apply()
        self.assertEqual(self.jira.posts, [])

    def test_terminal_target_requires_fresh_green_owned_pr_and_independent_evidence(self):
        from unittest.mock import Mock

        from collegium_pipeline.jira_projection_apply import terminal_target

        head, base = "a" * 40, "b" * 40
        self.run.update(
            state="ready_for_acceptance",
            head=head,
            base=base,
            branch="collegium/" + self.root,
            pr={"number": 1},
            delivery_target="reviewed_pr",
        )
        revision = {
            "repository_id": 123,
            "head": head,
            "base": base,
            "acceptance_digest": self.task.acceptance_digest,
            "config_digest": config_digest(self.config),
        }
        self.run["quality"] = {
            stage: {"verdict": "pass", "revision": revision, "session_id": stage}
            for stage in ["validation", "review"]
        }
        self.journal.connection.execute(
            "CREATE TABLE deliveries(run_id TEXT PRIMARY KEY,document TEXT)"
        )
        self.journal.connection.execute(
            "INSERT INTO deliveries VALUES(?,?)",
            (self.root, json.dumps({"candidate": {"session_id": "executor"}})),
        )
        self.policy["projects"]["1"]["ready_for_acceptance"] = self.policy["projects"]["1"].pop(
            "queued"
        )
        self.jira.issue["transitions"][0]["to"]["statusCategory"]["key"] = "done"
        self.key = digest(preview(self.task, self.run, self.policy, self.jira.issue))
        github = Mock()
        github.ref.return_value = base
        pr = {
            "state": "open",
            "draft": False,
            "mergeable": True,
            "head": {"sha": head, "repo": {"id": 123}, "ref": self.run["branch"]},
            "base": {"sha": base, "ref": "main", "repo": {"id": 123}},
            "body": "<!-- collegium-run:" + self.root + " -->",
        }
        checks = [
            {
                "id": 1,
                "name": "quality",
                "head_sha": head,
                "status": "completed",
                "conclusion": "failure",
            }
        ]
        github.pr_evidence.return_value = (pr, checks, [])

        def verify():
            return terminal_target(self.journal, self.run, self.config, github=github)

        with self.assertRaises(PolicyError):
            apply(
                self.journal,
                self.run,
                self.policy,
                self.permission,
                self.key,
                self.jira,
                verify_target=verify,
            )
        self.assertEqual(self.jira.posts, [])
        checks[0]["conclusion"] = "success"
        pr["base"]["ref"] = "wrong-target"
        with self.assertRaisesRegex(PolicyError, "ownership/base changed"):
            verify()
        pr["base"]["ref"] = "main"
        result = apply(
            self.journal,
            self.run,
            self.policy,
            self.permission,
            self.key,
            self.jira,
            verify_target=verify,
        )
        self.assertEqual(result["status"], "projected")
        self.assertEqual(len(self.jira.posts), 1)

    def test_lost_reply_and_cold_restore_reconcile_without_second_post(self):
        snapshot = self.path / "snapshot.sqlite3"

        def capture(operation):
            import sqlite3

            target = sqlite3.connect(snapshot)
            self.journal.connection.backup(target)
            target.close()

        self.journal.before_effect = capture
        self.jira.lose = True
        with self.assertRaises(RuntimeError):
            self.apply()
        self.journal.close()
        self.journal = Journal(snapshot)
        self.assertEqual(len(pending(self.journal)), 1)
        with patch.dict(
            sys.modules, {"lap_mcp": types.SimpleNamespace(connection=lambda _: self.jira)}
        ):
            workers, results = _reconcile_effects(self.config, self.journal, None, None, None)
        self.assertEqual(workers, [])
        self.assertEqual(next(iter(results.values()))["status"], "projected")
        self.assertEqual(self.apply()["status"], "already_projected")
        self.assertEqual(len(self.jira.posts), 1)

    def test_unknown_not_at_target_holds_claim_and_does_not_repost(self):
        from collegium_pipeline.capacity import Capacity

        self.jira.lose = True
        with self.assertRaises(RuntimeError):
            self.apply()
        self.jira.issue["fields"]["status"]["id"] = "10"
        self.assertEqual(self.apply()["status"], "reconciling")
        self.assertEqual(len(self.jira.posts), 1)
        self.assertTrue(Capacity(self.journal, self.config).unresolved(self.root))
        from unittest.mock import Mock

        from collegium_pipeline.delivery import Delivery

        workers, github = Mock(), Mock()
        driver = Delivery(
            self.config, self.journal, github, Mock(), self.path / "artifacts", workers=workers
        )
        with self.assertRaisesRegex(PolicyError, "unknown Jira projection"):
            driver.step(self.root)
        github.scope.assert_not_called()
        self.assertEqual(workers.mock_calls, [])

    def test_checkpoint_failure_never_posts_and_proven_unstarted_can_retry(self):
        def refuse(_):
            raise RuntimeError("Snapshot unavailable")

        self.journal.before_effect = refuse
        with self.assertRaises(CheckpointError):
            self.apply()
        self.assertEqual(self.jira.posts, [])
        self.journal.before_effect = lambda op: self.saved.append(op)
        self.assertEqual(self.apply()["status"], "projected")
        self.assertEqual(len(self.jira.posts), 1)

    def test_reconciler_only_calls_the_read_tool_even_after_permission_revocation(self):
        self.apply()
        op = next(
            e["data"]["operation"]
            for e in self.journal.events(self.root)
            if e["kind"] == "jira_projection_intent"
        )
        self.assertEqual(reconcile(self.journal, op, self.jira)["status"], "already_projected")
        self.assertEqual(
            self.apply({**self.permission, "enabled": False})["status"], "already_projected"
        )
        self.assertEqual(len(self.jira.posts), 1)

    def test_signed_store_restore_of_lost_apply_observes_and_never_resends(self):
        from unittest.mock import Mock

        from test_recovery import DiskStore

        from collegium_pipeline.recovery import WriteAhead, restore_checkpoint

        store = DiskStore(self.path / "independent")
        store.path.mkdir()
        identity = {"automation_id": "aut_owner", "run_id": "run_lost", "attempt_id": "att_lost"}
        writer = WriteAhead(self.config, self.journal, self.path / "artifacts", store, identity)
        self.journal.before_effect = writer.save
        self.jira.lose = True
        with self.assertRaises(RuntimeError):
            self.apply()
        self.journal.close()
        (self.path / "journal.sqlite3").unlink()
        http = Mock()
        http.request.return_value = (
            {
                "id": "run_lost",
                "automation_id": "aut_owner",
                "status": "failed",
                "item": {"event": {"data": {"action": "ticket", "operation": "projection-apply"}}},
                "attempts": [{"id": "att_lost", "n": 1, "status": "failed"}],
            },
            {},
        )
        with patch.dict(
            sys.modules, {"lap_mcp": types.SimpleNamespace(connection=lambda _: self.jira)}
        ):
            receipt = restore_checkpoint(self.config, self.path / "restored", store, http, None)
        self.journal = Journal(self.path / "restored/journal.sqlite3")
        self.assertEqual(receipt["external_mutations"], 0)
        self.assertEqual(receipt["broker"]["status"], "projected")
        self.assertEqual(self.apply()["status"], "already_projected")
        self.assertEqual(len(self.jira.posts), 1)

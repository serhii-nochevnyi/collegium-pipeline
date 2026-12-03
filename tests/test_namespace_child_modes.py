"""Versioned child capabilities through actual Git, signed helpers and checkpoints."""

import json
import time
import unittest
from unittest.mock import patch

import test_epic_templates
import test_namespace_client
import test_namespace_publication

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.transport import RemoteError


class ChildModeTests(unittest.TestCase):
    def fixture(self):
        setup = test_epic_templates.EpicTemplateTests.setUp
        gateway_init = test_namespace_client.Gateway.__init__

        def parent_setup(case):
            setup(case)
            case.parent.update(pr_draft=True, repair_pr_mode="draft")

        def gateway_setup(gateway, *args):
            gateway_init(gateway, *args)
            for helper in gateway.helpers.values():
                files = helper["code"]["current"]["files"]
                scope = json.loads(files["broker_scope.json"])
                scope.update(pr_draft=True, pr_mode_changes=True)
                files["broker_scope.json"] = json.dumps(scope)

        f = test_namespace_publication.NamespacePublicationTests()
        with (
            patch.object(test_epic_templates.EpicTemplateTests, "setUp", parent_setup),
            patch.object(test_namespace_client.Gateway, "__init__", gateway_setup),
        ):
            f.setUp()
        self.addCleanup(f.doCleanups)
        head = f.candidate()
        f.doc.update(head=head, state="opening_pr")
        f.driver._save(f.child, f.doc)
        result = f.broker.open_pr(f.child, f.branch, head, f.git.seed, "Draft child")
        f.doc.update(pr=result, state="reviewing")
        f.driver._save(f.child, f.doc)
        pr = f.prs[result["number"]]
        self.assertTrue(pr["draft"])
        for side in ("head", "base"):
            pr[side]["repo"]["full_name"] = "owner/repo"
        f.doc.update(started_at=time.time(), same_cause=0)
        f.driver._save(f.child, f.doc)
        return f, pr

    def test_signed_draft_creation_and_mode_restore_do_not_repeat_graphql(self):
        f, pr = self.fixture()
        native = test_namespace_client.broker.native
        provider = native.http_request.side_effect
        mutations = []

        def mode_provider(method, path, payload=None):
            if method == "POST" and path == "/graphql":
                mutations.append(payload)
                draft = "convertPullRequestToDraft" in payload["query"]
                op = "convertPullRequestToDraft" if draft else "markPullRequestReadyForReview"
                pr["draft"] = draft
                return 200, {"data": {op: {"pullRequest": {"id": pr["node_id"], "isDraft": draft}}}}
            return provider(method, path, payload)

        with patch.object(native, "http_request", side_effect=mode_provider):
            request = f.gateway.request
            interrupted = []

            def lose_result(method, path, payload=None):
                result = request(method, path, payload)
                if (
                    method == "GET"
                    and "/runs/" in path
                    and not interrupted
                    and '"pullRequest":' in result[0].get("output_tail", "")
                ):
                    interrupted.append(path)
                    # Persist the original native producer before interrupting
                    # result collection; an unacknowledged POST remains held.
                    f.engine.journal.checkpoint({"kind": "tick", "run_id": f.child})
                    raise RemoteError("fixture interrupted result read", unknown_outcome=True)
                return result

            with patch.object(f.gateway, "request", side_effect=lose_result):
                with self.assertRaises(RemoteError):
                    f.broker.draft(f.child, pr["number"], pr["node_id"], draft=False, cycle=0)
            self.assertFalse(pr["draft"])
            effects = list(f.gateway.effects)
            receipt = f.restore()
            self.assertEqual(receipt["external_mutations"], 0)
            self.assertIsNone(receipt["broker"])  # The checkpoint command was a periodic tick.
            self.assertEqual(f.gateway.effects, effects)
            self.assertEqual(len(mutations), 1)
            f.gateway.status = "running"
            self.assertEqual(
                f.broker.draft(f.child, pr["number"], pr["node_id"], draft=False, cycle=0),
                {"draft": False},
            )
            self.assertEqual(len(mutations), 1)
        self.assertEqual(len(f.prs), 1)

    def test_unknown_mode_response_cannot_be_completed_from_manual_mode_change(self):
        f, pr = self.fixture()
        native = test_namespace_client.broker.native
        provider = native.http_request.side_effect
        mutations = []

        def unresolved(method, path, payload=None):
            if method == "POST" and path == "/graphql":
                mutations.append(payload)
                return 200, {"errors": [{"message": "fixture uncertain mutation"}]}
            return provider(method, path, payload)

        with patch.object(native, "http_request", side_effect=unresolved):
            with self.assertRaises(RemoteError):
                f.broker.draft(f.child, pr["number"], pr["node_id"], draft=False, cycle=0)
            pr["draft"] = False  # A separate actor changes only the visible mode.
            with self.assertRaisesRegex(PolicyError, "successful typed"):
                f.broker.draft(f.child, pr["number"], pr["node_id"], draft=False, cycle=0)
        self.assertEqual(len(mutations), 1)
        self.assertFalse(
            any(
                e["kind"] == "broker_done" and e["data"]["key"] == "draft:0:False"
                for e in f.engine.journal.events(f.child)
            )
        )

    def test_delivery_continues_through_initial_and_repair_drafts(self):
        f, pr = self.fixture()
        with patch.object(f.driver, "_worker", return_value=None) as worker:
            self.assertEqual(f.driver._step(f.child)["action"], "waiting_worker")
            worker.assert_called_once()
        native = test_namespace_client.broker.native
        provider = native.http_request.side_effect

        def modes(method, path, payload=None):
            if method == "POST" and path == "/graphql":
                draft = "convertPullRequestToDraft" in payload["query"]
                op = "convertPullRequestToDraft" if draft else "markPullRequestReadyForReview"
                pr["draft"] = draft
                return 200, {"data": {op: {"pullRequest": {"id": pr["node_id"], "isDraft": draft}}}}
            return provider(method, path, payload)

        with patch.object(native, "http_request", side_effect=modes):
            f.broker.draft(f.child, pr["number"], pr["node_id"], draft=False, cycle=0)
            f.broker.draft(f.child, pr["number"], pr["node_id"], draft=True, cycle=1)
        f.doc.update(state="fixing")
        f.driver._save(f.child, f.doc)
        with patch.object(f.driver, "_worker", return_value=None) as worker:
            self.assertEqual(f.driver._step(f.child)["action"], "waiting_worker")
            worker.assert_called_once()

    def test_initial_draft_repair_is_owned_readonly_noop(self):
        f, pr = self.fixture()
        f.doc.update(repairs=0, failure_fingerprint=None, service_red=True)
        effects = list(f.gateway.effects)
        posts = list(f.posts)
        f.driver._repair(f.child, f.doc, {"kind": "fixture red CI"}, "fixture-ci")
        self.assertEqual(f.doc["state"], "fixing")
        self.assertEqual(f.doc["repairs"], 1)
        self.assertTrue(pr["draft"])
        self.assertEqual(f.gateway.effects, effects)
        self.assertEqual(f.posts, posts)
        self.assertFalse(
            any(
                e["kind"] == "broker_intent" and e["data"]["key"] == "draft:1:True"
                for e in f.engine.journal.events(f.child)
            )
        )
        f.driver._save(f.child, f.doc)
        with patch.object(f.driver, "_worker", return_value=None):
            self.assertEqual(f.driver._step(f.child)["action"], "waiting_worker")

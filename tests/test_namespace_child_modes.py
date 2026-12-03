"""Versioned child capabilities through actual Git, signed helpers and checkpoints."""

import json
import unittest
from unittest.mock import patch

import test_epic_templates
import test_namespace_client
import test_namespace_publication

from collegium_pipeline.transport import RemoteError


class ChildModeTests(unittest.TestCase):
    def test_signed_draft_creation_and_mode_restore_do_not_repeat_graphql(self):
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
            f.gateway.lose = True
            with self.assertRaises(RemoteError):
                f.broker.draft(f.child, pr["number"], pr["node_id"], draft=False, cycle=0)
            self.assertFalse(pr["draft"])
            effects = list(f.gateway.effects)
            receipt = f.restore()
            self.assertFalse(receipt["broker"]["draft"])
            self.assertEqual(f.gateway.effects, effects)
            self.assertEqual(len(mutations), 1)
            f.gateway.status = "running"
            self.assertEqual(
                f.broker.draft(f.child, pr["number"], pr["node_id"], draft=False, cycle=0),
                {"draft": False},
            )
            self.assertEqual(len(mutations), 1)
        self.assertEqual(len(f.prs), 1)

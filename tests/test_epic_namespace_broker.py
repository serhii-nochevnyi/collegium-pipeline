import base64
import copy
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import test_epic_integration_broker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import epic_namespace_broker as broker

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import epic_namespace as namespace


class NamespaceBrokerTests(unittest.TestCase):
    def setUp(self):
        self.f = test_epic_integration_broker.IntegrationBrokerTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.directory = self.f.root / "namespace"
        self.policy = {
            **{
                k: self.f.policy[k]
                for k in (
                    "owner",
                    "repository",
                    "repository_id",
                    "final_branch",
                    "allowed_paths",
                    "required_checks",
                )
            },
            "schema_version": "epic-namespace-policy/v1",
            "role": "integration",
            "server": "https://agentic-platform.infrateam-dev.xyz",
            "project_id": "prj_" + "1" * 32,
            "integration_namespace": namespace.NAMESPACE,
        }
        root = self.f.branch.split("/")[1]
        self.caller = {
            "automation_id": self.f.owner,
            "run_id": "run_first",
            "attempt_id": "att_first",
        }
        self.context = self.make_context(root, self.f.graph, self.f.children)
        self.f.policy = namespace.literal_policy(self.policy, root)
        self.ref, self.parts = namespace.packed_context(self.context, self.policy)
        self.event = {
            "action": "epic",
            "operation": "start",
            "profile": "epic-template",
            "graph": self.f.graph,
        }
        self.http = Mock()
        self.http.request.side_effect = self.platform_read

    def test_child_v2_draft_and_ready_use_exact_owned_pr(self):
        self.policy.update(
            schema_version="epic-namespace-policy/v2",
            role="child",
            child_pr={"draft": True, "mode_changes": True},
        )
        self.context = self.make_context(
            self.context["origin"]["root_id"], self.f.graph, self.f.children
        )
        self.ref, self.parts = namespace.packed_context(self.context, self.policy)
        self.upload()
        self.f.git("push", "origin", self.f.seed + ":refs/heads/" + self.f.branch)
        head = self.f.child("catalogue")
        child = self.f.children["catalogue"]
        pr = self.f.prs[1]
        pr.update(
            number=1, node_id="PR_owned", draft=False, body="<!-- collegium-run:" + child + " -->"
        )
        pr["head"]["repo"]["full_name"] = "owner/repo"
        pr["base"]["repo"]["full_name"] = "owner/repo"
        mutations = []
        observed = {"pr_read": False}

        def provider(method, path, payload=None):
            if method == "GET":
                if path == "/repos/owner/repo/pulls/1":
                    observed["pr_read"] = True
                return 200, self.provider_read(path)
            self.assertEqual((method, path), ("POST", "/graphql"))
            mutations.append(payload)
            draft = "convertPullRequestToDraft" in payload["query"]
            op = "convertPullRequestToDraft" if draft else "markPullRequestReadyForReview"
            pr["draft"] = draft
            return 200, {"data": {op: {"pullRequest": {"id": "PR_owned", "isDraft": draft}}}}

        for draft in (True, False):
            payload = {
                "child_id": child,
                "revision": {"head": head, "base": self.f.seed, "source_base": self.f.seed},
                "request": {
                    "method": "PR_MODE",
                    "path": "/repos/owner/repo/pull-mode",
                    "payload": {
                        "number": 1,
                        "pullRequestId": "PR_owned",
                        "branchName": "collegium/" + child,
                        "expectedHeadOid": head,
                        "draft": draft,
                    },
                },
            }
            with patch.object(broker.native, "http_request", side_effect=provider):
                self.assertEqual(
                    self.call("child-request", payload)["pullRequest"]["isDraft"], draft
                )
        self.assertEqual(len(mutations), 2)
        self.assertFalse(pr["draft"])
        # A PR can retain a cached older base after the live target advances.
        # Reject that snapshot before GraphQL instead of losing a successful effect.
        pr["base"]["sha"] = "e" * 40
        with (
            patch.object(broker.native, "http_request", side_effect=provider),
            self.assertRaises(broker.native.PreEffectRefused),
        ):
            self.call("child-request", payload)
        self.assertEqual(len(mutations), 2)
        pr["base"]["sha"] = self.f.seed
        observed["pr_read"] = False

        def retarget_during_owner(method, path):
            result = self.platform_read(method, path)
            if "/runs/" in path and observed["pr_read"]:
                pr["base"]["ref"] = "main"
            return result

        self.http.request.side_effect = retarget_during_owner
        with (
            patch.object(broker.native, "http_request", side_effect=provider),
            self.assertRaises(broker.native.PreEffectRefused),
        ):
            self.call("child-request", payload)
        self.assertEqual(pr["base"]["ref"], "main")
        self.assertEqual(len(mutations), 2)

    def test_child_v1_refuses_mode_and_v2_draft_scope_is_explicit(self):
        policy = {**self.policy, "role": "child"}
        child = next(iter(self.context["children"].values()))
        data = {
            "number": 1,
            "pullRequestId": "PR_owned",
            "branchName": "collegium/" + child,
            "expectedHeadOid": self.f.seed,
            "draft": True,
        }
        body = {
            "purpose": "write",
            "operation": "child-request",
            "payload": {
                "child_id": child,
                "revision": {},
                "request": {
                    "method": "PR_MODE",
                    "path": "/repos/owner/repo/pull-mode",
                    "payload": data,
                },
            },
        }
        with self.assertRaisesRegex(ValueError, "capability"):
            broker.child_request(body, self.context, policy)
        request = body["payload"]["request"]
        request.update(
            method="POST",
            path="/repos/owner/repo/pulls",
            payload={
                "title": "Child",
                "body": "<!-- collegium-run:" + child + " -->",
                "head": "collegium/" + child,
                "base": namespace.NAMESPACE + self.context["origin"]["root_id"],
                "draft": True,
                "maintainer_can_modify": False,
            },
        )
        with self.assertRaises(ValueError):
            broker.child_request(body, self.context, policy)
        policy.update(
            schema_version="epic-namespace-policy/v2",
            child_pr={"draft": True, "mode_changes": False},
        )
        self.assertTrue(broker.child_request(body, self.context, policy)[0]["pr_draft"])

    def make_context(self, root, graph, children):
        return {
            "schema_version": "epic-context/v1",
            "origin": {
                "schema_version": "epic-origin/v1",
                "root_id": root,
                "template_digest": "d" * 64,
            },
            "config_digest": self.f.config_digest,
            "graph_digest": contract.identity(graph),
            "ceiling_digest": namespace.ceiling_digest(self.policy),
            "target_head": self.f.seed,
            "intake": {"source": "snapshot"},
            "graph": graph,
            "children": children,
        }

    def platform_read(self, method, path):
        self.assertEqual(method, "GET")
        if path == "/api/automations/" + self.policy["owner"]:
            return {
                "project_id": self.policy["project_id"],
                "status": "paused",
                "running_run_id": self.caller["run_id"],
            }, {}
        self.assertEqual(
            path, "/api/automations/" + self.policy["owner"] + "/runs/" + self.caller["run_id"]
        )
        return {
            "id": self.caller["run_id"],
            "automation_id": self.policy["owner"],
            "status": "running",
            "started_by": {"kind": "person"},
            "attempts": [{"id": self.caller["attempt_id"], "n": 1, "status": "running"}],
            "item": {
                "source": "manual",
                "event": {"type": "lap.automation.manual", "data": self.event},
            },
        }, {}

    def proof(self, operation, payload=None, *, purpose="write", ref=None):
        now = int(time.time())
        return namespace.signed_request(
            self.policy,
            ref or self.ref,
            operation,
            payload,
            self.caller,
            self.f.key,
            purpose=purpose,
            issued_at=now,
            expires_at=now + 3600,
        )

    def call(self, operation, payload=None, *, purpose="write", ref=None):
        proof = self.proof(operation, payload, purpose=purpose, ref=ref)
        context = operation.startswith("context-")
        observing = purpose == "observe"
        path = "/repos/owner/repo/" + ("epic-context" if context else "epic-namespace")
        request = {
            "method": "GET" if observing else "NS_CONTEXT" if context else "NS_ACTION",
            "path": path + ("/observe" if observing else ""),
            "payload": proof,
        }
        return broker.handle(
            self.policy,
            request,
            self.directory,
            self.f.key,
            self.http,
            read=self.provider_read,
            remote=str(self.f.remote),
        )[1]

    def provider_read(self, path):
        try:
            return self.f.read(path)
        except IndexError:
            if "/git/ref/heads/" in path:
                return None
            raise

    def upload(self, ref=None, parts=None):
        for n, data in enumerate(parts or self.parts):
            self.call("context-part", {"index": n, "data": data}, purpose="context-write", ref=ref)
        self.call("context-finish", purpose="context-write", ref=ref)

    def core(self, action, *, context=None):
        context = context or self.context
        root = context["origin"]["root_id"]
        bootstrap = {
            "kind": "ensure",
            "expected_head": None,
            "target_head": self.f.seed,
            "previous_closed": None,
        }
        core = {
            "epic_id": root,
            "graph_digest": context["graph_digest"],
            "config_digest": context["config_digest"],
            "policy_digest": contract.identity(namespace.literal_policy(self.policy, root)),
            "bootstrap": bootstrap,
            "action": action,
        }
        core["action_id"] = contract.identity(core)
        return core

    def test_native_signed_integration_uses_per_root_leases_and_observes_existing_git_effects(self):
        def provider(method, path, payload=None):
            self.assertEqual(method, "GET")
            return 200, self.f.read(path)

        with patch.object(broker.native, "http_request", side_effect=provider):
            self.upload()
            ensure = self.core(
                {
                    "kind": "ensure",
                    "expected_head": None,
                    "target_head": self.f.seed,
                    "previous_closed": None,
                }
            )
            first = self.call("integration-action", ensure)
            self.assertEqual(first["sha"], self.f.seed)
            self.f.child("catalogue")
            action = self.core(self.f.merge("catalogue", self.f.seed)["action"])
            merged = self.call("integration-action", action)
            self.assertFalse(merged["already_observed"])
            observed = self.call("integration-action", action, purpose="observe")
            self.assertTrue(observed["observed"])
            self.assertEqual(observed["sha"], merged["sha"])
            self.assertEqual(
                self.f.read("/repos/owner/repo/git/ref/heads/" + self.f.branch)["object"]["sha"],
                merged["sha"],
            )
            root2 = str(uuid4())
            graph2 = copy.deepcopy(self.f.graph)
            for task in [graph2["epic"], *[n["task"] for n in graph2["tickets"]]]:
                task["source_id"] += "-second"
            second = self.make_context(root2, graph2, {k: str(uuid4()) for k in self.f.children})
            ref2, parts2 = namespace.packed_context(second, self.policy)
            self.caller = {**self.caller, "run_id": "run_second", "attempt_id": "att_second"}
            self.event = {**self.event, "graph": graph2}
            self.upload(ref2, parts2)
            second_seed = self.call(
                "integration-action", self.core(ensure["action"], context=second), ref=ref2
            )
            self.assertEqual(second_seed["ref"], namespace.NAMESPACE + root2)
            self.assertEqual(second_seed["sha"], self.f.seed)
            self.assertEqual(
                self.f.read("/repos/owner/repo/git/ref/heads/" + self.f.branch)["object"]["sha"],
                merged["sha"],
            )
            self.assertEqual(
                self.f.read("/repos/owner/repo/git/ref/heads/main")["object"]["sha"], self.f.seed
            )
            leases = list((self.directory / "integration").glob("*/lease.json"))
            self.assertEqual(len(leases), 2)
            self.assertEqual(
                {json.loads(p.read_text())["epic_id"] for p in leases},
                {self.context["origin"]["root_id"], root2},
            )

    def test_child_role_narrows_branch_and_paths_to_the_selected_admitted_node(self):
        self.policy = {**self.policy, "role": "child"}
        self.upload()
        self.f.git("push", "origin", self.f.seed + ":refs/heads/" + self.f.branch)
        child = self.f.children["catalogue"]
        request = {
            "method": "POST",
            "path": "/repos/owner/repo/git/refs",
            "payload": {"ref": "refs/heads/collegium/" + child, "sha": self.f.seed},
        }
        calls = []

        def execute(scope, actual, *, before_effect):
            before_effect()
            calls.append((scope, actual))
            self.f.git("push", "origin", self.f.seed + ":" + actual["payload"]["ref"])
            return 201, {"created": True}

        with patch.object(broker.native, "execute", side_effect=execute):
            revision = {"head": None, "base": self.f.seed, "source_base": self.f.seed}
            result = self.call(
                "child-request", {"child_id": child, "revision": revision, "request": request}
            )
            self.assertTrue(result["created"])
            self.assertEqual(calls[0][0]["base_branch"], self.f.branch)
            self.assertEqual(calls[0][0]["allowed_paths"], ["tests/catalogue.py"])
            wrong = {
                "method": "GIT_COMMIT",
                "path": "/repos/owner/repo/git/commit-on-branch",
                "payload": {
                    "branch": {
                        "repositoryNameWithOwner": "owner/repo",
                        "branchName": "collegium/" + child,
                    },
                    "expectedHeadOid": self.f.seed,
                    "message": {"headline": "candidate", "body": "Collegium-Action: " + "0" * 64},
                    "fileChanges": {
                        "additions": [
                            {
                                "path": "tests/guide.py",
                                "contents": base64.b64encode(b"wrong node").decode(),
                            }
                        ],
                        "deletions": [],
                    },
                },
            }
            with self.assertRaisesRegex(ValueError, "outside"):
                self.call(
                    "child-request",
                    {
                        "child_id": child,
                        "revision": {**revision, "head": self.f.seed},
                        "request": wrong,
                    },
                )
            self.assertEqual(len(calls), 1)
            raw = {
                "method": "POST",
                "path": "/repos/owner/repo/git/refs",
                "payload": {"ref": "refs/heads/main", "sha": self.f.seed},
            }
            with self.assertRaises(ValueError):
                broker.handle(self.policy, raw, self.directory, self.f.key, self.http)
            self.assertEqual(len(calls), 1)

    def test_expiry_after_owner_reads_and_post_effect_failure_keep_different_outcomes(self):
        self.upload()
        core = self.core(
            {
                "kind": "ensure",
                "expected_head": None,
                "target_head": self.f.seed,
                "previous_closed": None,
            }
        )
        proof = self.proof("integration-action", core)
        request = {
            "method": "NS_ACTION",
            "path": "/repos/owner/repo/epic-namespace",
            "payload": proof,
        }
        clock = [proof["body"]["issued_at"] + 1]

        def delayed_owner(method, path):
            value = self.platform_read(method, path)
            if "/runs/" in path:
                clock[0] = proof["body"]["expires_at"] + 1
            return value

        self.http.request.side_effect = delayed_owner
        with (
            patch.object(broker.integration, "apply") as apply,
            self.assertRaisesRegex(ValueError, "expired"),
        ):
            broker.handle(
                self.policy,
                request,
                self.directory,
                self.f.key,
                self.http,
                read=self.provider_read,
                remote=str(self.f.remote),
                now=lambda: clock[0],
            )
        apply.assert_not_called()
        self.assertFalse((self.directory / "integration").exists())
        self.http.request.side_effect = self.platform_read

        def lost_readback(*args, **kwargs):
            kwargs["before_effect"]()
            raise ValueError("Post-write provider view moved")

        with (
            patch.object(broker.integration, "apply", side_effect=lost_readback),
            self.assertRaises(broker.NamespaceOutcomeUnknown),
        ):
            self.call("integration-action", core)

    def test_child_pr_checks_exact_live_revision_and_keeps_post_write_mismatch_unknown(self):
        self.policy = {**self.policy, "role": "child"}
        self.upload()
        self.f.git("push", "origin", self.f.seed + ":refs/heads/" + self.f.branch)
        head = self.f.child("catalogue")
        child = self.f.children["catalogue"]
        request = {
            "method": "POST",
            "path": "/repos/owner/repo/pulls",
            "payload": {
                "title": "Admitted child",
                "body": "<!-- collegium-run:" + child + " -->\n\nAccepted graph child",
                "head": "collegium/" + child,
                "base": self.f.branch,
                "draft": False,
                "maintainer_can_modify": False,
            },
        }
        payload = {
            "child_id": child,
            "revision": {"head": head, "base": self.f.seed, "source_base": self.f.seed},
            "request": request,
        }
        writes = []

        def publish(scope, actual, *, before_effect):
            before_effect()
            writes.append(actual)
            return 201, {"number": 1}

        with patch.object(broker.native, "execute", side_effect=publish):
            self.assertEqual(self.call("child-request", payload)["number"], 1)
        self.assertEqual(len(writes), 1)
        moved = [False]
        original_read = self.provider_read

        def move_during_owner(method, path):
            value = self.platform_read(method, path)
            if "/runs/" in path:
                moved[0] = True
            return value

        def changed_ref(path):
            value = original_read(path)
            if moved[0] and path.endswith("/git/ref/heads/collegium/" + child):
                return {**value, "object": {"type": "commit", "sha": "e" * 40}}
            return value

        self.http.request.side_effect = move_during_owner
        self.provider_read = changed_ref
        with (
            patch.object(broker.native, "execute", side_effect=publish),
            self.assertRaises(broker.native.PreEffectRefused),
        ):
            self.call("child-request", payload)
        self.assertEqual(len(writes), 1)
        self.http.request.side_effect = self.platform_read
        self.provider_read = original_read

        def mismatched(scope, actual, *, before_effect):
            value = publish(scope, actual, before_effect=before_effect)
            self.f.prs[1]["head"]["sha"] = "e" * 40
            return value

        with (
            patch.object(broker.native, "execute", side_effect=mismatched),
            self.assertRaises(broker.NamespaceOutcomeUnknown),
        ):
            self.call("child-request", payload)
        self.assertEqual(len(writes), 2)
        self.f.git("push", "origin", head + ":refs/heads/" + self.f.branch)
        with (
            patch.object(broker.native, "execute", side_effect=publish),
            self.assertRaises(broker.native.PreEffectRefused),
        ):
            self.call("child-request", payload)
        self.assertEqual(len(writes), 2)

    def test_lost_context_readback_and_changed_native_owner_never_claim_a_prior_effect_unstarted(
        self,
    ):
        core = self.core(
            {
                "kind": "ensure",
                "expected_head": None,
                "target_head": self.f.seed,
                "previous_closed": None,
            }
        )
        with self.assertRaises(broker.NamespaceOutcomeUnknown):
            self.call("integration-action", core, purpose="observe")
        self.assertFalse(self.directory.exists())
        self.upload()
        self.event = {
            "action": "epic",
            "operation": "resume",
            "profile": "epic-template",
            "run_id": str(uuid4()),
        }
        with self.assertRaises(ValueError), patch.object(broker.integration, "apply") as apply:
            self.call("integration-action", core)
        apply.assert_not_called()
        self.assertFalse((self.directory / "integration").exists())


if __name__ == "__main__":
    unittest.main()

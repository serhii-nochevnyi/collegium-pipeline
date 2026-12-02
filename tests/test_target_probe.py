"""Exact target probe closure uses actual typed broker and provider-shaped reads."""

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

import test_target_client
from test_target_authority import entry

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import target_authority as authority
from collegium_pipeline import target_package, target_probe, target_revision


class TargetProbeTests(unittest.TestCase):
    def setUp(self):
        self.f = test_target_client.TargetClientTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        f = self.f
        self.target_core = f.prepare().prepared["core"]
        self.policy = {
            "schema_version": "epic-target-probe-policy/v1",
            "target_policy_digest": contract.identity(f.policy),
            "probe": {"number": 90, "node_id": "PR_probe"},
            "creation_digest": "6" * 64,
            "required_checks": [{"name": "quality", "app_slug": "github-actions"}],
        }
        receipt = target_revision.receipt(self.target_core, f.policy, f.rpc.key, tree="7" * 40)
        self.head = target_revision.commit_identity(
            self.target_core, f.policy, f.rpc.key, tree="7" * 40
        )
        self.core = {
            "schema_version": "epic-target-probe-close/v1",
            "policy_digest": contract.identity(self.policy),
            "target_core": self.target_core,
            "receipt": receipt,
            "head": self.head,
            "final_pr": {"number": 91, "node_id": "PR_final"},
        }
        self.probe = {
            "number": 90,
            "node_id": "PR_probe",
            "draft": True,
            "merged": False,
            "state": "open",
            "body": "<!-- collegium-epic-ci:" + f.root + " -->\n\nprobe",
            "head": {
                "sha": self.head,
                "ref": f.policy["integration_branch"],
                "repo": {"id": f.policy["repository_id"]},
            },
            "base": {
                "sha": f.policy["admission_target"],
                "ref": f.policy["final_branch"],
                "repo": {"id": f.policy["repository_id"]},
            },
        }
        self.final = {
            **copy.deepcopy(self.probe),
            "number": 91,
            "node_id": "PR_final",
            "draft": False,
            "mergeable": True,
            "body": "<!-- collegium-run:" + f.root + " -->\n\nfinal",
        }
        self.final["head"]["ref"] = "collegium/" + f.root
        self.final["base"]["sha"] = self.target_core["target_head"]
        self.writes = []
        self.final_ci = True
        self.lose_reply = False
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def frame(self, purpose="write"):
        return target_probe.request(
            self.core,
            self.policy,
            self.f.policy,
            self.f.rpc.key,
            purpose=purpose,
            identity=self.f.identity,
            issued_at=100,
            expires_at=1000,
        )

    def read(self, path):
        if "/pulls?" in path:
            return [copy.deepcopy(self.probe)]
        if path.endswith("/pulls/90"):
            return copy.deepcopy(self.probe)
        if path.endswith("/pulls/91"):
            return copy.deepcopy(self.final)
        if "/git/ref/heads/" in path:
            branch = unquote(path.split("/git/ref/heads/")[1])
            return {
                "object": {
                    "sha": self.target_core["target_head"]
                    if branch == self.f.policy["final_branch"]
                    else self.head
                }
            }
        if "/actions/runs?" in path:
            return {
                "total_count": 1,
                "workflow_runs": [
                    {
                        "head_sha": self.head,
                        "event": "pull_request",
                        "check_suite_id": 5,
                        "pull_requests": [{"number": 91 if self.final_ci else 90}],
                    }
                ],
            }
        if "/check-runs?" in path:
            return {
                "total_count": 1,
                "check_runs": [
                    {
                        "name": "quality",
                        "id": 1,
                        "head_sha": self.head,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"id": 5, "slug": "github-actions"},
                        "check_suite": {"id": 5},
                    }
                ],
            }
        if "/statuses?" in path:
            return []
        raise AssertionError(path)

    def write(self, method, path, payload):
        self.assertEqual(
            (method, path, payload),
            ("PATCH", "/repos/" + self.f.policy["repository"] + "/pulls/90", {"state": "closed"}),
        )
        self.writes.append((method, path, payload))
        self.probe["state"] = "closed"
        if self.lose_reply:
            raise OSError("Accepted close response lost")
        return 200, copy.deepcopy(self.probe)

    def handle(self, purpose="write", *, policy=True):
        request = {
            "method": "GET" if purpose == "observe" else "PROBE_CLOSE",
            "path": "/repos/"
            + self.f.policy["repository"]
            + "/epic-target/probe-close"
            + ("/observe" if purpose == "observe" else ""),
            "payload": {"proof": self.frame(purpose)},
        }
        with patch.object(entry.native, "http_request", side_effect=self.write):
            return entry.handle(
                self.f.policy,
                request,
                Path(self.directory.name),
                self.f.rpc.key,
                self.f.http,
                read=self.read,
                now=lambda: 101,
                probe_policy=self.policy if policy else None,
            )

    def test_exact_final_pr_ci_then_close_and_original_observation(self):
        self.assertFalse(self.handle("observe")[1]["observed"])
        self.final_ci = False
        with self.assertRaisesRegex(entry.native.PreEffectRefused, "pre-effect"):
            self.handle()
        self.assertEqual(self.writes, [])
        self.final_ci = True
        first = self.handle()[1]
        self.assertEqual(first["state"], "closed")
        self.f.http.run["status"] = "failed"
        self.f.http.run["attempts"][0]["status"] = "failed"
        observed = self.handle("observe")[1]
        self.assertTrue(observed["observed"])
        self.assertEqual({k: observed[k] for k in first}, first)
        self.assertEqual(len(self.writes), 1)

    def test_resume_can_only_close_and_cannot_authorize_the_original_git_write(self):
        self.f.http.run["item"]["event"]["data"] = {
            "action": "epic",
            "operation": "resume",
            "profile": "epic-template",
            "run_id": self.f.root,
        }
        with self.assertRaisesRegex(ValueError, "native operation"):
            authority.owner_checked(
                {"core": self.target_core, "purpose": "write", "native_identity": self.f.identity},
                self.f.policy,
                self.f.http,
            )
        self.assertEqual(self.handle()[1]["state"], "closed")
        self.assertEqual(len(self.writes), 1)

    def test_lost_close_ack_recovers_observing_without_another_patch(self):
        self.lose_reply = True
        with self.assertRaises(target_probe.CloseOutcomeUnknown):
            self.handle()
        self.assertEqual(self.handle("observe")[1]["state"], "closed")
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.handle()[1]["state"], "closed")
        self.assertEqual(len(self.writes), 1)

    def test_absent_capability_and_changed_canonical_head_refuse_without_effect(self):
        with self.assertRaisesRegex(ValueError, "separate literal"):
            self.handle(policy=False)
        self.core["head"] = "0" * 40
        with self.assertRaisesRegex(ValueError, "canonical adopted"):
            self.handle()
        self.assertEqual(self.writes, [])

    def test_stale_probe_projection_and_moved_final_ref_hold_before_patch(self):
        self.probe["head"]["sha"] = "0" * 40
        with self.assertRaisesRegex(entry.native.PreEffectRefused, "pre-effect"):
            self.handle()
        self.assertEqual(self.writes, [])
        self.probe["head"]["sha"] = self.head
        original = self.read

        def moved(path):
            if (
                "/git/ref/heads/" in path
                and unquote(path.split("/git/ref/heads/")[1]) == "collegium/" + self.f.root
            ):
                return {"object": {"sha": "0" * 40}}
            return original(path)

        with patch.object(self, "read", side_effect=moved):
            with self.assertRaisesRegex(entry.native.PreEffectRefused, "pre-effect"):
                self.handle()
        self.assertEqual(self.writes, [])

    def test_separate_policy_is_in_the_exact_standalone_helper_closure(self):
        files = target_package.files(
            Path(__file__).resolve().parents[1], self.f.policy, probe_policy=self.policy
        )
        self.assertIn("epic-target/target_probe_scope.json", files)
        self.assertIn("epic-target/collegium_pipeline/target_probe.py", files)
        self.assertLess(sum(len(v.encode()) for v in files.values()), 256000)

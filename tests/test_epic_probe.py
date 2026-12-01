"""A graph probe drives CI without granting generic PR changes or duplicate creation."""

import copy
import unittest
from urllib.parse import unquote

import test_epic_integration_broker as fixtures

broker = fixtures.broker


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.IntegrationBrokerTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        f = self.f
        f.apply(f.native_body(f.ensure()["action"]))
        f.child("catalogue")
        self.head = f.apply(f.native_body(f.merge("catalogue", f.seed)["action"]))["sha"]
        self.action = {
            "kind": "probe",
            "operation": "ensure",
            "head": self.head,
            "target_head": f.seed,
        }
        self.probe = None
        self.final = None
        self.writes = []
        self.effects = []
        self.final_runs = False

    def read(self, path):
        f = self.f
        if "/pulls?" in path:
            return [self.probe] if self.probe else []
        if path.endswith("/pulls/90"):
            return copy.deepcopy(self.probe)
        if path.endswith("/pulls/91"):
            return copy.deepcopy(self.final)
        if "/git/ref/heads/" in path:
            ref = unquote(path.split("/git/ref/heads/")[1])
            return {"object": {"sha": f.seed if ref == "main" else self.head}}
        if "/actions/runs?" in path:
            return {
                "total_count": 1,
                "workflow_runs": [
                    {
                        "head_sha": self.head,
                        "event": "pull_request",
                        "check_suite_id": 5,
                        "pull_requests": [{"number": 91 if self.final_runs else 90}],
                    }
                ],
            }
        if "/check-runs?" in path:
            value = f.read(path)
            value["check_runs"][0]["check_suite"] = {"id": 5}
            return value
        return f.read(path)

    def write(self, method, path, payload):
        self.writes.append((method, path, payload))
        if method == "POST":
            self.assertEqual(path, "/repos/owner/repo/pulls")
            self.assertEqual(payload["head"], self.f.branch)
            self.assertEqual(payload["base"], "main")
            self.assertTrue(payload["draft"])
            self.probe = {
                "number": 90,
                "node_id": "PR_probe",
                "body": payload["body"],
                "draft": True,
                "merged": False,
                "state": "open",
                "head": {"sha": self.head, "ref": self.f.branch, "repo": {"id": 123}},
                "base": {"sha": self.f.seed, "ref": "main", "repo": {"id": 123}},
            }
        else:
            self.assertEqual(
                (method, path, payload),
                ("PATCH", "/repos/owner/repo/pulls/90", {"state": "closed"}),
            )
            self.probe["state"] = "closed"

    def apply(self, action, *, observe=False):
        return broker.apply(
            self.f.native_body(action),
            self.f.policy,
            self.f.key,
            self.read,
            write=self.write,
            observation_only=observe,
            before_effect=lambda: self.effects.append(True),
        )

    def test_probe_create_reconcile_and_close_only_after_its_final_pr_own_green_ci(self):
        self.assertIsNone(self.apply(self.action, observe=True))
        self.assertEqual(self.writes, [])
        created = self.apply(self.action)
        self.assertEqual(created["pr"], {"number": 90, "node_id": "PR_probe"})
        self.assertEqual(self.apply(self.action, observe=True), created)
        self.assertEqual(self.apply(self.action), created)
        self.assertEqual(len(self.writes), 1)
        self.final = {
            **copy.deepcopy(self.probe),
            "number": 91,
            "node_id": "PR_final",
            "draft": False,
            "mergeable": True,
            "body": "<!-- collegium-run:" + self.f.epic + " -->\n\nfinal",
        }
        self.final["head"]["ref"] = "collegium/" + self.f.epic
        close = {
            **self.action,
            "operation": "close",
            "pr": created["pr"],
            "final_pr": {"number": 91, "node_id": "PR_final"},
        }
        self.assertIsNone(self.apply(close, observe=True))
        with self.assertRaisesRegex(ValueError, "CI provider is missing"):
            self.apply(close)
        self.assertEqual(len(self.writes), 1)  # Probe green does not count as final PR green.
        self.final_runs = True
        closed = self.apply(close)
        self.assertEqual(closed["state"], "closed")
        self.assertEqual(self.apply(close, observe=True), closed)
        self.assertEqual(self.apply(close), closed)
        self.assertEqual(len(self.writes), 2)
        self.assertEqual(len(self.effects), 2)

    def test_probe_cannot_close_a_different_pr_or_issue_new_writes_when_observing(self):
        self.apply(self.action)
        close = {
            **self.action,
            "operation": "close",
            "pr": {"number": 895, "node_id": "other"},
            "final_pr": {"number": 91, "node_id": "PR_final"},
        }
        with self.assertRaisesRegex(ValueError, "exact CI probe"):
            self.apply(close)
        self.assertEqual(len(self.writes), 1)
        # A later integration head is observable, without crediting it as a new accepted merge.
        self.probe["head"]["sha"] = "e" * 40
        self.assertEqual(self.apply(self.action, observe=True)["sha"], "e" * 40)
        self.assertEqual(len(self.writes), 1)

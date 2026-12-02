"""One leased publication is confirmed in both provider views without a new commit."""

import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import native_github_broker as broker


class RefPublicationTests(unittest.TestCase):
    def setUp(self):
        self.branch = "collegium/11111111-1111-4111-8111-111111111111"
        self.parent, self.head, self.tree = "a" * 40, "b" * 40, "c" * 40
        self.expected = {
            "parents": [self.parent],
            "tree": self.tree,
            "message": "Apply candidate\n\nCollegium-Action: " + "d" * 64,
        }
        self.api = self.parent
        self.git = self.head
        self.writes = []
        self.authorize = Mock()
        self.commit = {
            "sha": self.head,
            "parents": [{"sha": self.parent}],
            "tree": {"sha": self.tree},
            "message": self.expected["message"],
        }

    def http(self, method, path, payload=None):
        prefix = "/repos/owner/repo"
        if method == "GET" and path == prefix + "/git/commits/" + self.head:
            return 200, self.commit
        if method == "GET" and path == prefix + "/git/ref/heads/" + self.branch:
            return 200, {
                "ref": "refs/heads/" + self.branch,
                "object": {"type": "commit", "sha": self.api},
            }
        self.assertEqual(
            (method, path, payload),
            (
                "PATCH",
                prefix + "/git/refs/heads/" + self.branch,
                {"sha": self.head, "force": False},
            ),
        )
        self.writes.append((method, path, copy.deepcopy(payload)))
        self.api = self.head
        return 200, {"object": {"sha": self.head}}

    def confirm(self):
        with patch.object(broker, "http_request", side_effect=self.http):
            return broker.confirm_published_ref(
                "owner/repo",
                self.branch,
                self.parent,
                self.head,
                self.expected,
                lambda: self.git,
                authorize=self.authorize,
            )

    def test_exact_known_git_object_is_published_once_then_read_back_without_write(self):
        self.confirm()
        self.assertEqual(self.api, self.git)
        self.assertEqual(len(self.writes), 1)
        self.authorize.assert_called_once()
        self.confirm()
        self.assertEqual(len(self.writes), 1)
        self.authorize.assert_called_once()

    def test_unexpected_api_head_or_changed_candidate_holds_without_ref_write(self):
        self.api = "e" * 40
        with self.assertRaisesRegex(broker.RefPublicationUnresolved, "third head"):
            self.confirm()
        self.api = self.parent
        self.commit["message"] = "Unrelated object"
        with self.assertRaisesRegex(broker.RefPublicationUnresolved, "sealed candidate"):
            self.confirm()
        self.assertEqual(self.writes, [])

    def test_native_authority_is_rechecked_immediately_before_api_phase(self):
        calls = []
        original = self.http

        def http(method, path, payload=None):
            calls.append(method)
            return original(method, path, payload)

        self.authorize.side_effect = lambda: calls.append("authorize")
        with patch.object(broker, "http_request", side_effect=http):
            broker.confirm_published_ref(
                "owner/repo",
                self.branch,
                self.parent,
                self.head,
                self.expected,
                lambda: self.git,
                authorize=self.authorize,
            )
        position = calls.index("PATCH")
        self.assertEqual(calls[position - 1], "authorize")
        self.assertEqual(len(self.writes), 1)

    def test_push_with_lost_ack_confirms_one_real_git_commit_through_api(self):
        import base64
        import subprocess

        from test_epic_integration_broker import IntegrationBrokerTests

        f = IntegrationBrokerTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        branch = "collegium/" + f.children["catalogue"]
        f.git("push", "origin", f.seed + ":refs/heads/" + branch)
        parent = f.seed
        api_head = [parent]
        writes, pushes = [], []
        original = subprocess.run

        def run(args, *a, **kw):
            args = list(args)
            if args[:3] == ["git", "clone", "--no-checkout"]:
                args[3] = str(f.remote)
            result = original(args, *a, **kw)
            if args[:2] == ["git", "push"]:
                pushes.append(True)
                raise subprocess.CalledProcessError(
                    1, args, output=result.stdout, stderr="reply lost"
                )
            return result

        def http(method, path, payload=None):
            prefix = "/repos/owner/repo"
            if method == "GET" and path == prefix + "/git/ref/heads/" + branch:
                return 200, {
                    "ref": "refs/heads/" + branch,
                    "object": {"type": "commit", "sha": api_head[0]},
                }
            if method == "GET" and path.startswith(prefix + "/git/commits/"):
                return 200, f.read(path)
            self.assertEqual((method, path), ("PATCH", prefix + "/git/refs/heads/" + branch))
            self.assertFalse(payload["force"])
            writes.append(payload)
            api_head[0] = payload["sha"]
            return 200, {"object": {"sha": api_head[0]}}

        payload = {
            "branch": {"repositoryNameWithOwner": "owner/repo", "branchName": branch},
            "expectedHeadOid": parent,
            "message": {"headline": "Apply candidate", "body": "Collegium-Action: " + "d" * 64},
            "fileChanges": {
                "additions": [
                    {
                        "path": "tests/publication.py",
                        "contents": base64.b64encode(b"VALUE = 1\n").decode(),
                    }
                ],
                "deletions": [],
            },
        }
        with (
            patch.object(broker.subprocess, "run", side_effect=run),
            patch.object(broker, "http_request", side_effect=http),
        ):
            status, value = broker.publish_commit(f.scope, payload)
        head = value["commit"]["oid"]
        self.assertEqual(status, 200)
        self.assertEqual(len(pushes), 1)
        self.assertEqual(len(writes), 1)
        self.assertEqual(api_head[0], head)
        self.assertEqual(f.git("ls-remote", "origin", "refs/heads/" + branch).split()[0], head)
        self.assertEqual(
            f.read("/repos/owner/repo/git/commits/" + head)["parents"], [{"sha": parent}]
        )

    def test_frozen_protocol_approval_is_exact_and_still_scoped_to_its_dev_role(self):
        from collegium_pipeline.broker_compatibility import UPGRADES, approved

        self.assertEqual(len(UPGRADES), 3)
        for entry in UPGRADES:
            role_key = "integration_broker" if entry["role"] == "integration" else "native_broker"
            config = {k: entry[k] for k in ("server", "project_id", "repository")}
            config.update(
                native_broker={
                    "automation_id": entry["automation_id"],
                    "approved_digest": entry["before"],
                },
                epic_delivery={role_key: {"automation_id": entry["automation_id"]}},
            )
            self.assertTrue(approved(config, {"id": entry["automation_id"]}, entry["after"]))
            self.assertFalse(
                approved(
                    {**config, "server": "https://agentic-platform.infrateam.xyz"},
                    {"id": entry["automation_id"]},
                    entry["after"],
                )
            )
            self.assertFalse(approved(config, {"id": entry["automation_id"]}, "0" * 64))

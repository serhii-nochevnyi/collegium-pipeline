"""Read-only egress preserves rate-limit evidence without local token fallback."""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_provider_events
import test_provider_store_rpc

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.provider_events import RefetchDeferred
from collegium_pipeline.provider_github import Github
from collegium_pipeline.provider_refetch import Reader


class ProviderGithubTests(unittest.TestCase):
    def setUp(self):
        fixture = test_provider_events.ProviderEventsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.native = test_provider_store_rpc.NativeFixture(fixture)
        self.native.rows[fixture.policy["owner"]]["target"]["repositories"][0]["access"] = "read"

        def request(method, path, payload=None):
            self.assertEqual(method, "GET")
            if "/github-connections" in path:
                return {"connections": [{"id": "ghc_platform_app", "kind": "github_app"}]}, {}
            return self.native.request(method, path, payload)

        platform = SimpleNamespace(origin=self.native.origin, request=request)
        self.client = Github(
            fixture.policy, self.native.identity, platform, "test-key", clock=lambda: 1000
        )
        self.status, self.headers = 200, {}
        self.body = {"id": 123, "full_name": "owner/repo"}
        self.calls = []

    def curl(self, command, **kwargs):
        self.calls.append(command)
        self.assertEqual(command[:2], ["curl", "--disable"])
        self.assertEqual(command[command.index("--request") + 1], "GET")
        self.assertNotIn("X-Api-Key", str(command))
        self.assertNotIn("Authorization", str(command))
        Path(command[command.index("--output") + 1]).write_text(json.dumps(self.body))
        Path(command[command.index("--dump-header") + 1]).write_text(
            f"HTTP/2 {self.status}\n" + "\n".join(k + ": " + v for k, v in self.headers.items())
        )
        return SimpleNamespace(returncode=0, stdout=str(self.status))

    def test_scoped_app_egress_reads_current_evidence_without_personal_credentials(self):
        self.client.scope()
        Reader(self.fixture.policy, self.client)  # Same production Reader contract.
        with patch("collegium_pipeline.provider_github.subprocess.run", side_effect=self.curl):
            self.assertEqual(self.client.read(), self.body)
            self.body = []
            self.assertEqual(self.client.read("/pulls/88/reviews?per_page=100&page=1"), [])
        self.assertTrue(
            all(c[-1].startswith("https://api.github.com/repos/owner/repo") for c in self.calls)
        )
        self.assertEqual(self.native.posts, [])
        with self.assertRaises(PolicyError):
            self.client.read("/git/refs")

    def test_retry_after_and_primary_reset_become_deferred_reads(self):
        self.status, self.headers = 429, {"retry-after": "600"}
        self.body = {"message": "secondary rate limit"}
        with patch("collegium_pipeline.provider_github.subprocess.run", side_effect=self.curl):
            with self.assertRaises(RefetchDeferred) as raised:
                self.client.read()
            self.assertEqual(raised.exception.seconds, 600)
            self.status = 403
            self.headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1120"}
            with self.assertRaises(RefetchDeferred) as raised:
                self.client.read()
            self.assertEqual(raised.exception.seconds, 120)
            self.status, self.headers = 429, {}
            with self.assertRaises(RefetchDeferred) as raised:
                self.client.read()
            self.assertEqual(raised.exception.seconds, 60)

    def test_permission_error_is_held_without_echoing_provider_body(self):
        self.status, self.body = 403, {"message": "private response text"}
        with patch("collegium_pipeline.provider_github.subprocess.run", side_effect=self.curl):
            with self.assertRaises(PolicyError) as raised:
                self.client.read()
        self.assertNotIn("private response text", str(raised.exception))

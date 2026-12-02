"""Current provider evidence replaces event conclusions without granting delivery."""

import copy
import unittest
from unittest.mock import Mock

import test_provider_events

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.provider_refetch import Reader


class ProviderRefetchTests(unittest.TestCase):
    def setUp(self):
        fixture = test_provider_events.ProviderEventsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.github = Mock()
        self.github.repository = fixture.policy["repository"]
        self.github.repository_id = fixture.policy["repository_id"]
        self.github.reader = None
        self.github.config = {
            "github_connection_id": fixture.policy["connection_id"],
            "project_id": fixture.policy["project_id"],
            "server": fixture.policy["server"],
            "broker_reads": "native_script",
        }
        self.pr = {
            "number": 88,
            "node_id": "PR_88",
            "state": "open",
            "draft": False,
            "head": {"sha": "b" * 40, "repo": {"id": 123}},
            "base": {"sha": "c" * 40, "repo": {"id": 123}},
        }
        self.calls = []
        self.github.read.side_effect = self.read
        self.reader = Reader(fixture.policy, self.github, clock=lambda: 12345)

    def read(self, path=""):
        self.calls.append(path)
        if path == "":
            return {"id": 123, "full_name": "owner/repo"}
        if path == "/pulls/88":
            return copy.deepcopy(self.pr)
        if "/check-runs?" in path:
            self.assertIn("filter=all", path)
            self.assertIn("b" * 40, path)
            return {
                "total_count": 1,
                "check_runs": [
                    {
                        "id": 77,
                        "head_sha": "b" * 40,
                        "name": "quality",
                        "status": "in_progress",
                        "conclusion": None,
                    }
                ],
            }
        if "/statuses?" in path or "/reviews?" in path:
            return []
        raise AssertionError("Unexpected provider read: " + path)

    def enqueue(self):
        body = self.fixture.proof()["body"]
        body["references"] = {"pull_request": 88, "head_sha": "a" * 40}
        self.fixture.ledger.receive(contract.signed(body, "test-key"))

    def test_old_event_head_rereads_current_pr_checks_and_reviews(self):
        self.enqueue()
        result = self.fixture.ledger.process_one(self.reader)
        self.assertEqual(result["state"], "processed")
        self.assertEqual(self.calls.count("/pulls/88"), 2)
        self.assertEqual(len(self.calls), 6)
        self.github.mutate.assert_not_called()
        self.assertFalse(self.fixture.ledger.status()["delivery_authority"])
        hint = {
            "provider": "github",
            "repository": "owner/repo",
            "repository_id": 123,
            "connection_id": "ghc_platform_app",
            "references": {"pull_request": 88, "head_sha": "a" * 40},
        }
        evidence = self.reader(hint)
        self.assertEqual(evidence["head"], "b" * 40)
        self.assertFalse(evidence["delivery_authority"])
        self.assertNotIn("green", evidence)
        self.assertEqual(evidence["counts"], {"checks": 1, "statuses": 0, "reviews": 0})

    def test_moving_pr_is_retried_without_processing_stale_evidence(self):
        self.enqueue()

        def read(path=""):
            result = self.read(path)
            if path == "/pulls/88" and self.calls.count("/pulls/88") == 2:
                result["head"]["sha"] = "d" * 40
            return result

        self.github.read.side_effect = read
        self.assertEqual(self.fixture.ledger.process_one(self.reader)["state"], "retry")
        self.assertEqual(self.fixture.ledger.status()["states"], {"retry": 1})

    def test_native_scope_and_bounded_pages_cannot_fall_back_to_personal_gh(self):
        self.github.config["broker_reads"] = "local_gh"
        with self.assertRaises(PolicyError):
            Reader(self.fixture.policy, self.github)
        self.github.config["broker_reads"] = "native_script"
        self.github.read.side_effect = None
        self.github.read.return_value = [{}] * 100
        with self.assertRaises(PolicyError):
            self.reader.pages("/pulls/88/reviews")
        self.assertEqual(self.github.read.call_count, 2)

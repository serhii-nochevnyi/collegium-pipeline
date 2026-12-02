import unittest
from unittest.mock import Mock, patch

import test_epics

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_final_pr import publish


class FinalEpicTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_epics.EpicTests()
        self.fixture.setUp()
        self.fixture.merged_all()
        self.fixture.until(lambda d: d["state"] == "ready_for_acceptance")
        self.engine, self.root = self.fixture.engine, self.fixture.root
        self.head = self.engine.load(self.root)["integration_head"]
        self.policy = {
            "epic_id": self.root,
            "repository": self.engine.config["repository"],
            "head": self.head,
            "source_branch": "main",
            "base_branch": "collegium/acceptance",
            "target_head": self.fixture.base,
            "allowed_paths": ["src/"],
            "native_broker": {},
            "create_target": True,
        }
        self.github = Mock()
        self.refs = {"main": self.head}
        self.github.ref.side_effect = self.refs.get
        self.github.scope.return_value = None
        self.github.read.side_effect = self.read
        self.github.pages.side_effect = self.pages
        self.runs = []
        self.pr = {"number": 99, "node_id": "PR_final", "url": "https://github.com/o/r/pull/99"}
        self.current_pr = None
        self.writes = []
        self.github.mutate.side_effect = self.mutate
        self.checks = [
            {
                "id": 1,
                "name": "test",
                "head_sha": self.head,
                "status": "completed",
                "conclusion": "success",
                "check_suite": {"id": 77},
            }
        ]

    def tearDown(self):
        self.fixture.tearDown()

    def mutate(self, operation, payload):
        self.writes.append((operation, payload))
        if operation == "branch":
            self.refs[payload["ref"].removeprefix("refs/heads/")] = payload["sha"]
        elif operation == "pr":
            self.current_pr = {
                **payload,
                **self.pr,
                "html_url": self.pr["url"],
                "state": "open",
                "mergeable": True,
                "head": {"sha": self.head, "ref": payload["head"], "repo": {"id": 123}},
                "base": {"sha": self.fixture.base, "ref": payload["base"], "repo": {"id": 123}},
            }
        return {}

    def read(self, path):
        if path == "/pulls/99":
            return self.current_pr
        return self.fixture.repo(self.root).read(path)

    def pages(self, path, key=None):
        if path.startswith("/pulls?"):
            return [self.current_pr] if self.current_pr else []
        if path.startswith("/actions/runs"):
            return self.runs
        if key == "check_runs":
            return self.checks
        return []

    def publish(self):
        from collegium_pipeline.broker import commit_evidence

        original = commit_evidence
        with (
            patch("collegium_pipeline.epic_final_pr.NativeGithubApp", return_value=self.github),
            patch(
                "collegium_pipeline.epic_final_pr.commit_evidence",
                side_effect=lambda g, h: (self.checks, []) if g is self.github else original(g, h),
            ),
        ):
            return publish(self.engine, self.root, self.policy)

    def test_final_pr_waits_for_its_own_ci_then_retains_exact_identity(self):
        a = self.publish()
        self.assertEqual(a["state"], "waiting_final_pr_ci")
        # A previous PR's suite on this head cannot satisfy final publication.
        self.runs = [
            {
                "head_sha": self.head,
                "event": "pull_request",
                "check_suite_id": 77,
                "pull_requests": [{"number": 12}],
            }
        ]
        self.assertEqual(self.publish()["state"], "waiting_final_pr_ci")
        self.runs[0]["pull_requests"] = [{"number": 99}]
        doc = self.engine.load(self.root)
        doc["reason"] = "Accepted target revision requires fresh combined quality"
        self.engine.save(self.root, doc)
        b = self.publish()
        self.assertEqual(b["state"], "ready_for_acceptance")
        self.assertFalse(b["delivered"])
        self.assertNotIn("reason", b)
        self.assertEqual(b["final_pr"]["pr"], self.pr)
        self.assertEqual(self.publish()["final_pr"], b["final_pr"])
        self.assertEqual(len(b["final_pr"]["changed_paths"]), 2)
        self.assertEqual(len(self.writes), 3)

    def test_generic_publication_accepts_actual_four_field_native_receipts(self):
        doc = self.engine.load(self.root)
        self.assertEqual(
            set(doc["review"]["revision"]), {"head", "base", "acceptance_digest", "config_digest"}
        )
        self.engine.config["epic_delivery"] = {"test": "exercise native receipt contract"}
        from collegium_pipeline.config import config_digest

        pin = config_digest(self.engine.config)
        self.engine.journal.connection.execute(
            "UPDATE runs SET config_digest=? WHERE id=?", (pin, self.root)
        )
        for stage in ("validation", "review"):
            doc[stage]["revision"]["config_digest"] = pin
        self.engine.save(self.root, doc)
        # Profile derivation is separately tested; this exercises publish with
        # receipts generated by actual NativeJobs in the common engine fixture.
        with (
            patch("collegium_pipeline.epic_profile.publication_policy", return_value=self.policy),
            patch("collegium_pipeline.jira_epics.read_graph", return_value=doc["graph"]),
        ):
            self.assertEqual(self.publish()["state"], "waiting_final_pr_ci")

    def test_native_manual_publication_requires_owned_probe_ci_and_never_checkpoints_ready_open(
        self,
    ):
        from collegium_pipeline.config import config_digest

        self.engine.config["epic_delivery"] = {"schema_version": "epic-delivery/v2"}
        pin = config_digest(self.engine.config)
        self.engine.journal.connection.execute(
            "UPDATE runs SET config_digest=? WHERE id=?", (pin, self.root)
        )
        doc = self.engine.load(self.root)
        for stage in ("validation", "review"):
            doc[stage]["revision"]["config_digest"] = pin
        doc["ci_probe"] = {"state": "open", "pr": {"number": 12, "node_id": "PR_probe"}}
        self.engine.save(self.root, doc)
        actions = self.engine.native_actions = Mock()
        actions.combined_evidence.return_value = ([], [])
        snapshots = []
        self.engine.journal.before_effect = lambda operation: snapshots.append(
            (self.engine.load(self.root)["state"], self.engine.load(self.root)["ci_probe"]["state"])
        )
        self.runs = [
            {
                "head_sha": self.head,
                "event": "pull_request",
                "check_suite_id": 77,
                "pull_requests": [{"number": 99}],
            }
        ]
        with (
            patch("collegium_pipeline.epic_profile.publication_policy", return_value=self.policy),
            patch("collegium_pipeline.jira_epics.read_graph", return_value=doc["graph"]),
        ):
            with self.assertRaisesRegex(PolicyError, "not currently green"):
                self.publish()  # Generic and final PR checks are green, owned graph suite absent.
            self.assertEqual(self.writes, [])
            actions.combined_evidence.assert_called_with(self.engine, self.head)
            actions.combined_evidence.return_value = (self.checks, [])
            result = self.publish()
        self.assertEqual(result["state"], "closing_integration_probe")
        self.assertEqual(result["final_pr"]["ci"]["state"], "green")
        self.assertNotIn(("ready_for_acceptance", "open"), snapshots)
        doc = self.engine.load(self.root)
        doc["ci_probe"]["state"] = "closed"
        doc["state"] = "ready_for_acceptance"
        self.engine.save(self.root, doc)
        writes = list(self.writes)
        actions.reset_mock()
        with (
            patch("collegium_pipeline.epic_profile.publication_policy", return_value=self.policy),
            patch("collegium_pipeline.jira_epics.read_graph", return_value=doc["graph"]),
        ):
            repeated = self.publish()
        self.assertEqual(repeated["state"], "ready_for_acceptance")
        self.assertEqual(repeated["final_pr"]["pr"], result["final_pr"]["pr"])
        self.assertEqual(self.writes, writes)
        actions.current_probe.assert_called_once_with(self.engine, self.head, allow_closed=True)
        actions.combined_evidence.assert_not_called()
        with (
            patch("collegium_pipeline.epic_profile.publication_policy", return_value=self.policy),
            patch("collegium_pipeline.jira_epics.read_graph", return_value=doc["graph"]),
        ):
            saved_runs, self.runs = self.runs, []
            self.assertEqual(self.publish()["state"], "waiting_final_pr_ci")
            self.runs = saved_runs
            self.assertEqual(self.publish()["state"], "ready_for_acceptance")
        self.assertEqual(self.writes, writes)

    def test_final_publication_refetches_configured_jira_acceptance(self):
        self.engine.config["epic"]["jira"] = {"cloud_id": "site"}
        # The fixture is already admitted; keep its frozen configuration consistent.
        from collegium_pipeline.config import config_digest

        self.engine.journal.connection.execute(
            "UPDATE runs SET config_digest=? WHERE id=?",
            (config_digest(self.engine.config), self.root),
        )
        with patch(
            "collegium_pipeline.jira_epics.read_graph", return_value={"changed": "requirements"}
        ) as read:
            with self.assertRaisesRegex(PolicyError, "Jira acceptance/dependencies changed"):
                self.publish()
        read.assert_called_once_with("100", self.engine.config)
        self.assertEqual(self.writes, [])

    def test_failed_child_review_or_unclaimed_diff_cannot_publish(self):
        doc = self.engine.load(self.root)
        doc["review"]["verdict"] = "fail"
        self.engine.save(self.root, doc)
        with self.assertRaises(PolicyError):
            self.publish()
        self.assertEqual(self.writes, [])

import contextlib
import copy
import io
import unittest

from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.external_review import accept
from collegium_pipeline.manual_delivery import drive


class ExternalReviewTests(unittest.TestCase):
    def setUp(self):
        from test_delivery import DeliveryTests

        self.f = f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.config.update(
            required_checks=["test", "pdf-review"],
            external_action_checks=["pdf-review"],
            repair_pr_mode="keep_ready",
        )
        f.run = f.journal.admit(
            Task("text", "review-handoff", "owner/repo", "Review handoff", "One PR"),
            config_digest(f.config),
        )
        f.github.ci = "success"
        original = f.github.pr_evidence
        self.gate = "failure"

        def evidence(number):
            pr, checks, _ = original(number)
            return (
                pr,
                checks,
                [{"context": "pdf-review", "id": 1, "sha": pr["head"]["sha"], "state": self.gate}],
            )

        f.github.pr_evidence = evidence
        with contextlib.redirect_stdout(io.StringIO()):
            self.blocked = drive(f.driver, f.journal, f.run, pause=lambda _: None)
        self.assertEqual(self.blocked["state"], "blocked")
        self.report = {
            "sources": {"expected": 1, "reported": 1, "degraded": []},
            "findings": [
                {
                    "id": "review-1",
                    "file": "src/app.py",
                    "title": "Use safer logging",
                    "body": "Preserve the structured context",
                    "fix": "Use the existing API",
                }
            ],
        }

    def call(self, **overrides):
        return accept(
            self.f.driver,
            self.f.run,
            **{
                "head": self.blocked["head"],
                "check": "pdf-review",
                "report": self.report,
                "accepted_ids": ["review-1"],
                **overrides,
            },
        )

    def test_selected_findings_use_same_pr_repair_and_repeat_is_idempotent(self):
        f = self.f
        f.now += 10000  # The owner can approve after the original start ended.
        self.assertTrue(self.call())
        self.assertFalse(self.call())
        doc = f.driver._load(f.run)
        self.assertEqual((doc["state"], doc["cycle"], doc["repairs"]), ("fixing", 1, 1))
        self.assertEqual(doc["feedback"]["findings"], self.report["findings"])
        self.gate = "success"
        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(f.driver, f.journal, f.run, pause=lambda _: None)
        self.assertEqual(result["state"], "ready_for_acceptance")
        self.assertEqual(result["pr"], self.blocked["pr"])
        self.assertEqual(result["cycle"], 1)
        self.assertEqual([op for op, _ in f.github.writes], ["branch", "commit", "pr", "commit"])
        self.assertEqual(result["quality"]["validation"]["revision"]["head"], result["head"])
        self.assertNotEqual(
            result["quality"]["validation"]["session_id"],
            result["quality"]["review"]["session_id"],
        )
        self.assertFalse(self.call())

    def test_stale_head_and_unapproved_path_do_not_admit_repairs(self):
        with self.assertRaises(PolicyError):
            self.call(head="f" * 40)
        report = copy.deepcopy(self.report)
        report["findings"][0]["file"] = "outside.py"
        with self.assertRaises(PolicyError):
            self.call(report=report)
        self.assertEqual(self.f.driver._load(self.f.run)["repairs"], 0)

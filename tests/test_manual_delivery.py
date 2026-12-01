import contextlib
import io
import unittest

from collegium_pipeline.manual_delivery import drive


class ManualDeliveryTests(unittest.TestCase):
    def test_one_call_drives_real_stages_repairs_and_green_without_merge(self):
        from test_delivery import DeliveryTests

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            result = drive(f.driver, f.journal, f.run, pause=lambda _: None)
        self.assertEqual(result["state"], "ready_for_acceptance")
        self.assertEqual(result["ci"]["state"], "green")
        self.assertEqual(result["cycle"], 1)
        self.assertEqual(result["quality"]["review"]["verdict"], "pass")
        self.assertFalse(result["delivered"])
        self.assertNotIn("merge", [op for op, _ in f.github.writes])
        writes = len(f.github.writes)
        with contextlib.redirect_stdout(io.StringIO()):
            repeated = drive(f.driver, f.journal, f.run, pause=lambda _: None)
        self.assertEqual(repeated["run_id"], result["run_id"])
        self.assertEqual(len(f.github.writes), writes)
        self.assertIn('"state": "waiting_ci"', out.getvalue())

    def test_paused_admission_is_not_dispatched(self):
        from test_delivery import DeliveryTests

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.journal.record(f.run, "manual_pause", {"paused": True})
        result = drive(f.driver, f.journal, f.run, pause=lambda _: self.fail("Must not poll"))
        self.assertTrue(result["paused"])
        self.assertEqual(f.github.writes, [])

    def test_explicit_draft_policy_stays_draft_through_repair_and_green(self):
        from test_delivery import DeliveryTests

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        from collegium_pipeline.config import config_digest
        from collegium_pipeline.domain import Task

        f.config.update(pr_draft=True, repair_pr_mode="keep_ready")
        f.run = f.journal.admit(
            Task("text", "draft-fixture", "owner/repo", "Draft fixture", "Implement a value"),
            config_digest(f.config),
        )
        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(f.driver, f.journal, f.run, pause=lambda _: None)
        self.assertEqual(result["state"], "ready_for_acceptance")
        self.assertEqual(result["cycle"], 1)
        self.assertTrue(f.github.pr["draft"])
        self.assertFalse(any(op in {"ready", "draft", "merge"} for op, _ in f.github.writes))

    def test_owner_budget_extension_preserves_admission_and_accepted_planner(self):
        from test_delivery import DeliveryTests

        from collegium_pipeline.config import config_digest
        from collegium_pipeline.domain import PolicyError, Task

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.config["max_total_tokens"] = 1
        original = config_digest(f.config)
        f.run = f.journal.admit(
            Task("text", "budget-fixture", "owner/repo", "Budget fixture", "Implement a value"),
            original,
        )
        with self.assertRaisesRegex(PolicyError, "token admission budget"):
            with contextlib.redirect_stdout(io.StringIO()):
                drive(f.driver, f.journal, f.run, pause=lambda _: None)
        f.journal.record(f.run, "manual_token_budget", {"max_total_tokens": 100000})
        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(f.driver, f.journal, f.run, pause=lambda _: None)
        self.assertEqual(result["state"], "ready_for_acceptance")
        self.assertEqual(f.journal.get(f.run)["config_digest"], original)
        self.assertEqual(
            len([k for k in f.driver._load(f.run)["used_jobs"] if ":planning:" in k]), 1
        )

    def test_empty_implementation_escalates_and_completes_without_replanning(self):
        import json

        from test_delivery import DeliveryTests

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.github.red_commits = 0

        def fail_empty(packet, observed):
            if packet["stage"] == "implementing":
                result = json.loads(observed["turn"]["answer"])
                result.update(
                    verdict="fail",
                    blocking_findings=["No implementation produced"],
                    payload={"changes": {}},
                )
                observed["turn"]["answer"] = json.dumps(result)

        f.http.mutate = fail_empty
        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(f.driver, f.journal, f.run, pause=lambda _: None)
        self.assertEqual(result["state"], "ready_for_acceptance")
        doc = f.driver._load(f.run)
        self.assertEqual(doc["repairs"], 1)
        self.assertEqual(len([k for k in doc["used_jobs"] if ":planning:" in k]), 1)
        self.assertEqual(len([k for k in doc["used_jobs"] if ":fixing:" in k]), 1)

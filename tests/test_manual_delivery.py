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

    def test_shutdown_waits_for_accounting_and_applies_late_cancel(self):
        from test_delivery import DeliveryTests

        from collegium_pipeline.ticket_cloud import status

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        settlements = []

        def finish(root):
            self.assertEqual(root, f.run)
            state = "held" if len(settlements) < 2 else "ready"
            settlements.append(state)
            return {"state": state, "configured": True}

        f.driver.workers.platform.finish_root = finish
        snapshots = []

        class Mailbox:
            cancelled = False

            def exchange(self, journal, root):
                current = status(journal, root, f.config)
                snapshots.append(current)
                if len(snapshots) == 1:
                    return "drain"
                if (
                    not self.cancelled
                    and (current.get("resources") or {}).get("state") == "ready"
                    and (current.get("shutdown") or {}).get("mode") == "drain"
                ):
                    self.cancelled = True
                    return "cancel"
                return None

        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(f.driver, f.journal, f.run, control=Mailbox(), pause=lambda _: None)
        self.assertEqual(settlements, ["held", "held", "ready", "ready"])
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(result["resources"]["state"], "ready")
        self.assertEqual(snapshots[-1]["state"], "cancelled")
        self.assertEqual(snapshots[-1]["resources"]["state"], "ready")
        self.assertEqual(
            [e["data"]["mode"] for e in f.journal.events(f.run) if e["kind"] == "manual_shutdown"],
            ["drain", "cancel"],
        )
        self.assertEqual(f.github.writes, [])
        self.assertFalse(result["agent_started"])

    def test_failed_delivery_waits_for_resource_reconciliation(self):
        from test_delivery import DeliveryTests

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.driver._save(f.run, {"state": "failed", "cycle": 0, "head": None})
        settlements = []

        def finish(root):
            self.assertEqual(root, f.run)
            state = "held" if not settlements else "ready"
            settlements.append(state)
            return {"state": state, "configured": True}

        f.driver.workers.platform.finish_root = finish
        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(f.driver, f.journal, f.run, pause=lambda _: None)
        self.assertEqual(settlements, ["held", "ready"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["resources"]["state"], "ready")
        self.assertEqual(f.github.writes, [])
        self.assertFalse(result["agent_started"])

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from collegium_pipeline.ci import inspect_ci
from collegium_pipeline.config import config_digest, load_config
from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.manual_delivery import drive

HEAD = "a" * 40


class ExternalCheckTests(unittest.TestCase):
    def test_build_repairs_and_external_actions_are_distinct(self):
        build = {
            "name": "build",
            "id": 1,
            "head_sha": HEAD,
            "status": "completed",
            "conclusion": "success",
        }
        review = {"context": "pdf-review", "id": 2, "sha": HEAD, "state": "failure"}
        for state in (None, "failure", "pending", "success"):
            statuses = [] if state is None else [{**review, "state": state}]
            result = inspect_ci(
                [build],
                statuses,
                head=HEAD,
                required=["build", "pdf-review"],
                external_action_checks=["pdf-review"],
            )
            self.assertEqual(
                result["state"],
                "green" if state == "success" else "blocked" if state == "failure" else "waiting",
            )
            self.assertEqual(result["failures"], [])
        result = inspect_ci(
            [{**build, "conclusion": "failure"}],
            [review],
            head=HEAD,
            required=["build", "pdf-review"],
            external_action_checks=["pdf-review"],
        )
        self.assertEqual(result["state"], "red")
        self.assertEqual([f["name"] for f in result["failures"]], ["build"])

    def test_repeated_manual_start_rechecks_original_pr_without_new_work(self):
        from test_delivery import DeliveryTests

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.config.update(
            required_checks=["test", "pdf-review"], external_action_checks=["pdf-review"]
        )
        f.run = f.journal.admit(
            Task("text", "external-gate", "owner/repo", "External gate", "One reviewed PR"),
            config_digest(f.config),
        )
        f.github.ci = "success"
        original = f.github.pr_evidence
        gate = {"state": "failure"}

        def evidence(number):
            pr, checks, _ = original(number)
            return (
                pr,
                checks,
                [{"context": "pdf-review", "id": 1, "sha": pr["head"]["sha"], **gate}],
            )

        f.github.pr_evidence = evidence
        with contextlib.redirect_stdout(io.StringIO()):
            blocked = drive(f.driver, f.journal, f.run, pause=lambda _: None)
        self.assertEqual(blocked["state"], "blocked")
        self.assertEqual(blocked["cycle"], 0)
        self.assertEqual(blocked["ci"]["external_actions"], ["pdf-review"])
        self.assertIn("pdf-review", blocked["reason"])
        writes, sessions = list(f.github.writes), len(f.http.sessions)
        gate["state"] = "success"
        with contextlib.redirect_stdout(io.StringIO()):
            accepted = drive(f.driver, f.journal, f.run, pause=lambda _: None)
        self.assertEqual(accepted["state"], "ready_for_acceptance")
        self.assertEqual(accepted["run_id"], blocked["run_id"])
        self.assertEqual(accepted["head"], blocked["head"])
        self.assertEqual(accepted["pr"], blocked["pr"])
        self.assertEqual(f.github.writes, writes)
        self.assertEqual(len(f.http.sessions), sessions)

    def test_one_start_waits_for_pending_external_review_then_accepts_without_repairs(self):
        from test_delivery import DeliveryTests

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.config.update(
            required_checks=["test", "service-review"], external_action_checks=["service-review"]
        )
        f.run = f.journal.admit(
            Task("text", "pending-gate", "owner/repo", "Pending gate", "One manual start"),
            config_digest(f.config),
        )
        f.github.ci = "success"
        original = f.github.pr_evidence
        observations = []

        def evidence(number):
            pr, checks, _ = original(number)
            state = "pending" if len(observations) < 2 else "success"
            observations.append(state)
            return (
                pr,
                checks,
                [
                    {
                        "context": "service-review",
                        "id": len(observations),
                        "sha": pr["head"]["sha"],
                        "state": state,
                    }
                ],
            )

        f.github.pr_evidence = evidence
        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(f.driver, f.journal, f.run, pause=lambda _: None)
        self.assertEqual(result["state"], "ready_for_acceptance")
        self.assertEqual(result["cycle"], 0)
        self.assertEqual(observations, ["pending", "pending", "success"])
        self.assertFalse(any(s["packet"]["stage"] == "fixing" for s in f.http.sessions.values()))

    def test_one_start_waits_for_explicit_external_approval_then_accepts(self):
        from test_delivery import DeliveryTests

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.config.update(
            required_checks=["test", "service-review"],
            external_action_checks=["service-review"],
            external_action_wait_seconds=600,
        )
        f.run = f.journal.admit(
            Task("text", "pending-gate", "owner/repo", "Pending gate", "One manual start"),
            config_digest(f.config),
        )
        f.github.ci = "success"
        original = f.github.pr_evidence
        observations = []

        def evidence(number):
            pr, checks, _ = original(number)
            state = "failure" if len(observations) < 2 else "success"
            observations.append(state)
            return (
                pr,
                checks,
                [
                    {
                        "context": "service-review",
                        "id": len(observations),
                        "sha": pr["head"]["sha"],
                        "state": state,
                    }
                ],
            )

        f.github.pr_evidence = evidence
        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(f.driver, f.journal, f.run, pause=lambda _: None)
        self.assertEqual(result["state"], "ready_for_acceptance")
        self.assertEqual(result["cycle"], 0)
        self.assertEqual(observations, ["failure", "failure", "success"])
        self.assertFalse(any(s["packet"]["stage"] == "fixing" for s in f.http.sessions.values()))

    def test_late_external_checks_can_resume_or_accept_findings_after_ci_deadline(self):
        from test_delivery import DeliveryTests

        from collegium_pipeline.external_review import accept

        for external_state, build_state, action in [
            (None, "success", "resume"),
            (None, "external_only", "resume"),
            ("pending", "success", "repair"),
            ("pending", "pending", "build_timeout"),
        ]:
            with self.subTest(external=external_state, build=build_state):
                f = DeliveryTests()
                f.setUp()
                try:
                    f.config.update(
                        required_checks=["service-review"]
                        if build_state == "external_only"
                        else ["test", "service-review"],
                        external_action_checks=["service-review"],
                        ci_timeout_seconds=1,
                        repair_pr_mode="keep_ready",
                    )
                    f.run = f.journal.admit(
                        Task("text", "late-gate", "owner/repo", "Late review", "Same PR"),
                        config_digest(f.config),
                    )
                    f.github.ci = "success"
                    original = f.github.pr_evidence
                    gate = {"state": external_state}

                    def evidence(number, original=original, gate=gate):
                        pr, checks, _ = original(number)
                        statuses = (
                            []
                            if gate["state"] is None
                            else [
                                {
                                    "context": "service-review",
                                    "id": 1,
                                    "sha": pr["head"]["sha"],
                                    "state": gate["state"],
                                }
                            ]
                        )
                        return pr, checks, statuses

                    f.github.pr_evidence = evidence
                    before = f.until("waiting_ci")
                    f.github.ci = "success" if build_state == "external_only" else build_state
                    f.now += 2
                    blocked = f.driver.step(f.run)
                    self.assertEqual(blocked["state"], "blocked")
                    if action == "build_timeout":
                        self.assertTrue(blocked["reason"].startswith("CI deadline exceeded"))
                        f.driver.retry_external_checks(f.run)
                        self.assertEqual(f.driver._load(f.run)["state"], "blocked")
                    elif action == "resume":
                        self.assertEqual(
                            blocked["feedback"]["external_actions"], ["service-review"]
                        )
                        writes, sessions = list(f.github.writes), len(f.http.sessions)
                        gate["state"] = "success"
                        with contextlib.redirect_stdout(io.StringIO()):
                            result = drive(f.driver, f.journal, f.run, pause=lambda _: None)
                        self.assertEqual(result["state"], "ready_for_acceptance")
                        self.assertEqual(result["pr"], before["pr"])
                        self.assertEqual(f.github.writes, writes)
                        self.assertEqual(len(f.http.sessions), sessions)
                    else:
                        report = {
                            "sources": {"expected": 1, "reported": 1, "degraded": []},
                            "findings": [
                                {
                                    "id": "late-1",
                                    "file": "src/app.py",
                                    "title": "Fix",
                                    "body": "Selected repair",
                                    "fix": "Use existing API",
                                }
                            ],
                        }
                        self.assertTrue(
                            accept(
                                f.driver,
                                f.run,
                                head=before["head"],
                                check="service-review",
                                report=report,
                                accepted_ids=["late-1"],
                            )
                        )
                        self.assertEqual(f.driver._load(f.run)["state"], "fixing")
                finally:
                    f.tearDown()

    def test_external_gate_policy_cannot_omit_acceptance_or_duplicate_checks(self):
        root = Path(__file__).resolve().parents[1]
        config = json.loads((root / "config/pilot.json").read_text())
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            path.write_text(
                json.dumps({**config, "external_action_checks": config["required_checks"]})
            )
            load_config(path)
            for value in ("pdf-review", ["unrequired"], config["required_checks"] * 2):
                path.write_text(json.dumps({**config, "external_action_checks": value}))
                with self.assertRaises(PolicyError):
                    load_config(path)

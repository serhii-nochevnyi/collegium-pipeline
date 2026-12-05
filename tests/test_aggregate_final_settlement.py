"""Final worker usage and native root close without a following worker launch."""

import contextlib
import io
import json
import unittest
from unittest.mock import Mock, PropertyMock, patch

import test_aggregate_job_settlement as base

from collegium_pipeline.domain import Task
from collegium_pipeline.manual_delivery import drive
from scripts.aggregate import bindings, state_file
from scripts.aggregate.ledger import Denied


class AggregateFinalSettlementTests(unittest.TestCase):
    fixture = base.AggregateJobSettlementTests.fixture
    permit = base.AggregateJobSettlementTests.permit
    setup_flow = base.AggregateJobSettlementTests.setup_flow
    finish = base.AggregateJobSettlementTests.finish
    worker = base.AggregateJobSettlementTests.worker
    jobs = base.AggregateJobSettlementTests.jobs

    def test_last_worker_settles_and_root_closes_with_one_rpc_per_tick(self):
        f, _, root, job, flow, posts, workers, native, launch, _ = self.worker()
        native["/session/" + launch["session_id"] + "/turns/" + launch["turn_id"]].update(
            status="completed", finished_at="2026-12-03T03:00:00Z"
        )
        for _ in range(12):
            before = len(posts)
            result = flow.finish_root(root, close=True)
            self.assertLessEqual(len(posts) - before, 1)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready")
        self.assertEqual(result["result"]["status"], "prepared")
        row = next(row for row in self.jobs(f) if row[2] == job)
        self.assertEqual((int(row[5]), row[6]), (15, 3))
        _, parts = state_file._frame(f.blob)
        roots = json.loads(parts["checkpoint"])["body"]["snapshot"]["authority_roots"]
        self.assertEqual(next(row[2] for row in roots if row[0] == root), 1)
        before = len(posts)
        self.assertEqual(flow.finish_root(root, close=True)["state"], "ready")
        self.assertEqual(len(posts), before)
        self.assertEqual(len(workers), 2)
        commands = [
            p["data"]["request"]["command"]["operation"]
            for p in posts
            if p["data"]["operation"] == "command"
        ]
        self.assertEqual(commands.count("usage"), 1)
        self.assertEqual(commands.count("close"), 1)

    def test_pending_settlement_reuses_current_writer_without_spending_a_generation(self):
        _, _, root, job, flow, posts, _, native, launch, _ = self.worker()
        native["/session/" + launch["session_id"] + "/turns/" + launch["turn_id"]].update(
            status="completed", finished_at="2026-12-03T03:00:00Z"
        )
        flow.finish_root(root)
        from scripts.aggregate.client_hold import pending

        held = pending(flow.client.journal, root)
        self.assertEqual(held["state"], 1)
        self.assertEqual(held["document"]["request"]["command"]["operation"], "usage")
        count = len(posts)
        successor = {**flow.client.writer, "run_id": "run_successor", "attempt_id": "att_successor"}
        with (
            patch.object(flow.client, "writer", successor),
            patch.object(flow, "_step", return_value={"state": "held"}) as step,
        ):
            self.assertEqual(flow.finish_root(root)["state"], "held")
            self.assertEqual(step.call_args.args[1], "settle:" + job)
            self.assertEqual(step.call_args.args[2]["origin"], successor)
        self.assertEqual(len(posts), count)

    def test_running_final_worker_retains_budget_and_never_closes(self):
        f, _, root, job, flow, posts, workers, _, _, _ = self.worker()
        before = len(posts)
        self.assertEqual(flow.finish_root(root)["state"], "held")
        self.assertEqual(flow.finish_root(root)["state"], "held")
        self.assertEqual(len(posts), before)
        self.assertEqual(next(row[6] for row in self.jobs(f) if row[2] == job), 2)
        self.assertEqual(len(workers), 2)

    def test_usage_flush_keeps_root_open_for_authorized_followup_work(self):
        f, journal, root, _, flow, posts, workers, native, launch, _ = self.worker()
        native["/session/" + launch["session_id"] + "/turns/" + launch["turn_id"]].update(
            status="completed", finished_at="2026-12-03T03:00:00Z"
        )
        for _ in range(8):
            result = flow.finish_root(root)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready")
        self.assertTrue(result["reservation_retained"])
        second = journal.admit(
            Task("text", root + ":1:implementing:0", "org/repo", "Next", "Implement"),
            journal.get(root)["config_digest"],
            purpose="delivery_worker",
        )
        self.assertEqual(self.finish(flow, root, second, posts)["state"], "ready")
        self.assertEqual(len(workers), 2)
        self.assertFalse(
            any(
                p["data"]["operation"] == "command"
                and p["data"]["request"]["command"]["operation"] == "close"
                for p in posts
            )
        )

    def test_flush_observes_and_acks_original_pending_reserve_without_new_admission(self):
        _, _, root, _, job, flow, posts = self.setup_flow()
        self.assertEqual(flow.ensure_job(root, job, "work")["state"], "held")
        for _ in range(6):
            before = len(posts)
            result = flow.finish_root(root)
            self.assertLessEqual(len(posts) - before, 1)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready")
        self.assertEqual(len(posts), 2)  # Original reserve plus its ACK only.

    def test_unsubmitted_reserve_phase_cannot_be_reported_ready(self):
        _, journal, root, _, job, flow, posts = self.setup_flow()
        with patch.object(bindings, "durable_tick", side_effect=Denied("fixture_checkpoint")):
            with self.assertRaisesRegex(Denied, "fixture_checkpoint"):
                flow.ensure_job(root, job, "work")
        self.assertEqual(posts, [])
        self.assertIsNone(
            journal.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='aggregate_client_requests'"
            ).fetchone()
        )
        first = flow.finish_root(root)
        self.assertEqual(first["state"], "held")
        for _ in range(8):
            result = flow.finish_root(root)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready", result)
        self.assertTrue(result["reservation_retained"])
        self.assertEqual(len(posts), 2)
        self.assertEqual(
            journal.connection.execute("SELECT state FROM aggregate_client_requests").fetchone()[0],
            2,
        )

    def test_reserve_preflight_failure_resumes_the_original_unsubmitted_request(self):
        _, journal, root, _, job, flow, posts = self.setup_flow()
        with patch(
            "scripts.aggregate.client_rpc.native_state.owner_checked",
            side_effect=RuntimeError("fixture preflight unavailable"),
        ):
            with self.assertRaisesRegex(Denied, "preflight_unavailable"):
                flow.ensure_job(root, job, "work")
            held = flow.finish_root(root)
            self.assertEqual(held["state"], "held")
            self.assertEqual(held["reason"], "aggregate_rpc_preflight_unavailable")
        old_writer = flow.client.writer
        successor = {**old_writer, "run_id": "run_successor", "attempt_id": "att_successor"}
        with (
            patch.object(flow.client, "writer", successor),
            patch.object(flow, "_step", return_value={"state": "held"}) as step,
        ):
            flow.finish_root(root)
            self.assertEqual(step.call_args.args[2]["origin"], successor)
        row = journal.connection.execute(
            "SELECT request_id,state FROM aggregate_client_requests"
        ).fetchone()
        self.assertEqual(row[1], 0)
        self.assertEqual(posts, [])
        for _ in range(8):
            result = flow.finish_root(root)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready", result)
        self.assertEqual(
            tuple(
                journal.connection.execute(
                    "SELECT request_id,state FROM aggregate_client_requests"
                ).fetchone()
            ),
            (row[0], 2),
        )
        self.assertEqual(len(posts), 2)

    def test_usage_only_flush_does_not_submit_staged_irreversible_close(self):
        _, _, root, _, _, flow, posts = self.setup_flow()
        with patch.object(bindings, "durable_tick", side_effect=Denied("fixture_checkpoint")):
            with self.assertRaisesRegex(Denied, "fixture_checkpoint"):
                flow._step(root, "finish-root", flow._command("close", root=root))
        self.assertEqual(flow.finish_root(root)["reason"], "explicit_close_authorization_required")
        self.assertEqual(posts, [])


class ManualFinalResourcesTests(unittest.TestCase):
    def fixture(self):
        from test_delivery import DeliveryTests

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        with contextlib.redirect_stdout(io.StringIO()):
            drive(f.driver, f.journal, f.run, pause=lambda _: None)
        return f

    def test_new_admission_invalidates_previous_ready_accounting_status(self):
        from collegium_pipeline.ticket_cloud import resource_frontier, status

        f = self.fixture()
        f.journal.record(
            f.run,
            "resource_settlement",
            {
                "state": "ready",
                "root_closed": False,
                "through_sequence": resource_frontier(f.journal, f.run),
            },
        )
        self.assertEqual(status(f.journal, f.run, f.config)["resources"]["state"], "ready")
        f.journal.record(f.run, "aggregate_admission_step", {"key": "prepare:followup"})
        self.assertEqual(status(f.journal, f.run, f.config)["resources"]["state"], "held")

    def test_terminal_aggregate_replay_checks_mailbox_before_settlement(self):
        f = self.fixture()
        control = Mock()
        control.exchange.side_effect = RuntimeError("mailbox_first")
        with (
            patch.object(
                type(f.driver.workers),
                "resource_accounting_enabled",
                new_callable=PropertyMock,
                return_value=True,
            ),
            patch.object(f.driver.workers, "flush_resources") as flush,
            self.assertRaisesRegex(RuntimeError, "mailbox_first"),
        ):
            drive(f.driver, f.journal, f.run, control=control, pause=lambda _: None)
        flush.assert_not_called()

    def test_one_manual_start_keeps_polling_final_resources_without_redelivery(self):
        from test_delivery import DeliveryTests

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        with patch.object(f.driver.workers, "flush_resources", create=True) as flush:
            flush.side_effect = [{"state": "held"}, {"state": "held"}, {"state": "ready"}]
            with contextlib.redirect_stdout(io.StringIO()):
                result = drive(f.driver, f.journal, f.run, pause=lambda _: None)
            self.assertEqual(result["state"], "ready_for_acceptance")
            self.assertEqual(flush.call_count, 3)
            writes = len(f.github.writes)
            flush.side_effect = None
            flush.return_value = {"state": "ready"}
            with contextlib.redirect_stdout(io.StringIO()):
                repeated = drive(f.driver, f.journal, f.run, pause=lambda _: None)
            self.assertEqual(repeated["run_id"], f.run)
            self.assertEqual(len(f.github.writes), writes)
            self.assertEqual(repeated["resources"]["state"], "ready")

    def test_legacy_terminal_replay_needs_no_new_checkpoint(self):
        from test_delivery import DeliveryTests

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        with contextlib.redirect_stdout(io.StringIO()):
            drive(f.driver, f.journal, f.run, pause=lambda _: None)
        with patch.object(f.journal, "checkpoint", side_effect=AssertionError("legacy replay")):
            with contextlib.redirect_stdout(io.StringIO()):
                result = drive(f.driver, f.journal, f.run, pause=lambda _: None)
        self.assertEqual(result["state"], "ready_for_acceptance")

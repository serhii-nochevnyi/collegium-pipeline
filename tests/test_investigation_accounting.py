"""Read-only investigation uses the same authenticated native worker route."""

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_aggregate_controller as controller_fx
import test_aggregate_job_settlement as settlement_fx
from test_aggregate_bindings import NATIVE

from collegium_pipeline.artifacts import Artifacts
from collegium_pipeline.delivery_workers import require_aggregate_route
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.investigation_cloud import (
    flush_accounting as flush,
)
from collegium_pipeline.investigation_cloud import (
    require_accounting_settled as require_settled,
)
from collegium_pipeline.investigation_workers import InvestigationJobs
from scripts.aggregate import controller
from scripts.aggregate.ledger import Denied


class InvestigationAccountingTests(unittest.TestCase):
    fixture = controller_fx.AggregateControllerTests.fixture

    def test_exact_investigation_pool_attaches_but_subclasses_and_unrouted_jobs_cannot(self):
        folder, config, journal, _, http, env, _ = self.fixture()
        config = copy.deepcopy(config)
        config["broker_enabled"] = False
        config["aggregate_admission"]["budgets"]["investigation"] = copy.deepcopy(
            config["aggregate_admission"]["budgets"]["delivery"]
        )
        context = controller.configure(config, journal, env, http, NATIVE)
        pool = InvestigationJobs(config, journal, http, Artifacts(folder / "investigation"))
        with self.assertRaisesRegex(PolicyError, "verified native pool route"):
            require_aggregate_route(config, journal, pool)
        native_checks = http.request.call_count
        route = context.initialize(pool)
        self.assertIs(route.admissions, context.flow)
        require_aggregate_route(config, journal, pool)
        self.assertIs(context.initialize(pool), route)

        class OtherPool(InvestigationJobs):
            pass

        with self.assertRaisesRegex(Denied, "requires_native_job_pool"):
            context.initialize(OtherPool(config, journal, http, pool.artifacts))
        self.assertEqual(http.request.call_count, native_checks)

    def test_terminal_ack_is_required_before_human_decision(self):
        engine = SimpleNamespace(config={"aggregate_admission": {}})
        with patch(
            "collegium_pipeline.ticket_cloud.resource_status",
            return_value={"state": "held", "root_closed": False},
        ):
            engine.journal = Mock()
            with self.assertRaisesRegex(PolicyError, "original terminal ACKs"):
                require_settled(engine, "root")
        with patch(
            "collegium_pipeline.ticket_cloud.resource_status",
            return_value={"state": "ready", "root_closed": True},
        ):
            require_settled(engine, "root")

    def test_nonaggregate_flow_does_not_acquire_an_authority_or_close_resources(self):
        _, config, journal, root, _, _, _ = self.fixture()
        engine = SimpleNamespace(config={}, journal=journal, jobs=Mock(), load=Mock())
        engine.jobs.resource_accounting_enabled = False
        engine.jobs.flush_resources.return_value = {"state": "ready", "configured": False}
        self.assertFalse(flush(engine, root)["configured"])
        engine.jobs.platform.admissions.finish_root.assert_not_called()
        engine.load.assert_not_called()


class InvestigationFinalAccountingTests(unittest.TestCase):
    fixture = settlement_fx.AggregateJobSettlementTests.fixture
    permit = settlement_fx.AggregateJobSettlementTests.permit
    setup_flow = settlement_fx.AggregateJobSettlementTests.setup_flow
    finish = settlement_fx.AggregateJobSettlementTests.finish
    worker = settlement_fx.AggregateJobSettlementTests.worker

    def test_terminal_pool_closes_only_after_actual_usage_and_close_acks(self):
        import contextlib
        import io
        import tempfile
        from pathlib import Path

        from scripts.aggregate.pool_route import attach

        f, journal, root, _, flow, posts, workers, native, launch, _ = self.worker()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pool = InvestigationJobs(
            {"server": f.http.origin, "repository": "org/repo"}, journal, f.http, Artifacts(folder)
        )
        attach(pool, flow)
        engine = SimpleNamespace(config=pool.config, journal=journal, jobs=pool)
        engine.load = lambda _: {"state": "ready_for_decision"}
        with contextlib.redirect_stdout(io.StringIO()):
            held = flush(engine, root)
        self.assertEqual(held["state"], "held")
        native["/session/" + launch["session_id"] + "/turns/" + launch["turn_id"]].update(
            status="completed", finished_at="2026-12-03T03:00:00Z"
        )
        from scripts.aggregate import bindings

        checkpoint = bindings.durable_tick

        class ProcessLoss(BaseException):
            pass

        def cut_before_close(journal, owner, identity):
            if journal.connection.execute(
                "SELECT 1 FROM aggregate_admission_steps WHERE root=? AND key='finish-root'",
                (owner,),
            ).fetchone():
                raise ProcessLoss()
            return checkpoint(journal, owner, identity)

        with patch.object(bindings, "durable_tick", cut_before_close):
            for _ in range(16):
                try:
                    with contextlib.redirect_stdout(io.StringIO()):
                        flush(engine, root)
                except ProcessLoss:
                    break
            else:
                self.fail("Did not reach original close phase before submit")
        for _ in range(16):
            with contextlib.redirect_stdout(io.StringIO()):
                result = flush(engine, root)
            if result.get("root_closed"):
                break
        self.assertTrue(result.get("root_closed"), result)
        before = len(posts)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(flush(engine, root)["root_closed"])
        self.assertEqual(len(posts), before)
        self.assertEqual(len(workers), 2)
        commands = [
            p["data"]["request"]["command"]["operation"]
            for p in posts
            if p["data"]["operation"] == "command"
        ]
        self.assertEqual(commands.count("usage"), 1)
        self.assertEqual(commands.count("close"), 1)

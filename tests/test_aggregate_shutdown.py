"""Mailbox shutdown before the first admission cannot reserve work to settle it."""

import tempfile
import unittest
from pathlib import Path

import test_aggregate_broker_write as broker_fx

from collegium_pipeline.artifacts import Artifacts
from collegium_pipeline.config import config_digest
from collegium_pipeline.delivery import Delivery
from collegium_pipeline.delivery_workers import NativeJobs
from collegium_pipeline.domain import Task
from collegium_pipeline.manual_delivery import drive
from collegium_pipeline.native_broker import NativeGithubApp
from scripts.aggregate.ledger import Denied


class AggregateShutdownTests(unittest.TestCase):
    fixture = broker_fx.AggregateBrokerWriteTests.fixture
    permit = broker_fx.AggregateBrokerWriteTests.permit
    setup_flow = broker_fx.AggregateBrokerWriteTests.setup_flow
    setup_broker = broker_fx.AggregateBrokerWriteTests.setup_broker

    def test_cancel_and_drain_before_first_dispatch_finish_without_registration(self):
        f, journal, _, _, posts, native, broker, context = self.setup_broker()
        for mode in ("cancel", "drain"):
            with self.subTest(mode=mode):
                root = journal.admit(
                    Task("text", "unused-" + mode, "org/repo", "Unused", "No dispatch"),
                    config_digest(broker.config),
                )
                folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
                pool = NativeJobs(broker.config, journal, f.http, Artifacts(folder))
                route = context.initialize(pool)
                driver = Delivery(
                    broker.config,
                    journal,
                    NativeGithubApp(broker.config, f.http, journal, root),
                    f.http,
                    folder,
                    workers=pool,
                )

                class Mailbox:
                    calls = 0

                    def __init__(self, mode):
                        self.mode = mode

                    def exchange(self, *args):
                        self.calls += 1
                        return self.mode if self.calls == 1 else None

                before = len(posts)
                result = drive(driver, journal, root, control=Mailbox(mode), pause=lambda _: None)
                self.assertIn(result["state"], {"cancelled", "drained"})
                self.assertEqual(
                    route.finish_root(root),
                    {"state": "ready", "configured": True, "reason": "shutdown_without_admission"},
                )
                self.assertIsNone(
                    journal.connection.execute(
                        "SELECT 1 FROM aggregate_admission_roots WHERE root=?", (root,)
                    ).fetchone()
                )
                self.assertEqual(len(posts), before)
                self.assertEqual(native.mutations, 0)
                # Missing registration is not permission to hide an uncertain launch.
                journal.record(root, "dispatch_intent", {"intent": "uncertain-original"})
                with self.assertRaises(Denied):
                    route.finish_root(root)
                self.assertEqual(len(posts), before)

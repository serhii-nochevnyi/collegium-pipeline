"""Original signed integration observations; actual local Git and SDK fixtures."""

import copy
import json
import unittest
from unittest.mock import patch

import test_aggregate_namespace_child as child_fx

from collegium_pipeline.aggregate_recovery import _read_helper_tails
from collegium_pipeline.aggregate_recovery_reads import integration, read_request
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.native_broker import encode_request


class IntegrationReadTests(unittest.TestCase):
    fixture = child_fx.NamespaceChildTests.fixture
    permit = child_fx.NamespaceChildTests.permit
    setup_flow = child_fx.NamespaceChildTests.setup_flow
    scenario = child_fx.NamespaceChildTests.scenario
    finish = child_fx.NamespaceChildTests.finish

    def test_completed_integration_rejects_a_contradictory_cached_result(self):
        self.check_completed_integration()

    def test_completed_integration_bounds_its_own_attempt_in_a_long_history(self):
        self.check_completed_integration(history=True)

    def check_completed_integration(self, *, history=False):
        from collegium_pipeline.aggregate_recovery import _completed_broker_observations
        from collegium_pipeline.epic_integration import Actions
        from collegium_pipeline.store import Journal

        original = Actions.perform

        def perform(actions, core, **kwargs):
            if history:
                for _ in range(101):
                    self.assertIsNone(actions.observe(core))
            return original(actions, core, **kwargs)

        with patch.object(Actions, "perform", perform):
            self.scenario(bootstrap=True, write_slots=4, write_capacity=8)
        journal = self.case.journal
        arguments = (
            self.case.f.gateway,
            self.case.f.registry,
            self.case.f.store.key,
            self.engine.artifacts,
        )
        before = tuple(journal.connection.iterdump())
        effects = copy.deepcopy(self.case.f.gateway.effects)
        jobs = len(self.case.f.gateway.rows)
        observed = _completed_broker_observations(self.engine.config, journal, *arguments)
        self.assertTrue(observed)
        isolated = Journal(":memory:")
        self.addCleanup(isolated.close)
        journal.connection.backup(isolated.connection)
        events = [
            e
            for e in journal.events(self.case.root)
            if e["kind"] == "broker_done" and e["data"]["key"].startswith("integration:")
        ]
        self.assertEqual(len(events), 1)
        original = events[0]
        for alteration in ({"sha": "f" * 40}, {"already_observed": False}):
            with self.subTest(alteration=alteration):
                changed = copy.deepcopy(original["data"])
                changed["result"].update(alteration)
                isolated.connection.execute(
                    "UPDATE events SET data=? WHERE sequence=?",
                    (json.dumps(changed), original["sequence"]),
                )
                with self.assertRaisesRegex(PolicyError, "completed integration result differs"):
                    _completed_broker_observations(self.engine.config, isolated, *arguments)
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(self.case.f.gateway.effects, effects)
        self.assertEqual(len(self.case.f.gateway.rows), jobs)

    def test_existing_integration_observation_is_verified_without_another_helper(self):
        self.scenario(bootstrap=True, write_slots=4, write_capacity=8)
        root, journal = self.case.root, self.case.journal
        core = next(
            e["data"]["core"]
            for e in journal.events(root)
            if e["kind"] == "epic_integration_prepared"
        )
        sequence = journal.connection.execute("SELECT MAX(sequence) FROM events").fetchone()[0]
        observed = self.integration.observe(core)
        self.assertEqual(observed["sha"], self.git.seed)
        before = tuple(journal.connection.iterdump())
        effects = copy.deepcopy(self.case.f.gateway.effects)
        jobs = len(self.case.f.gateway.rows)
        for _ in range(2):
            helpers, contexts = _read_helper_tails(
                self.engine.config,
                journal,
                self.case.f.gateway,
                self.case.f.registry,
                sequence,
                self.case.f.store.key,
                self.engine.artifacts,
            )
            self.assertEqual(len(helpers), 1)
            self.assertEqual(contexts, {})
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(self.case.f.gateway.effects, effects)
        self.assertEqual(len(self.case.f.gateway.rows), jobs)
        item = next(
            e["data"]
            for e in journal.events(root)
            if e["kind"] == "broker_rpc_started" and e["sequence"] > sequence
        )
        self.assertIsNone(
            integration(
                self.engine.config,
                journal,
                self.case.f.gateway,
                root,
                item,
                0,
                self.case.f.store.key,
                self.engine.artifacts,
            )
        )


class ReadWireTests(unittest.TestCase):
    def test_existing_encoder_preserves_read_digest_and_mutations_are_refused(self):
        request = {
            "method": "GET",
            "path": "/repos/owner/repo/epic-namespace/observe",
            "payload": {"large_signed_data": "a" * 80000},
        }
        wire = encode_request(request, compress=True)
        self.assertEqual(wire["encoding"], "zlib-base64")
        self.assertEqual(read_request(wire), request)
        with self.assertRaisesRegex(PolicyError, "cannot authorize a mutation"):
            read_request({**request, "method": "NS_ACTION"})

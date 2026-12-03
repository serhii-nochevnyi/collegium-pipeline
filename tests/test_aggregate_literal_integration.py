"""Literal signed request contracts only; physical/native acceptance is separate."""

import copy
import time
import unittest
from types import SimpleNamespace

import test_epic_integration

from scripts.aggregate import broker_http
from scripts.aggregate.ledger import Denied


class LiteralIntegrationContractTests(unittest.TestCase):
    def setUp(self):
        self.f = test_epic_integration.NativeIntegrationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.actions = self.f.actions
        self.actions.artifacts = self.f.engine.artifacts
        action = self.actions.prepare_bootstrap(self.f.engine)
        core = self.actions.core(action)
        self.operation = {
            "kind": "broker",
            "run_id": self.f.root,
            "key": "integration:" + core["action_id"],
            "operation": "epic_integration",
            "payload": core,
        }
        now = int(time.time())
        self.actions.write_authority = {
            "native_identity": self.f.identity,
            "issued_at": now,
            "expires_at": now + 3600,
        }
        self.journal = self.f.fixture.f.journal
        self.context = SimpleNamespace(
            config=self.f.config,
            client=SimpleNamespace(journal=self.journal, native=self.f.identity),
        )

    def test_literal_original_signed_request_restores_without_new_witness(self):
        request = broker_http.prepare_integration_witness(
            self.context, self.operation, self.actions
        )
        self.assertEqual(request["method"], "EPIC_ACTION")
        self.assertTrue(request["path"].endswith("/epic-integration"))
        self.assertEqual(request["payload"]["body"]["graph"], self.actions.document()["graph"])
        self.assertEqual(request["payload"]["body"]["native_identity"], self.f.identity)
        before = copy.deepcopy(self.journal.events(self.f.root))
        self.actions.identity = {**self.f.identity, "attempt_id": "att_recovery"}
        for _ in range(2):
            restored = broker_http.integration_request(
                self.f.config, self.journal, self.operation, self.actions
            )
            self.assertEqual(restored, request)
        self.assertEqual(self.journal.events(self.f.root), before)
        with self.assertRaises(Denied):
            broker_http.integration_request(
                self.f.config,
                self.journal,
                self.operation,
                self.actions,
                native=self.actions.identity,
            )

    def _retry_attempt(self):
        identity = broker_http.consumption._broker_identity(self.operation)
        self.journal.record(
            self.f.root,
            "broker_intent",
            {
                "key": self.operation["key"],
                "identity": identity,
                "operation": self.operation["operation"],
            },
        )
        intent = self.journal.events(self.f.root)[-1]["sequence"]
        self.journal.record(
            self.f.root,
            "broker_not_started",
            {
                "key": self.operation["key"],
                "identity": identity,
                "intent_sequence": intent,
                "descriptor_digest": broker_http.consumption.digest(self.operation),
            },
        )
        self.actions.identity = {**self.f.identity, "attempt_id": "att_retry"}
        self.actions.write_authority = {
            **self.actions.write_authority,
            "native_identity": self.actions.identity,
        }
        self.context.client.native = self.actions.identity

    def test_proven_unsubmitted_retry_appends_authenticated_witness_chain(self):
        original = broker_http.prepare_integration_witness(
            self.context, self.operation, self.actions
        )
        self._retry_attempt()
        renewed = broker_http.prepare_integration_witness(
            self.context, self.operation, self.actions
        )
        self.assertNotEqual(original, renewed)
        self.assertEqual(renewed["payload"]["body"]["native_identity"], self.actions.identity)
        before = copy.deepcopy(self.journal.events(self.f.root))
        self.assertEqual(
            broker_http.integration_witness(
                self.f.config,
                self.journal,
                self.operation,
                self.actions.key,
                self.actions.artifacts,
            ),
            renewed,
        )
        self.assertEqual(
            broker_http.prepare_integration_witness(self.context, self.operation, self.actions),
            renewed,
        )
        self.assertEqual(before, self.journal.events(self.f.root))

    def test_original_submission_prevents_witness_renewal(self):
        original = broker_http.prepare_integration_witness(
            self.context, self.operation, self.actions
        )
        self._retry_attempt()
        self.journal.record(
            self.f.root,
            "broker_rpc_intent",
            {
                "key": broker_http.consumption.digest(original),
            },
        )
        before = copy.deepcopy(self.journal.events(self.f.root))
        with self.assertRaisesRegex(ValueError, "original submission"):
            broker_http.prepare_integration_witness(self.context, self.operation, self.actions)
        self.assertEqual(before, self.journal.events(self.f.root))

    def test_literal_membership_refuses_changed_child_owner_before_witness(self):
        doc = self.actions.document()
        key = next(iter(doc["nodes"]))
        self.journal.connection.execute(
            "UPDATE epic_nodes SET ticket_key=? WHERE epic_id=? AND ticket_key=?",
            ("foreign-key", self.f.root, key),
        )
        before = copy.deepcopy(self.journal.events(self.f.root))
        with self.assertRaisesRegex(Denied, "child_owner"):
            broker_http.prepare_integration_witness(self.context, self.operation, self.actions)
        self.assertEqual(self.journal.events(self.f.root), before)

    def test_literal_profile_cannot_borrow_derived_origin(self):
        self.journal.connection.execute(
            "CREATE TABLE epic_profile_origins(run_id TEXT PRIMARY KEY,document TEXT)"
        )
        self.journal.connection.execute(
            "INSERT INTO epic_profile_origins VALUES(?,?)", (self.f.root, "{}")
        )
        with self.assertRaisesRegex(Denied, "derived_origin"):
            broker_http.prepare_integration_witness(self.context, self.operation, self.actions)

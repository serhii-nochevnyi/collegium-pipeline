"""Namespace refusal retirement with fixture native outcomes, real SDK and source guard."""

import copy
import json
import os
import unittest
from unittest.mock import patch

import test_aggregate_integration as integration_fx
import test_namespace_client as namespace_fx

from collegium_pipeline.epic_integration import reconcile
from collegium_pipeline.transport import RemoteError
from scripts.aggregate import consumption, state_file, writes
from scripts.aggregate.ledger import Denied


class NamespaceRetirementTests(unittest.TestCase):
    def test_namespace_refusal_recovers_purely_retires_once_and_closes(self):
        self.scenario()

    def test_queued_refusal_recovers_without_started_checkpoint_or_second_post(self):
        self.scenario(queued=True)

    def scenario(self, *, queued=False):
        f = integration_fx.IntegrationTests()
        self.addCleanup(f.doCleanups)
        original = namespace_fx.broker.handle
        receipts = {}
        if queued:
            request_original = namespace_fx.Gateway.request

            def queued_request(gateway, method, path, payload=None):
                if method == "GET" and path == receipts.get("path", "") + "/runs?limit=100":
                    if not receipts.get("interrupted"):
                        receipts["interrupted"] = True
                        raise RemoteError(
                            "fixture interrupted after queue checkpoint", unknown_outcome=True
                        )
                    return {"runs": [{"id": receipts["run"], "item_id": receipts["item"]}]}, {}
                response = request_original(gateway, method, path, payload)
                if (
                    method == "POST"
                    and path.endswith("/run")
                    and namespace_fx.broker.native.decode_request(payload["data"]).get("method")
                    == "NS_ACTION"
                ):
                    rid = response[0]["run"]["id"]
                    item = "itm_1796253264547000001_abcdefabcdef"
                    row = gateway.rows[rid]
                    row["item_id"], row["item"]["id"] = item, item
                    receipts.update(path=path[:-4], run=rid, item=item)
                    return {"run": None, "item": {"id": item}}, {}
                return response

            self.enterContext(patch.object(namespace_fx.Gateway, "request", queued_request))

        def refused(policy, request, *args, **kwargs):
            if request["method"] == "NS_ACTION":
                return 400, {"code": "broker_pre_effect_refused", "effect_not_started": True}
            return original(policy, request, *args, **kwargs)

        with patch.object(namespace_fx.broker, "handle", side_effect=refused):
            expected = "queue observation unavailable" if queued else "Native GitHub HTTP 400"
            with self.assertRaisesRegex(RemoteError, expected):
                f.scenario(bootstrap=True)
        journal, root, flow = f.case.journal, f.case.root, f.context.flow
        operation = [
            e["data"]["operation"]
            for e in journal.events(root)
            if e["kind"] == "effect_attempt"
            and e["data"]["operation"].get("operation") == "epic_integration"
        ][-1]
        if queued:
            history = journal.events(root)
            queue = [e for e in history if e["kind"] == "broker_rpc_queued"][-1]
            self.assertTrue(queue["data"]["causal_receipt"])
            self.assertEqual(queue["data"]["item_id"], receipts["item"])
            self.assertFalse(
                any(
                    e["kind"] == "broker_rpc_started" and e["data"]["key"] == queue["data"]["key"]
                    for e in history
                )
            )
        identity = writes.identity(root, operation)
        submit = writes.documents(flow, root)["write-submit:" + identity]
        before, effects = copy.deepcopy(journal.events(root)), len(f.case.f.gateway.effects)
        journal.aggregate_native_controller = None
        for _ in range(2):
            with patch.dict(os.environ, {}, clear=True):
                result = reconcile(
                    f.engine.config,
                    journal,
                    f.case.f.gateway,
                    operation,
                    control_key=f.case.f.store.key,
                    artifacts=f.engine.artifacts,
                )
            self.assertTrue(result["not_started"])
        self.assertEqual(journal.events(root), before)
        self.assertEqual(len(f.case.f.gateway.effects), effects)
        journal.aggregate_native_controller = f.context
        for _ in range(16):
            result = writes.flush(flow, root)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready", result)
        retired = writes.retirement(journal.connection, root, identity)
        self.assertEqual(retired["descriptor"], operation)
        self.assertEqual(len(f.case.f.gateway.effects), effects)
        before = copy.deepcopy(journal.events(root))
        self.assertEqual(writes.flush(flow, root)["state"], "ready")
        self.assertEqual(journal.events(root), before)
        with self.assertRaisesRegex(Denied, "permanently_retired"):
            consumption.consume(
                flow.client, root, submit["request_digest"], operation, f.case.f.gateway
            )
        with self.assertRaisesRegex(Denied, "permanently_retired"):
            f.context.prepare_broker(operation, integration_actions=f.integration)
        for _ in range(16):
            result = flow.finish_root(root, close=True)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready", result)
        _, parts = state_file._frame(f.authority.blob)
        snapshot = json.loads(parts["checkpoint"])["body"]["snapshot"]
        self.assertEqual(next(row[2] for row in snapshot["authority_roots"] if row[0] == root), 1)
        action = writes.origin.budget_action(flow.client.policy["epoch"], root, identity)
        self.assertEqual(
            next(row[3] for row in snapshot["authority_effects"] if row[2] == action), 4
        )
        self.assertEqual(len(f.case.f.gateway.effects), effects)

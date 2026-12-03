"""One-post source RPC, queued ACK and lost-response readback; native API fixtures."""

import copy
import unittest
from unittest.mock import patch

import test_aggregate_ack as ack_fx
import test_aggregate_client_hold as source_fx
import test_aggregate_native_reply as native_fx
from test_aggregate_custody import KEY

from scripts.aggregate import bindings, client_hold, client_rpc, sources, state_file
from scripts.aggregate.ledger import Denied, digest
from scripts.aggregate.transport import RemoteError


class AggregateClientRpcTests(unittest.TestCase):
    fixture = native_fx.AggregateNativeReplyTests.fixture

    def source(self):
        f = self.fixture()
        _, journal, root, _, op, _, _, p, _ = source_fx.AggregateClientHoldTests.fixture(self)
        f.policy = p
        f.binding.update(epoch=p["epoch"], policy_digest=digest(p))
        held = client_hold.Holds(
            journal, f.binding, p, f.binding["authority"]["project_id"], op["origin"]
        )
        wanted = held.begin(root, op)["request_digest"]
        f.request = client_hold.pending(journal, root)["document"]["request"]
        f.run["item"]["event"]["data"]["request"] = f.request
        f.original = copy.deepcopy(f.run)
        f.blob = state_file.prepare(
            None,
            p,
            {k: f.writer[k] for k in ("project_id", "automation_id")},
            f.writer,
            KEY,
            op,
            request=f.request,
        )
        self.enterContext(patch.object(client_rpc, "JsonHttp", return_value=f.http))
        return f, journal, root, held, wanted

    def post(self, f, journal, root, *, error=None):
        old_get = f.http.request.side_effect
        calls = []

        def request(method, path, payload=None):
            if method == "GET":
                return old_get(method, path)
            self.assertEqual(
                (method, path),
                ("POST", "/api/automations/" + f.binding["authority"]["automation_id"] + "/run"),
            )
            self.assertEqual(
                journal.durable_checkpoint["operation"], {"kind": "tick", "run_id": root}
            )
            calls.append(copy.deepcopy(payload))
            if error is not None:
                raise error
            data = payload["data"]
            if data["operation"] == "command":
                self.assertEqual(data["request"], f.request)
                return {
                    "item": {"id": f.run["item_id"], "status": "consumed"},
                    "run": {
                        "id": f.run["id"],
                        "automation_id": f.run["automation_id"],
                        "item_id": f.run["item_id"],
                    },
                }, {}
            self.assertEqual(data["operation"], "ack")
            return {
                "item": {"id": "itm_1796253264547003848_e8adb07edc0f", "status": "queued"},
                "run": None,
            }, {}

        f.http.request.side_effect = request
        return calls

    def test_command_then_observe_then_queued_ack_then_commit_confirmation(self):
        f, journal, root, held, wanted = self.source()
        calls = self.post(f, journal, root)
        result = held.submit(root, wanted, f.http)
        self.assertTrue(result["submitted"])
        self.assertFalse(result["native_grant"])
        self.assertEqual(result["native_run"], f.run["id"])
        self.assertFalse(held.submit(root, wanted, f.http)["submitted"])
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            held.observe(root, wanted, f.http)
        result = held.submit_ack(root, wanted, f.http)
        self.assertTrue(result["submitted"])
        self.assertIsNone(result["native_run"])
        self.assertFalse(held.submit_ack(root, wanted, f.http)["submitted"])
        self.assertEqual(len(calls), 2)
        latest = ack_fx.AggregateAckTests.committed_ack(self, f, calls[1]["data"]["ack"])
        with patch.object(sources.subprocess, "run", side_effect=latest):
            self.assertTrue(held.confirm_ack(root, wanted, f.http)["acknowledged"])
        self.assertIsNone(client_hold.pending(journal, root))

    def test_lost_post_response_is_observed_without_a_second_post(self):
        f, journal, root, held, wanted = self.source()
        calls = self.post(
            f, journal, root, error=RemoteError("fixture interrupted", unknown_outcome=True)
        )
        result = held.submit(root, wanted, f.http)
        self.assertIsNone(result["submitted"])
        self.assertTrue(result["must_observe"])
        self.assertFalse(held.submit(root, wanted, f.http)["submitted"])
        self.assertEqual(len(calls), 1)
        self.assertIsNone(client_hold.pending(journal, root)["native_run"])
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            held.observe(root, wanted, f.http)
        self.assertEqual(client_hold.pending(journal, root)["native_run"], f.run["id"])

    def test_changed_authority_is_refused_before_preparing_or_posting(self):
        f, journal, root, held, wanted = self.source()
        calls = self.post(f, journal, root)
        original = f.http.request.side_effect

        def changed(method, path, payload=None):
            result = original(method, path, payload)
            if path.endswith("/code"):
                result[0]["current"]["files"]["foreign.py"] = "changed"
            return result

        f.http.request.side_effect = changed
        with self.assertRaisesRegex(Denied, "owner_or_code_differ"):
            held.submit(root, wanted, f.http)
        self.assertEqual(calls, [])
        self.assertEqual(client_hold.pending(journal, root)["state"], 0)

    def test_checkpoint_failure_before_post_can_retry_once_without_duplicate_post(self):
        f, journal, root, held, wanted = self.source()
        calls = self.post(f, journal, root)
        with patch.object(bindings, "durable_tick", side_effect=RuntimeError("fixture checkpoint")):
            with self.assertRaisesRegex(RuntimeError, "checkpoint"):
                held.submit(root, wanted, f.http)
        self.assertEqual(calls, [])
        self.assertEqual(client_hold.pending(journal, root)["state"], 0)
        self.assertTrue(held.submit(root, wanted, f.http)["submitted"])
        self.assertFalse(held.submit(root, wanted, f.http)["submitted"])
        self.assertEqual(len(calls), 1)

    def test_second_authority_fence_rejects_checkpoint_time_change_for_command_and_ack(self):
        for ack in (False, True):
            with self.subTest(ack=ack):
                f, journal, root, held, wanted = self.source()
                calls = self.post(f, journal, root)
                if ack:
                    held.submit(root, wanted, f.http)
                    with patch.object(sources.subprocess, "run", side_effect=f.download):
                        held.observe(root, wanted, f.http)
                count = len(calls)
                original_http = f.http.request.side_effect
                changed = {"value": False}

                def http(method, path, payload=None, original_http=original_http, changed=changed):
                    result = original_http(method, path, payload)
                    if changed["value"] and path.endswith("/code"):
                        result[0]["current"]["files"]["foreign.py"] = "changed during checkpoint"
                    return result

                f.http.request.side_effect = http
                real_tick = bindings.durable_tick

                def tick(*args, real_tick=real_tick, changed=changed):
                    checkpoint = real_tick(*args)
                    changed["value"] = True
                    return checkpoint

                submit = held.submit_ack if ack else held.submit
                with patch.object(bindings, "durable_tick", side_effect=tick):
                    with self.assertRaisesRegex(Denied, "before_post_refused"):
                        submit(root, wanted, f.http)
                self.assertEqual(len(calls), count)
                if ack:
                    self.assertEqual(
                        journal.connection.execute(
                            "SELECT state FROM aggregate_client_ack_intents"
                        ).fetchone()[0],
                        0,
                    )
                else:
                    self.assertEqual(client_hold.pending(journal, root)["state"], 0)
                changed["value"] = False
                self.assertTrue(submit(root, wanted, f.http)["submitted"])
                self.assertFalse(submit(root, wanted, f.http)["submitted"])
                self.assertEqual(len(calls), count + 1)

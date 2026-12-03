"""Request nonce through source validation, actual actor and local committed file.

Native HTTP/base provenance is fixture-shaped; this does not prove DEV execution.
"""

import copy
import json
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_aggregate_native_execution as native_fx
import test_aggregate_origin as source_fx
from test_aggregate_accounting import request as reservation
from test_aggregate_custody import KEY, OWNER, WRITER

from scripts.aggregate import actor, origin, state_file
from scripts.aggregate.ledger import Denied, digest, encoded


class AggregateRequestWireTests(unittest.TestCase):
    def source(self):
        fx = source_fx.AggregateOriginTests.fixture(self)
        db, p, op, intent, root, *_ = fx
        wire = {"id": str(uuid4()), "root": root, "command": op}
        value = {k: v for k, v in intent.items() if k != "command"}
        value.update(request=wire, request_digest=digest(wire))
        db.execute(
            "UPDATE events SET data=? WHERE kind='aggregate_command_intent'", (json.dumps(value),)
        )
        db.execute(
            "UPDATE aggregate_client_requests SET request_digest=?,document=?,request_id=?",
            (digest(wire), encoded(value).decode(), wire["id"]),
        )
        db.commit()
        return fx, wire

    def test_exact_nonce_is_bound_to_source_intent_and_current_hold(self):
        fx, wire = self.source()
        _, p, op, _, root, _, source, http, reader, *_ = fx
        proof = origin.authorize(op, p, [source], http, reader, source_fx.AUTHORITY, request=wire)
        self.assertEqual(proof["request_digest"], digest(wire))
        self.assertEqual(proof["root"], root)
        later = {**wire, "id": str(uuid4())}
        with self.assertRaisesRegex(Denied, "source_command_intent_missing"):
            origin.authorize(op, p, [source], http, reader, source_fx.AUTHORITY, request=later)
        with self.assertRaisesRegex(Denied, "source_command_intent_missing"):
            origin.authorize(op, p, [source], http, reader, source_fx.AUTHORITY)

    def test_actor_stores_exact_reply_and_replay_retains_first_result(self):
        fx, wire = self.source()
        db, p, _, intent, root, _, source, source_http, reader, *_ = fx
        config, _, row, code, run, http = native_fx.AggregateNativeExecutionTests().fixture()
        p["ceilings"]["project:" + source["project_id"]] = p["ceilings"]["project:A"].copy()
        p["ceilings"]["repository:123"] = p["ceilings"]["repository:R"].copy()
        value = {k: v for k, v in intent.items() if k != "command"}
        value.update(request=wire, request_digest=digest(wire), policy_digest=digest(p))
        db.execute(
            "UPDATE events SET data=? WHERE kind='aggregate_command_intent'", (json.dumps(value),)
        )
        db.execute("UPDATE aggregate_client_requests SET document=?", (encoded(value).decode(),))
        config.update(policy=p, sources=[source])
        code["current"]["files"]["aggregate/settings.json"] = json.dumps(config)
        authority = {**OWNER, "approved_digest": origin.binding_digest(row, code)}
        anchor = {
            "schema_version": "aggregate-authority-binding/v1",
            "server": origin.DEV,
            "authority": authority,
            "epoch": p["epoch"],
            "policy_digest": digest(p),
        }
        db.execute("UPDATE aggregate_client_binding SET document=?", (encoded(anchor).decode(),))
        db.commit()
        event = {"action": "aggregate", "operation": "command", "request": wire}
        run["item"]["event"]["data"] = copy.deepcopy(event)
        authority_get, source_get = http.request.side_effect, source_http.request.side_effect

        def get(method, path):
            if path.startswith("/api/automations/" + source["automation_id"]):
                return source_get(method, path)
            return authority_get(method, path)

        http.request.side_effect = get
        root_budget = reservation()
        root_budget.update(
            root=root, domains=["global", "project:" + source["project_id"], "repository:123"]
        )
        core = {"operation": "reserve", "arguments": {"request": root_budget}, "origin": WRITER}
        previous = state_file.prepare(None, p, OWNER, WRITER, KEY, core)
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(actor.native_execution, "loaded_base", return_value={"fixture": "same"}),
        ):
            from pathlib import Path

            Path(temporary, state_file.NAME).write_bytes(previous)
            first = actor.exchange(temporary, config, WRITER, event, http, KEY, reader)
            self.assertEqual(first["state"], "prepared")
            self.assertEqual(first["response_id"], wire["id"])
            blob = state_file.load(temporary, p, OWNER, KEY)
            response = state_file.decode(blob, p, OWNER, KEY)["responses"][0]
            self.assertEqual(response["request"], wire)
            later = {**WRITER, "run_id": "run_" + "9" * 32, "attempt_id": "att_" + "8" * 32}
            row["running_run_id"], run["id"] = later["run_id"], later["run_id"]
            run["attempts"][0]["id"] = later["attempt_id"]
            repeated = actor.exchange(temporary, config, later, event, http, KEY, reader)
            self.assertEqual(repeated["command_result"], first["command_result"])
            decoded = state_file.decode(state_file.load(temporary, p, OWNER, KEY), p, OWNER, KEY)
            self.assertEqual(decoded["responses"], [response])
            self.assertEqual(decoded["command"]["operation"], "status")
            self.assertFalse(repeated["native_grant"])

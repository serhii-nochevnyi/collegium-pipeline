"""Basic source ACK lifecycle with real ledger/state/source persistence code.

Native HTTP/commits are fixture-shaped, not live installed acceptance.
"""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import test_aggregate_native_execution as authority_fx
import test_aggregate_native_reply as reply_fx
import test_aggregate_origin as source_fx
import test_aggregate_request_wire as wire_fx
from test_aggregate_accounting import request as reservation
from test_aggregate_commands import command
from test_aggregate_custody import KEY, OWNER, WRITER

from scripts.aggregate import (
    acks,
    actor,
    bindings,
    client_hold,
    custody,
    origin,
    sources,
    state_file,
)
from scripts.aggregate.ledger import Denied, digest, encoded


class AggregateAckTests(unittest.TestCase):
    # Share fixture builders without importing their TestCase classes into this
    # module's unittest discovery or replacing production provenance checks.
    fixture = reply_fx.AggregateNativeReplyTests.fixture
    held_fixture = reply_fx.AggregateNativeReplyTests.held_fixture

    def committed_ack(self, f, ack, *, extra=0):
        owner = {k: f.writer[k] for k in ("project_id", "automation_id")}
        writer = {**f.writer, "run_id": "run_" + "6" * 32, "attempt_id": "att_" + "7" * 32}
        f.blob = state_file.prepare(
            f.blob,
            f.policy,
            owner,
            writer,
            KEY,
            command("status"),
            verified_acks=[acks.removal(ack)],
        )
        for n in range(extra):
            writer = {
                **f.writer,
                "run_id": "run_" + f"{n + 10:032x}",
                "attempt_id": "att_" + f"{n + 10:032x}",
            }
            f.blob = state_file.prepare(f.blob, f.policy, owner, writer, KEY, command("status"))
        f.run["id"], f.run["attempts"][0]["id"] = writer["run_id"], writer["attempt_id"]
        version = 3 + extra
        f.versions["current"] = version
        f.versions["versions"][0].update(version=version, written_by_attempt=writer["attempt_id"])
        old_download = f.download

        def download(argv, **kwargs):
            self.assertIn("/state?version=" + str(version), kwargs["input"])
            return old_download(
                argv,
                **{
                    **kwargs,
                    "input": kwargs["input"].replace(
                        "/state?version=" + str(version), "/state?version=2"
                    ),
                },
            )

        return download

    def test_source_observe_ack_confirm_releases_once_without_a_second_post(self):
        f, journal, root, held, started = self.held_fixture()
        wanted = started["request_digest"]
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            held.observe(root, wanted, f.http)
            prepared = held.prepare_ack(root, wanted)
            self.assertTrue(prepared["may_post"])
            self.assertFalse(held.prepare_ack(root, wanted)["may_post"])
            with self.assertRaisesRegex(Denied, "commit_not_newer"):
                held.confirm_ack(root, wanted, f.http)
            ack = prepared["payload"]["data"]["ack"]
            before = state_file.decode(
                f.blob, f.policy, {k: f.writer[k] for k in ("project_id", "automation_id")}, KEY
            )
            latest = self.committed_ack(f, ack, extra=25)

            with patch.object(sources.subprocess, "run", side_effect=latest):
                result = held.confirm_ack(root, wanted, f.http)
            self.assertTrue(result["acknowledged"])
            self.assertFalse(result["native_grant"])
            self.assertIsNone(client_hold.pending(journal, root))
            self.assertTrue(held.confirm_ack(root, wanted, f.http)["duplicate"])
            with self.assertRaisesRegex(Denied, "already_observed"):
                held.begin(root, ack["request"]["command"], request_id=ack["request"]["id"])
            after = state_file.decode(
                f.blob, f.policy, {k: f.writer[k] for k in ("project_id", "automation_id")}, KEY
            )
            self.assertEqual(after["responses"], [])
            self.assertEqual(before["registry"], after["registry"])
            self.assertEqual(
                custody.verify(
                    before["checkpoint"],
                    f.policy,
                    {k: f.writer[k] for k in ("project_id", "automation_id")},
                    KEY,
                )["snapshot"],
                custody.verify(
                    after["checkpoint"],
                    f.policy,
                    {k: f.writer[k] for k in ("project_id", "automation_id")},
                    KEY,
                )["snapshot"],
            )

    def test_ack_requires_observation_and_keeps_native_receipt_identity_immutable(self):
        f, journal, root, held, started = self.held_fixture()
        wanted = started["request_digest"]
        with self.assertRaisesRegex(Denied, "not_observed"):
            held.prepare_ack(root, wanted)
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            held.observe(root, wanted, f.http)
        held.prepare_ack(root, wanted)
        held.record_ack_receipt(root, wanted, item_id="itm_1796253264547003847_e8adb07edc0e")
        with self.assertRaisesRegex(Denied, "identity_changed"):
            held.record_ack_receipt(root, wanted, item_id="itm_1796253264547003847_f8adb07edc0e")
        self.assertEqual(client_hold.pending(journal, root)["state"], 1)

    def test_failed_confirm_checkpoint_requires_a_fresh_durable_retry_before_acknowledgement(self):
        f, journal, root, held, started = self.held_fixture()
        wanted = started["request_digest"]
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            held.observe(root, wanted, f.http)
        ack = held.prepare_ack(root, wanted)["payload"]["data"]["ack"]
        latest = self.committed_ack(f, ack)
        before = journal.durable_checkpoint
        with (
            patch.object(sources.subprocess, "run", side_effect=latest),
            patch.object(
                bindings, "durable_tick", side_effect=RuntimeError("fixture checkpoint lost")
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "checkpoint lost"):
                held.confirm_ack(root, wanted, f.http)
        self.assertEqual(journal.durable_checkpoint, before)
        original = bindings.durable_tick
        with patch.object(bindings, "durable_tick", wraps=original) as checkpoint:
            result = held.confirm_ack(root, wanted, f.http)
        self.assertTrue(result["acknowledged"])
        checkpoint.assert_called_once()
        self.assertEqual(result["checkpoint"], journal.durable_checkpoint["checkpoint"])
        self.assertNotEqual(before["checkpoint"], result["checkpoint"])

    def test_before_return_checkpoint_failure_can_prepare_again_but_unknown_post_cannot(self):
        f, journal, root, held, started = self.held_fixture()
        wanted = started["request_digest"]
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            held.observe(root, wanted, f.http)
        with patch.object(
            bindings, "durable_tick", side_effect=RuntimeError("fixture before return")
        ):
            with self.assertRaisesRegex(RuntimeError, "before return"):
                held.prepare_ack(root, wanted)
        self.assertEqual(
            journal.connection.execute("SELECT state FROM aggregate_client_ack_intents").fetchone()[
                0
            ],
            0,
        )
        self.assertTrue(held.prepare_ack(root, wanted)["may_post"])
        self.assertFalse(held.prepare_ack(root, wanted)["may_post"])

    def source(self):
        fx, request = wire_fx.AggregateRequestWireTests.source(self)
        return fx, request

    def observed_ack(self, db, p, request, anchor):
        ack = {
            "id": str(uuid4()),
            "request": request,
            "receipt_digest": state_file.sha(b"fixture exact native receipt"),
            "origin": request["command"]["origin"],
        }
        observation = {
            "request_digest": digest(request),
            "request": request,
            "authority_binding": anchor,
            "receipt": "fixture exact native receipt",
            "receipt_digest": ack["receipt_digest"],
        }
        document = {"ack": ack, "request_digest": digest(request), "binding_digest": digest(anchor)}
        db.executescript(
            "CREATE TABLE aggregate_client_observations(request_digest PRIMARY KEY,document);"
            "CREATE TABLE aggregate_client_ack_intents(request_digest PRIMARY KEY,document,state);"
        )
        db.execute(
            "INSERT INTO aggregate_client_observations VALUES(?,?)",
            (digest(request), encoded(observation).decode()),
        )
        db.execute(
            "INSERT INTO aggregate_client_ack_intents VALUES(?,?,1)",
            (digest(request), encoded(document).decode()),
        )
        db.commit()
        return ack

    def test_authority_ack_requires_current_observed_source_not_event_assertion(self):
        fx, request = self.source()
        db, p, _, _, _, _, source, http, reader, *_ = fx
        anchor = json.loads(
            db.execute("SELECT document FROM aggregate_client_binding").fetchone()[0]
        )
        ack = self.observed_ack(db, p, request, anchor)
        proof = origin.authorize_ack(ack, p, [source], http, reader, source_fx.AUTHORITY)
        self.assertEqual(proof["ack"], ack)
        self.assertFalse(proof["native_grant"])
        origin.fence(proof, p, [source], http, reader)
        forged = {**ack, "receipt_digest": "0" * 64}
        with self.assertRaisesRegex(Denied, "observation_or_intent_differ"):
            origin.authorize_ack(forged, p, [source], http, reader, source_fx.AUTHORITY)
        db.execute("DELETE FROM aggregate_client_observations")
        db.commit()
        with self.assertRaisesRegex(Denied, "no_current_intent"):
            origin.authorize_ack(ack, p, [source], http, reader, source_fx.AUTHORITY)

    def test_actor_authenticated_ack_frees_closed_root_reply_with_accounting_unchanged(self):
        fx, request = self.source()
        db, p, _, intent, root, _, source, source_http, reader, *_ = fx
        config, _, row, code, run, http = authority_fx.AggregateNativeExecutionTests().fixture()
        p["ceilings"]["project:" + source["project_id"]] = p["ceilings"]["project:A"].copy()
        p["ceilings"]["repository:123"] = p["ceilings"]["repository:R"].copy()
        value = {k: v for k, v in intent.items() if k != "command"}
        value.update(request=request, request_digest=digest(request), policy_digest=digest(p))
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
        reserve = reservation()
        reserve.update(
            root=root, domains=["global", "project:" + source["project_id"], "repository:123"]
        )
        previous = state_file.prepare(
            None, p, OWNER, WRITER, KEY, command("reserve", request=reserve)
        )
        previous = state_file.prepare(
            previous, p, OWNER, WRITER, KEY, request["command"], request=request
        )
        retained = state_file.decode(previous, p, OWNER, KEY)["responses"][0]
        # Close needs terminal children; settle the prepared job as positive absent.
        previous = state_file.prepare(
            previous,
            p,
            OWNER,
            WRITER,
            KEY,
            command("absent_job", job=request["command"]["arguments"]["job"]),
        )
        previous = state_file.prepare(previous, p, OWNER, WRITER, KEY, command("close", root=root))
        ack = self.observed_ack(db, p, request, anchor)
        ack["receipt_digest"] = state_file.sha(retained["receipt"].encode())
        observation = {
            "request_digest": digest(request),
            "request": request,
            "authority_binding": anchor,
            "receipt": retained["receipt"],
            "receipt_digest": ack["receipt_digest"],
        }
        doc = {"ack": ack, "request_digest": digest(request), "binding_digest": digest(anchor)}
        db.execute(
            "UPDATE aggregate_client_observations SET document=?", (encoded(observation).decode(),)
        )
        db.execute("UPDATE aggregate_client_ack_intents SET document=?", (encoded(doc).decode(),))
        db.commit()
        event = {"action": "aggregate", "operation": "ack", "ack": ack}
        run["item"]["event"]["data"] = copy.deepcopy(event)
        authority_get, source_get = http.request.side_effect, source_http.request.side_effect

        def get(method, path):
            return (
                source_get
                if path.startswith("/api/automations/" + source["automation_id"])
                else authority_get
            )(method, path)

        http.request.side_effect = get
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(actor.native_execution, "loaded_base", return_value={"fixture": "same"}),
        ):
            Path(temporary, state_file.NAME).write_bytes(previous)
            before = state_file.decode(previous, p, OWNER, KEY)
            with patch.object(
                origin, "authorize_ack", side_effect=RuntimeError("fixture source GET")
            ):
                unavailable = actor.exchange(temporary, config, WRITER, event, http, KEY, reader)
            self.assertEqual(unavailable["denial"], "source_evidence_unavailable")
            self.assertIsNone(unavailable["ack_id"])
            unchanged = state_file.decode(
                Path(temporary, state_file.NAME).read_bytes(), p, OWNER, KEY
            )
            self.assertEqual(unchanged["responses"], before["responses"])
            result = actor.exchange(temporary, config, WRITER, event, http, KEY, reader)
            self.assertEqual(result["ack_id"], ack["id"])
            self.assertFalse(result["native_grant"])
            after = state_file.decode(Path(temporary, state_file.NAME).read_bytes(), p, OWNER, KEY)
            self.assertEqual(after["responses"], [])
            self.assertEqual(after["registry"], before["registry"])
            self.assertEqual(
                custody.verify(after["checkpoint"], p, OWNER, KEY)["snapshot"],
                custody.verify(before["checkpoint"], p, OWNER, KEY)["snapshot"],
            )

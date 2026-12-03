"""Bounded source-proven negative responses; no native installation claim."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import test_aggregate_admission as admission_fx
import test_aggregate_origin as origin_fx
from test_aggregate_accounting import policy, request
from test_aggregate_commands import command
from test_aggregate_custody import KEY, OWNER, WRITER

from collegium_pipeline.recovery import WriteAhead
from collegium_pipeline.store import Journal
from scripts.aggregate import acks, actor, admission, client_hold, custody, origin, state_file
from scripts.aggregate.ledger import Denied, digest, encoded
from scripts.aggregate.transport import RemoteError


class AggregateTypedDenialTests(unittest.TestCase):
    fixture = admission_fx.AggregateAdmissionTests.fixture
    permit = admission_fx.AggregateAdmissionTests.permit
    setup_flow = admission_fx.AggregateAdmissionTests.setup_flow
    finish = admission_fx.AggregateAdmissionTests.finish

    def source(self, *, ended=True, bad_stage=False):
        fx = origin_fx.AggregateOriginTests.fixture(self)
        db, p, op, old, root, _, _, _, _, _, _, native = fx
        if bad_stage:
            op["arguments"]["stage"] = "work"
        wire = {"id": str(uuid4()), "root": root, "command": op}
        value = {k: v for k, v in old.items() if k != "command"}
        value.update(request=wire, request_digest=digest(wire))
        db.execute(
            "UPDATE events SET data=? WHERE kind='aggregate_command_intent'",
            (encoded(value).decode(),),
        )
        db.execute("DELETE FROM aggregate_client_requests")
        db.execute(
            "INSERT INTO aggregate_client_requests VALUES(?,?,?,1,NULL,NULL,?)",
            (digest(wire), root, encoded(value).decode(), wire["id"]),
        )
        db.commit()
        if ended:
            native["status"] = native["attempts"][-1]["status"] = "succeeded"
        return fx, wire

    def exchange(self, fx, wire, *, final_failure=False, sources=None, previous_blob=None):
        config = {
            "project_id": OWNER["project_id"],
            "policy": fx[1],
            "sources": [fx[6]] if sources is None else sources,
        }
        execution = {"binding": origin_fx.AUTHORITY, "writer": WRITER}
        event = {"action": "aggregate", "operation": "command", "request": wire}
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(actor.native_execution, "current", return_value=execution),
            patch.object(actor.native_execution, "loaded_base", return_value={}),
        ):
            if previous_blob is not None:
                # Seed a synthetic already-committed archive, not a new local CAS.
                (Path(temporary) / state_file.NAME).write_bytes(previous_blob)
            if final_failure:
                self.enterContext(
                    patch.object(
                        origin,
                        "fence",
                        side_effect=Denied("source_checkpoint_changed_before_settlement"),
                    )
                )
            result = actor.exchange(temporary, config, WRITER, event, fx[7], KEY, fx[8])
            blob = state_file.load(temporary, fx[1], OWNER, KEY)
        return result, blob, state_file.decode(blob, fx[1], OWNER, KEY)

    def test_ended_source_gets_original_request_denial_without_ledger_mutation(self):
        fx, wire = self.source()
        result, _, decoded = self.exchange(fx, wire)
        self.assertEqual(result["response_id"], wire["id"])
        self.assertEqual(
            result["command_result"],
            {"status": "denied", "code": "source_native_attempt_is_not_current"},
        )
        self.assertEqual(decoded["command"], wire["command"])
        snapshot = custody.verify(decoded["checkpoint"], fx[1], OWNER, KEY)["snapshot"]
        self.assertEqual(snapshot["authority_roots"], [])
        self.assertEqual(decoded["registry"], [])
        self.assertFalse(result["native_grant"])

    def test_final_source_fence_refusal_keeps_typed_original_result(self):
        fx, wire = self.source(ended=False)
        result, _, decoded = self.exchange(fx, wire, final_failure=True)
        self.assertEqual(result["response_id"], wire["id"])
        self.assertEqual(
            result["command_result"]["code"], "source_checkpoint_changed_before_settlement"
        )
        self.assertEqual(decoded["registry"], [])

    def test_scope_and_history_without_current_unobserved_hold_cannot_allocate_denial(self):
        for problem in ("unregistered", "observed", "wrong_native"):
            with self.subTest(problem=problem):
                fx, wire = self.source()
                if problem == "observed":
                    fx[0].execute(
                        "CREATE TABLE aggregate_client_observations"
                        "(request_digest TEXT,document TEXT)"
                    )
                    fx[0].execute(
                        "INSERT INTO aggregate_client_observations VALUES(?,?)",
                        (digest(wire), "{}"),
                    )
                    fx[0].commit()
                elif problem == "wrong_native":
                    fx[11]["id"] = "run_" + "0" * 32
                result, _, decoded = self.exchange(
                    fx, wire, sources=[] if problem == "unregistered" else None
                )
                self.assertIsNone(result["response_id"])
                self.assertEqual(decoded["responses"], [])
                self.assertEqual(decoded["command"]["operation"], "status")

    def test_semantically_refused_command_can_ack_its_verified_denial(self):
        fx, wire = self.source(ended=False, bad_stage=True)
        result, blob, decoded = self.exchange(fx, wire)
        self.assertEqual(result["command_result"]["code"], "source_quality_stage_relabelled")
        receipt = decoded["responses"][0]["receipt"]
        db = fx[0]
        anchor = json.loads(
            db.execute("SELECT document FROM aggregate_client_binding").fetchone()[0]
        )
        ack = {
            "id": str(uuid4()),
            "request": wire,
            "receipt_digest": state_file.sha(receipt.encode()),
            "origin": wire["command"]["origin"],
        }
        observed = {
            "request_digest": digest(wire),
            "request": wire,
            "receipt": receipt,
            "receipt_digest": ack["receipt_digest"],
            "authority_binding": anchor,
        }
        intent = {"ack": ack, "request_digest": digest(wire), "binding_digest": digest(anchor)}
        db.executescript(
            "CREATE TABLE aggregate_client_observations(request_digest TEXT,document TEXT);"
            "CREATE TABLE aggregate_client_ack_intents"
            "(request_digest TEXT,document TEXT,state INTEGER);"
        )
        db.execute(
            "INSERT INTO aggregate_client_observations VALUES(?,?)",
            (digest(wire), encoded(observed).decode()),
        )
        db.execute(
            "INSERT INTO aggregate_client_ack_intents VALUES(?,?,1)",
            (digest(wire), encoded(intent).decode()),
        )
        db.commit()
        authorized = origin.authorize_ack(ack, fx[1], [fx[6]], fx[7], fx[8], origin_fx.AUTHORITY)
        self.assertFalse(authorized["native_grant"])
        following = state_file.prepare(
            blob, fx[1], OWNER, WRITER, KEY, command("status"), verified_acks=[acks.removal(ack)]
        )
        self.assertEqual(state_file.decode(following, fx[1], OWNER, KEY)["responses"], [])

    def test_forced_stop_denial_preserves_the_full_ledger_snapshot(self):
        p = policy()
        budget = request()
        before = state_file.prepare(None, p, OWNER, WRITER, KEY, command("reserve", request=budget))
        wire = {"id": str(uuid4()), "root": budget["root"], "command": command("stop")}
        after = state_file.prepare(
            before,
            p,
            OWNER,
            WRITER,
            KEY,
            wire["command"],
            request=wire,
            denial_code="operator_command_requires_native_person_gate",
        )
        old, new = (state_file.decode(b, p, OWNER, KEY) for b in (before, after))
        self.assertEqual(
            custody.verify(old["checkpoint"], p, OWNER, KEY)["snapshot"],
            custody.verify(new["checkpoint"], p, OWNER, KEY)["snapshot"],
        )

    def test_existing_first_grant_is_immutable_even_when_replay_is_refused(self):
        p, budget, job = policy(), request(), str(uuid4())
        before = state_file.prepare(None, p, OWNER, WRITER, KEY, command("reserve", request=budget))
        before = state_file.prepare(
            before,
            p,
            OWNER,
            WRITER,
            KEY,
            command("prepare_job", root=budget["root"], job=job, stage="work", maximum=20),
        )
        op = command("submit_job", identity=job)
        wire = {"id": str(uuid4()), "root": budget["root"], "command": op}
        before = state_file.prepare(before, p, OWNER, WRITER, KEY, op, request=wire)
        after = state_file.prepare(
            before,
            p,
            OWNER,
            WRITER,
            KEY,
            op,
            request=wire,
            denial_code="source_native_attempt_is_not_current",
        )
        old, new = (state_file.decode(b, p, OWNER, KEY) for b in (before, after))
        self.assertEqual(old["responses"], new["responses"])
        self.assertEqual(old["registry"], new["registry"])
        self.assertEqual(len(new["registry"]), 1)

    def test_new_source_attempt_acknowledges_original_denial_then_continues_same_job(self):
        f, journal, root, held, job, flow, posts = self.setup_flow(
            first_denial="source_native_attempt_is_not_current"
        )
        flow.ensure_job(root, job, "work")
        first_id = posts[0]["data"]["request"]["id"]
        journal.close()
        restarted = Journal(f.source_folder / "state/journal.sqlite3")
        self.addCleanup(restarted.close)
        writer = {**held.writer, "run_id": "run_" + "1" * 32, "attempt_id": "att_" + "2" * 32}
        native = {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")}
        restarted.before_effect = WriteAhead(
            f.source_config,
            restarted,
            f.source_folder / "state/artifacts",
            f.source_checkpoints,
            native,
        ).save
        current = client_hold.Holds(
            restarted, held.binding, held.policy, held.binding["authority"]["project_id"], writer
        )
        resumed = admission.WorkerAdmissions(current, f.http)
        self.assertEqual(self.finish(resumed, root, job, posts)["state"], "ready")
        self.assertEqual(len(posts), 8)
        root_requests = [p["data"]["request"] for p in posts if p["data"]["operation"] == "command"]
        self.assertEqual(root_requests[0]["id"], first_id)
        self.assertNotEqual(root_requests[0]["id"], root_requests[1]["id"])

    def test_refused_actor_replay_never_exposes_archived_positive_permission(self):
        fx, _ = self.source()
        p, budget, job = fx[1], request(), str(uuid4())
        before = state_file.prepare(None, p, OWNER, WRITER, KEY, command("reserve", request=budget))
        before = state_file.prepare(
            before,
            p,
            OWNER,
            WRITER,
            KEY,
            command("prepare_job", root=budget["root"], job=job, stage="work", maximum=20),
        )
        wire = {
            "id": str(uuid4()),
            "root": budget["root"],
            "command": command("submit_job", identity=job),
        }
        before = state_file.prepare(before, p, OWNER, WRITER, KEY, wire["command"], request=wire)
        result, _, decoded = self.exchange(fx, wire, sources=[], previous_blob=before)
        self.assertEqual(result["state"], "denied")
        self.assertIsNone(result["response_id"])
        self.assertIsNot(result["command_result"].get("value", {}).get("may_submit"), True)
        previous = state_file.decode(before, p, OWNER, KEY)
        self.assertEqual(decoded["responses"], previous["responses"])
        self.assertEqual(decoded["registry"], previous["registry"])

    def test_verified_transient_read_denial_retries_only_after_acknowledgment(self):
        fx, wire = self.source(ended=False)
        previous = fx[7].request.side_effect
        calls = 0

        def metadata(method, path):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RemoteError("fixture metadata timeout", unknown_outcome=True)
            return previous(method, path)

        fx[7].request.side_effect = metadata
        result, _, _ = self.exchange(fx, wire)
        self.assertEqual(
            result["command_result"], {"status": "denied", "code": "source_evidence_unavailable"}
        )
        _, _, root, _, job, flow, posts = self.setup_flow(
            first_denial="source_evidence_unavailable"
        )
        self.assertEqual(self.finish(flow, root, job, posts)["state"], "ready")
        self.assertEqual(len(posts), 8)

"""Positive settlement facts, using the real source-origin validator; no native grants."""

import copy
import json
import unittest
from uuid import uuid4

import test_aggregate_origin as fixtures
from test_aggregate_commands import command

from scripts.aggregate import origin, settlements
from scripts.aggregate.ledger import Denied, digest, encoded


class AggregateSettlementTests(unittest.TestCase):
    def fixture(self):
        fx = fixtures.AggregateOriginTests.fixture(self)
        db, _, _, _, _, job, source, http, _, *_ = fx
        intent = str(uuid4())
        binding = {
            "agent_id": "agent_worker",
            "project_id": source["project_id"],
            "runtime": "aranarium-aws",
            "harness": "claude-code",
        }
        self.record(
            db, job, "dispatch_request", {"intent": intent, "request": {"binding": binding}}
        )
        self.intent = intent
        self.observed = {
            "session": {"id": "ses_worker", **binding},
            "turn": {
                "id": "run_turn",
                "session_id": "ses_worker",
                "status": "completed",
                "finished_at": "2026-12-03T03:00:00Z",
                "trace_id": "a" * 32,
            },
            "events": {
                "has_more": False,
                "data": [
                    {
                        "type": "user.message",
                        "traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01",
                    },
                    {"type": "session.status_running", "execution_id": "exec_one"},
                    {
                        "type": "session.status_idle",
                        "execution_id": "exec_one",
                        "usage": {
                            "input_tokens": 8,
                            "output_tokens": 4,
                            "cache_read_input_tokens": 3,
                        },
                    },
                    {
                        "type": "user.message",
                        "traceparent": "00-" + "c" * 32 + "-" + "b" * 16 + "-01",
                    },
                    {"type": "session.status_running", "execution_id": "exec_two"},
                    {
                        "type": "session.status_idle",
                        "execution_id": "exec_two",
                        "usage": {"input_tokens": 9999, "output_tokens": 9999},
                    },
                ],
            },
        }
        capture = fx[8].side_effect
        fx[8].side_effect = lambda source, **options: capture(source)
        previous = http.request.side_effect

        def request(method, path):
            if path.startswith("/session/"):
                self.assertEqual(method, "GET")
                key = (
                    "events"
                    if path.endswith("/runtime_events/list")
                    else "turn"
                    if "/turns/" in path
                    else "session"
                )
                return copy.deepcopy(self.observed[key]), None
            return previous(method, path)

        http.request.side_effect = request
        return fx

    def record(self, db, root, kind, value):
        cursor = db.execute(
            "INSERT INTO events(run_id,kind,data) VALUES(?,?,?)", (root, kind, json.dumps(value))
        )
        db.commit()
        return cursor.lastrowid

    def authorize(self, fx, op, action=None):
        db, p, _, intent, root, _, source, http, reader, *_ = fx
        db.execute("DELETE FROM events WHERE kind='aggregate_command_intent'")
        intent = {**intent, "command": op, "request_digest": digest(op), "action_digest": action}
        self.record(db, root, "aggregate_command_intent", intent)
        db.execute("DELETE FROM aggregate_client_requests WHERE root=?", (root,))
        db.execute(
            "INSERT INTO aggregate_client_requests VALUES(?,?,?,1,NULL,NULL,NULL)",
            (digest(op), root, encoded(intent).decode()),
        )
        db.commit()
        return origin.authorize(op, p, [source], http, reader, fixtures.AUTHORITY)

    def launch(self, fx):
        self.record(
            fx[0],
            fx[5],
            "launched",
            {"intent": self.intent, "session_id": "ses_worker", "turn_id": "run_turn"},
        )

    def test_usage_is_for_exact_terminal_turn_and_repeat_cannot_select_later_session_usage(self):
        fx = self.fixture()
        self.launch(fx)
        op = command("usage", root=fx[4], job=fx[5], stage="validation", tokens=15)
        first = self.authorize(fx, op)
        again = self.authorize(fx, op)
        self.assertEqual(first["settlement_evidence"], again["settlement_evidence"])
        proof = first["settlement_evidence"]
        self.assertEqual(proof["tokens"], 15)
        self.assertEqual(proof["execution_id"], "exec_one")
        self.assertIsNone(proof["billed_cost_usd"])
        self.assertFalse(first["native_grant"])

    def test_claimed_usage_and_unknown_or_foreign_native_observation_cannot_settle(self):
        fx = self.fixture()
        self.launch(fx)
        op = command("usage", root=fx[4], job=fx[5], stage="validation", tokens=14)
        with self.assertRaisesRegex(Denied, "settlement_usage_claim_differ"):
            self.authorize(fx, op)
        op["arguments"]["tokens"] = 15
        self.observed["session"]["project_id"] = "foreign"
        with self.assertRaisesRegex(Denied, "settlement_native_turn_differ"):
            self.authorize(fx, op)
        self.observed["session"]["project_id"] = fx[6]["project_id"]
        del self.observed["events"]["data"][2]["usage"]
        with self.assertRaisesRegex(Denied, "terminal_usage_unknown"):
            self.authorize(fx, op)

    def test_positive_before_effect_absence_is_distinct_from_unknown_or_launched_job(self):
        fx = self.fixture()
        op = command("absent_job", job=fx[5])
        with self.assertRaisesRegex(Denied, "settlement_positive_absence_missing"):
            self.authorize(fx, op)
        operation = {"kind": "session_create", "run_id": fx[5], "intent": self.intent}
        self.record(fx[0], fx[5], "effect_attempt", {"operation": operation})
        self.record(fx[0], fx[5], "effect_not_started", {"operation": operation})
        self.assertEqual(
            self.authorize(fx, op)["settlement_evidence"]["kind"], "source_before_effect_refusal"
        )
        self.launch(fx)
        with self.assertRaisesRegex(Denied, "settlement_job_has_launch"):
            self.authorize(fx, op)

    def tombstone(self, fx, op, *, unattempted=False):
        db, _, _, _, root, job, _, _, _, *_ = fx
        operation = {"kind": "session_create", "run_id": job, "intent": self.intent}
        if not unattempted:
            self.record(db, job, "effect_attempt", {"operation": operation})
            self.record(db, job, "effect_not_started", {"operation": operation})
        before = db.execute("SELECT MAX(sequence)+1 FROM events").fetchone()[0]
        proof = settlements.absent_job(db, op, before, preparing=unattempted)
        _, request, _ = settlements.job_dispatch(db, job, before)
        anchor = json.loads(
            db.execute("SELECT document FROM aggregate_client_binding").fetchone()[0]
        )
        document = {
            "schema_version": "aggregate-job-abandonment/v1",
            "root": root,
            "job": job,
            "intent": self.intent,
            "config_digest": "a" * 64,
            "binding_digest": digest(anchor),
            "dispatch_digest": digest(request),
            "owner": {k: op["origin"][k] for k in ("project_id", "automation_id")},
            "absence": proof,
        }
        db.execute("CREATE TABLE aggregate_job_abandonments(job TEXT PRIMARY KEY,document TEXT)")
        db.execute(
            "INSERT INTO aggregate_job_abandonments VALUES(?,?)", (job, encoded(document).decode())
        )
        self.record(db, root, "aggregate_job_permanently_abandoned", document)

    def test_shutdown_before_first_prompt_requires_registered_permanent_absence(self):
        fx = self.fixture()
        db, _, _, _, root, job, source, *_ = fx
        op = command("absent_job", job=job)
        with self.assertRaisesRegex(Denied, "positive_absence_missing"):
            self.authorize(fx, op)
        self.record(db, root, "manual_shutdown", {"mode": "cancel", "scope_root": root})
        with self.assertRaisesRegex(Denied, "positive_absence_missing"):
            self.authorize(fx, op)
        # A session receipt may be recovered after the authenticated stop.
        self.record(db, job, "session_created", {"intent": self.intent, "session_id": "ses_worker"})
        self.tombstone(fx, op, unattempted=True)
        with self.assertRaisesRegex(Denied, "positive_absence_missing"):
            self.authorize(fx, op)
        source["job_abandonment_guard"] = {
            "schema_version": "aggregate-job-abandonment/v1",
            "approved_digest": source["approved_digest"],
        }
        proof = self.authorize(fx, op)["settlement_evidence"]
        self.assertEqual(proof["kind"], "source_job_permanent_absence")
        self.assertEqual(self.authorize(fx, op)["settlement_evidence"], proof)
        self.assertFalse(
            any(
                e["kind"] in {"effect_attempt", "effect_not_started"}
                for e in settlements.events(db, job)
            )
        )
        self.record(
            db,
            job,
            "effect_attempt",
            {"operation": {"kind": "prompt", "run_id": job, "intent": self.intent}},
        )
        with self.assertRaisesRegex(Denied, "positive_absence_missing"):
            self.authorize(fx, op)

    def test_a_claimed_first_prompt_cannot_be_retired_as_unattempted(self):
        fx = self.fixture()
        db, _, _, _, root, job, _, *_ = fx
        self.record(db, job, "session_created", {"intent": self.intent, "session_id": "ses_worker"})
        self.record(db, root, "manual_shutdown", {"mode": "drain", "scope_root": root})
        db.execute("CREATE TABLE aggregate_first_prompts(kind TEXT,identity TEXT,document TEXT)")
        db.execute("INSERT INTO aggregate_first_prompts VALUES('submit_job',?,'{}')", (job,))
        db.commit()
        before = db.execute("SELECT MAX(sequence)+1 FROM events").fetchone()[0]
        with self.assertRaisesRegex(Denied, "positive_absence_missing"):
            settlements.absent_job(db, command("absent_job", job=job), before, preparing=True)

    def test_registered_permanent_job_guard_allows_receipt_ticks_but_not_new_launch(self):
        fx = self.fixture()
        op = command("absent_job", job=fx[5])
        self.tombstone(fx, op)
        source = fx[6]
        source["job_abandonment_guard"] = {
            "schema_version": "aggregate-job-abandonment/v1",
            "approved_digest": source["approved_digest"],
        }
        authorized = self.authorize(fx, op)
        self.assertEqual(authorized["settlement_evidence"]["kind"], "source_job_permanent_absence")
        self.record(fx[0], fx[4], "aggregate_rpc_receipt", {"fixture": True})
        origin.fence(authorized, fx[1], [source], fx[7], fx[8])
        operation = {"kind": "session_create", "run_id": fx[5], "intent": self.intent}
        self.record(fx[0], fx[5], "effect_attempt", {"operation": operation})
        with self.assertRaisesRegex(Denied, "settlement_positive_absence_missing"):
            origin.fence(authorized, fx[1], [source], fx[7], fx[8])
        self.record(fx[0], fx[5], "effect_not_started", {"operation": operation})
        origin.fence(authorized, fx[1], [source], fx[7], fx[8])
        self.launch(fx)
        with self.assertRaisesRegex(Denied, "settlement_job_has_launch"):
            origin.fence(authorized, fx[1], [source], fx[7], fx[8])

    def test_unregistered_source_keeps_the_original_whole_journal_negative_fence(self):
        fx = self.fixture()
        op = command("absent_job", job=fx[5])
        self.tombstone(fx, op)
        authorized = self.authorize(fx, op)
        self.record(fx[0], fx[4], "aggregate_rpc_receipt", {"fixture": True})
        with self.assertRaisesRegex(Denied, "source_checkpoint_changed"):
            origin.fence(authorized, fx[1], [fx[6]], fx[7], fx[8])

    def test_observed_write_and_positive_absence_need_original_broker_identity(self):
        fx = self.fixture()
        db, p, _, _, root, *_ = fx
        original = "d" * 64
        action = origin.budget_action(p["epoch"], root, original)
        op = command("settle_write", action=action, outcome="settled")
        with self.assertRaisesRegex(Denied, "settlement_write_intent_missing"):
            self.authorize(fx, op, original)
        sequence = self.record(
            db,
            root,
            "broker_intent",
            {"key": "branch", "identity": original, "operation": "branch"},
        )
        self.record(
            db,
            root,
            "broker_not_started",
            {
                "key": "branch",
                "identity": original,
                "intent_sequence": sequence,
                "descriptor_digest": "e" * 64,
            },
        )
        op["arguments"]["outcome"] = "absent"
        with self.assertRaisesRegex(Denied, "settlement_write_guard_required"):
            self.authorize(fx, op, original)
        self.record(
            db,
            root,
            "broker_done",
            {
                "key": "branch",
                "identity": original,
                "result": {"branch": "collegium/" + root, "head": "f" * 40},
            },
        )
        with self.assertRaisesRegex(Denied, "settlement_write_proof_differ"):
            self.authorize(fx, op, original)
        op["arguments"]["outcome"] = "settled"
        self.assertEqual(
            self.authorize(fx, op, original)["settlement_evidence"]["kind"],
            "source_broker_observed",
        )

    def test_permanent_write_guard_keeps_absence_stable_across_receipt_ticks(self):
        from scripts.aggregate import writes

        fx = self.fixture()
        db, p, _, _, root, _, source, *_ = fx
        descriptor = {
            "kind": "broker",
            "run_id": root,
            "key": "branch",
            "operation": "branch",
            "payload": {"ref": "service"},
        }
        original = writes.identity(root, descriptor)
        op = command(
            "settle_write",
            action=origin.budget_action(p["epoch"], root, original),
            outcome="absent",
        )
        intent = self.record(
            db,
            root,
            "broker_intent",
            {"key": "branch", "identity": original, "operation": "branch"},
        )
        self.record(
            db,
            root,
            "broker_not_started",
            {
                "key": "branch",
                "identity": original,
                "intent_sequence": intent,
                "descriptor_digest": digest(descriptor),
            },
        )
        before = self.record(
            db, root, "aggregate_write_retirement_ready", {"action_digest": original}
        )
        absence = settlements.write(db, op, root, before)
        binding = json.loads(
            db.execute("SELECT document FROM aggregate_client_binding WHERE id=1").fetchone()[0]
        )
        document = {
            "schema_version": "aggregate-write-retirement/v1",
            "root": root,
            "identity": original,
            "descriptor": descriptor,
            "config_digest": db.execute(
                "SELECT config_digest FROM runs WHERE id=?", (root,)
            ).fetchone()[0],
            "binding_digest": digest(binding),
            "owner": {k: source[k] for k in ("project_id", "automation_id")},
            "absence": absence,
            "evidence": {"fixture": "positive_source_refusal"},
        }
        db.execute(
            "CREATE TABLE aggregate_write_retirements "
            "(root TEXT,identity TEXT,document TEXT,PRIMARY KEY(root,identity))"
        )
        db.execute(
            "INSERT INTO aggregate_write_retirements VALUES(?,?,?)",
            (root, original, encoded(document).decode()),
        )
        self.record(db, root, "aggregate_write_permanently_retired", document)
        source["write_abandonment_guard"] = {
            "schema_version": "aggregate-write-retirement/v1",
            "approved_digest": source["approved_digest"],
        }
        authorized = self.authorize(fx, op, original)
        self.assertEqual(
            authorized["settlement_evidence"]["kind"], "source_write_permanent_absence"
        )
        self.record(db, root, "aggregate_rpc_receipt", {"fixture": True})
        origin.fence(authorized, p, [source], fx[7], fx[8])
        self.record(
            db,
            root,
            "broker_done",
            {"key": "branch", "identity": original, "result": {"sha": "f" * 40}},
        )
        with self.assertRaisesRegex(Denied, "settlement_write_proof_differ"):
            origin.fence(authorized, p, [source], fx[7], fx[8])

    def test_cache_normalization_preserves_known_zero_without_double_counting(self):
        self.assertEqual(
            settlements.tokens({"input_tokens": 10, "cached_input_tokens": 8, "output_tokens": 2}),
            12,
        )
        self.assertEqual(settlements.tokens({"input_tokens": 0, "output_tokens": 0}), 0)
        with self.assertRaisesRegex(Denied, "terminal_usage_unknown"):
            settlements.tokens({"input_tokens": 10})

    def test_refused_retry_does_not_disprove_an_earlier_unknown_prompt(self):
        fx = self.fixture()
        self.record(
            fx[0], fx[5], "session_created", {"intent": self.intent, "session_id": "ses_worker"}
        )
        operation = {"kind": "prompt", "run_id": fx[5], "intent": self.intent}
        self.record(fx[0], fx[5], "effect_attempt", {"operation": operation})
        self.record(fx[0], fx[5], "effect_attempt", {"operation": operation})
        self.record(fx[0], fx[5], "effect_not_started", {"operation": operation})
        with self.assertRaisesRegex(Denied, "settlement_positive_absence_missing"):
            self.authorize(fx, command("absent_job", job=fx[5]))

    def test_negative_settlement_final_fence_rejects_newer_source_journal(self):
        fx = self.fixture()
        operation = {"kind": "session_create", "run_id": fx[5], "intent": self.intent}
        self.record(fx[0], fx[5], "effect_attempt", {"operation": operation})
        self.record(fx[0], fx[5], "effect_not_started", {"operation": operation})
        authorization = self.authorize(fx, command("absent_job", job=fx[5]))
        self.assertTrue(authorization["requires_current_source_head"])
        origin.fence(authorization, fx[1], [fx[6]], fx[7], fx[8])
        self.record(fx[0], fx[5], "effect_attempt", {"operation": operation})
        with self.assertRaisesRegex(Denied, "source_checkpoint_changed_before_settlement"):
            origin.fence(authorization, fx[1], [fx[6]], fx[7], fx[8])
        self.assertTrue(
            all(call.kwargs == {"require_current": True} for call in fx[8].call_args_list)
        )

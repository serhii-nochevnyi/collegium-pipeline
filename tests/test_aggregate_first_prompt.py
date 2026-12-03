"""One worker permit covers a recorded session and one first prompt, never a retry."""

import unittest
from unittest.mock import patch

import test_aggregate_consumption as base

from scripts.aggregate import bindings, native_reply
from scripts.aggregate.ledger import Denied


class AggregateFirstPromptTests(unittest.TestCase):
    fixture = base.AggregateConsumptionTests.fixture
    permit = base.AggregateConsumptionTests.permit

    def session(self):
        fixture = self.permit()
        f, journal, root, held, wanted, operation, _, _ = fixture
        self.assertTrue(held.consume_permit(root, wanted, operation, f.http)["claimed"])
        journal.record_session(operation["run_id"], operation["intent"], "ses_service")
        prompt = {**operation, "kind": "prompt"}
        journal.record(operation["run_id"], "effect_attempt", {"operation": prompt})
        return fixture, prompt

    def test_session_then_first_prompt_claim_once_and_recovery_observes(self):
        fixture, prompt = self.session()
        f, journal, root, held, wanted, _, _, _ = fixture
        result = held.consume_first_prompt(root, wanted, prompt, f.http)
        self.assertTrue(result["claimed"])
        self.assertFalse(result["native_grant"])
        # A lost response/checkpoint must never produce a second first-use grant.
        journal.record(prompt["run_id"], "effect_attempt", {"operation": prompt})
        repeat = held.consume_first_prompt(root, wanted, prompt, f.http)
        self.assertFalse(repeat["claimed"])
        self.assertTrue(repeat["must_reconcile"])
        journal.record_launch(prompt["run_id"], prompt["intent"], "ses_service", "turn_service")
        self.assertFalse(held.consume_first_prompt(root, wanted, prompt, f.http)["claimed"])
        for table in ("aggregate_permit_consumptions", "aggregate_first_prompts"):
            self.assertEqual(
                journal.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 1
            )

    def test_prompt_requires_original_claim_and_recorded_session(self):
        f, journal, root, held, wanted, operation, _, _ = self.permit()
        prompt = {**operation, "kind": "prompt"}
        journal.record(operation["run_id"], "effect_attempt", {"operation": prompt})
        with self.assertRaisesRegex(Denied, "requires_session_claim"):
            held.consume_first_prompt(root, wanted, prompt, f.http)

    def test_negatively_proven_session_attempt_cannot_authorize_prompt(self):
        fixture, prompt = self.session()
        f, journal, root, held, wanted, operation, _, _ = fixture
        journal.record(operation["run_id"], "effect_not_started", {"operation": operation})
        journal.record(operation["run_id"], "effect_attempt", {"operation": prompt})
        with self.assertRaisesRegex(Denied, "prompt_dispatch_differ"):
            held.consume_first_prompt(root, wanted, prompt, f.http)

    def test_stop_and_changed_session_during_checkpoint_block_prompt(self):
        for change in ("stop", "session"):
            with self.subTest(change=change):
                fixture, prompt = self.session()
                f, journal, root, held, wanted, operation, publish, cmd = fixture
                real_tick = bindings.durable_tick

                def tick(
                    *args,
                    real_tick=real_tick,
                    change=change,
                    publish=publish,
                    cmd=cmd,
                    journal=journal,
                    operation=operation,
                ):
                    result = real_tick(*args)
                    if change == "stop":
                        publish(cmd("stop"))
                    else:
                        journal.record(
                            operation["run_id"],
                            "session_created",
                            {"intent": operation["intent"], "session_id": "ses_other"},
                        )
                    return result

                with patch.object(bindings, "durable_tick", side_effect=tick):
                    with self.assertRaises(Denied):
                        held.consume_first_prompt(root, wanted, prompt, f.http)

    def test_failed_prompt_checkpoint_retains_one_time_claim(self):
        fixture, prompt = self.session()
        f, journal, root, held, wanted, _, _, _ = fixture
        with patch.object(bindings, "durable_tick", side_effect=RuntimeError("checkpoint")):
            with self.assertRaisesRegex(RuntimeError, "checkpoint"):
                held.consume_first_prompt(root, wanted, prompt, f.http)
        self.assertFalse(held.consume_first_prompt(root, wanted, prompt, f.http)["claimed"])

    def test_prompt_launch_or_additional_attempt_during_final_read_blocks(self):
        fixture, prompt = self.session()
        f, journal, root, held, wanted, operation, _, _ = fixture
        real_read = native_reply.current_permit
        reads = 0

        def read(*args):
            nonlocal reads
            result = real_read(*args)
            reads += 1
            if reads == 2:
                journal.record_launch(
                    operation["run_id"], operation["intent"], "ses_service", "turn_service"
                )
            return result

        with patch.object(native_reply, "current_permit", side_effect=read):
            with self.assertRaises(Denied):
                held.consume_first_prompt(root, wanted, prompt, f.http)

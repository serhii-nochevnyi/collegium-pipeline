"""Signed cold import of interrupted session phases never replays their mutations."""

import copy
import unittest

import test_recovery

from collegium_pipeline.continuation_recovery import pending
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.session_effort import SessionContinuations


class PowerLoss(BaseException):
    pass


class ContinuationRecoveryTests(unittest.TestCase):
    def test_both_checkpoint_phases_restore_original_claim_and_repeat_without_mutation(self):
        for phase in ("session_update", "prompt"):
            with self.subTest(phase=phase):
                f = test_recovery.RecoveryTests()
                f.setUp()
                self.addCleanup(f.tearDown)
                original = f.http
                original.sessions.append(
                    {
                        "id": "ses_known",
                        "status": "idle",
                        "agent_id": f.binding.agent_id,
                        "project_id": f.binding.project_id,
                        "runtime": f.binding.runtime,
                        "harness": f.binding.harness,
                        "environment_id": f.binding.environment_id,
                    }
                )
                original.turns.append(
                    {"id": "run_turn", "session_id": "ses_known", "status": "completed"}
                )

                class Api:
                    def __init__(self, original, binding):
                        self.calls, self.mutations = [], []
                        self.original, self.harness = original, binding.harness

                    def request(self, method, path, payload=None, **kwargs):
                        self.calls.append((method, path))
                        if "/capabilities?" in path:
                            return {
                                "session_effort": True,
                                "harnesses": [{"name": self.harness, "effort": True}],
                            }, {}
                        if method == "PATCH":
                            self.mutations.append((method, path, payload))
                            return {"effort": payload["effort"], "applies_from": "next_message"}, {}
                        if method != "GET":
                            raise AssertionError("Interrupted prompt must never be resubmitted")
                        return self.original.request(method, path, payload, **kwargs)

                api = Api(original, f.binding)
                f.http = api

                def checkpoint(operation, fixture=f, stop_phase=phase):
                    fixture.write.save(operation)
                    if (
                        operation.get("kind") == "session_continue"
                        and operation.get("phase") == stop_phase
                    ):
                        raise PowerLoss()

                f.journal.before_effect = checkpoint
                args = (
                    f.root,
                    "ses_known",
                    "run_turn",
                    "Continue the same work",
                    None if phase == "prompt" else f.binding.selection.effort,
                    "resume_original",
                )
                with self.assertRaises(PowerLoss):
                    SessionContinuations(api, f.binding).send(f.journal, *args)
                _, value = f.store.get()
                operation = value["operation"]
                self.assertEqual(operation["phase"], phase)
                before = copy.deepcopy(api.mutations)
                f.lose_snapshot()
                restored = f.restore()
                self.assertEqual(restored["external_mutations"], 0)
                self.assertEqual(len(restored["continuations"]), 1)
                self.assertEqual(restored["continuations"][0]["state"], "reconciling")
                self.assertEqual(restored["continuations"][0]["phase"], phase)
                row = f.journal.connection.execute(
                    "SELECT * FROM session_continuations WHERE id='resume_original'"
                ).fetchone()
                self.assertEqual(row["phase"], "reconciling_" + phase)
                self.assertIsNone(row["turn_id"])
                self.assertEqual(
                    f.journal.connection.execute(
                        "SELECT operation_id FROM session_continuation_claims "
                        "WHERE session_id='ses_known'"
                    ).fetchone()[0],
                    "resume_original",
                )
                calls = len(api.calls)
                with self.assertRaisesRegex(PolicyError, "requires reconciliation"):
                    SessionContinuations(api, f.binding).send(f.journal, *args)
                self.assertEqual(len(api.calls), calls)
                self.assertEqual(api.mutations, before)
                with self.assertRaises(PolicyError):
                    pending(
                        f.journal,
                        {
                            **operation,
                            "phase": "prompt" if phase == "session_update" else "session_update",
                        },
                    )
                again = f.restore()
                self.assertTrue(again["already_imported"])
                self.assertEqual(again["continuations"], restored["continuations"])
                self.assertEqual(api.mutations, before)

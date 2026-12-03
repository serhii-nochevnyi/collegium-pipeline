"""Continuation durability and admission boundaries; no effort behavior probes."""

import json
import tempfile
import unittest
from pathlib import Path

from test_session_effort import Api

from collegium_pipeline.domain import Selection, Task
from collegium_pipeline.platform import WorkerBinding, agent_digest
from collegium_pipeline.session_effort import SessionContinuations
from collegium_pipeline.store import CheckpointError, Journal
from scripts.aggregate.admission import require_fresh_registration
from scripts.aggregate.ledger import Denied


class ContinuationJournalTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "journal.sqlite3"
        self.journal = Journal(self.path)
        self.addCleanup(lambda: self.journal.close())
        self.root = self.journal.admit(
            Task("text", "continuation", "org/repo", "Run", "Next"), "a" * 64
        )
        self.api = Api()
        self.binding = WorkerBinding(
            "agent_b",
            "p",
            "r",
            "base",
            "sonnet",
            Selection("researcher", "sonnet", "low", "base"),
            agent_digest(self.api.agent),
            "claude-code",
            "private",
        )
        self.adapter = SessionContinuations(self.api, self.binding)

    def send(self):
        return self.adapter.send(
            self.journal, self.root, "ses_b", "run_prev", "Continue the same task", None, "next_one"
        )

    def test_checkpoint_precedes_each_mutation_and_persists_positive_turn(self):
        seen = []

        def checkpoint(operation):
            row = self.journal.connection.execute(
                "SELECT request,phase,turn_id FROM session_continuations WHERE id='next_one'"
            ).fetchone()
            writes = [c[0] for c in self.api.calls if c[0] in {"PATCH", "POST"}]
            seen.append((operation, dict(row), writes))

        self.journal.before_effect = checkpoint
        result = self.send()
        self.assertEqual(
            [x[0]["kind"] for x in seen], ["session_continue", "session_continue", "tick"]
        )
        self.assertEqual([x[2] for x in seen], [[], ["PATCH"], ["PATCH", "POST"]])
        self.assertEqual([x[1]["phase"] for x in seen], ["effort", "message", "sent"])
        self.assertEqual(seen[-1][1]["turn_id"], result["turn_id"])
        self.assertEqual(seen[0][0]["request_digest"], seen[1][0]["request_digest"])
        self.assertEqual(json.loads(seen[0][1]["request"])["session_id"], "ses_b")
        before = len(self.api.calls)
        self.assertTrue(self.send()["replayed"])
        self.assertEqual(len(self.api.calls), before)
        self.assertFalse(any(c[0] == "POST" and c[1] == "/session" for c in self.api.calls))

    def test_interruption_before_prompt_resumes_recorded_session_without_new_update(self):
        def checkpoint(operation):
            if operation.get("phase") == "prompt":
                raise OSError("service checkpoint interruption")

        self.journal.before_effect = checkpoint
        with self.assertRaises(CheckpointError):
            self.send()
        self.assertEqual([c[0] for c in self.api.calls if c[0] != "GET"], ["PATCH"])
        self.journal.close()
        self.journal = Journal(self.path)
        self.journal.before_effect = lambda _: None
        result = self.send()
        self.assertEqual(result["session_id"], "ses_b")
        self.assertEqual([c[0] for c in self.api.calls if c[0] != "GET"], ["PATCH", "POST"])

    def test_aggregate_cannot_bypass_checkpoint_or_adopt_legacy_continuation(self):
        self.journal.aggregate_policy_required = True
        with self.assertRaisesRegex(CheckpointError, "verified native controller"):
            self.send()
        self.assertFalse(any(c[0] in {"PATCH", "POST"} for c in self.api.calls))
        with self.assertRaisesRegex(Denied, "legacy_root_requires_migration"):
            require_fresh_registration(self.journal, self.root)

"""Session-level effort is opt-in, pinned per turn and never rewrites agent defaults."""

import copy
import json
import tempfile
import unittest
from pathlib import Path

from collegium_pipeline.domain import PolicyError, Selection, Task
from collegium_pipeline.effort import CLAUDE_PROBE_COMMAND, runtime_evidence
from collegium_pipeline.platform import Collegium, WorkerBinding, agent_digest
from collegium_pipeline.session_effort import SessionContinuations, turn_evidence
from collegium_pipeline.store import Journal
from collegium_pipeline.transport import RemoteError


class Api:
    def __init__(self):
        self.agent = {
            "id": "agent_b",
            "project_id": "p",
            "model": "sonnet",
            "runtime": "r",
            "harness": "claude-code",
            "model_connection_id": "private",
            "config": {"effort": "low"},
        }
        self.session = {
            "id": "ses_b",
            "agent_id": "agent_b",
            "project_id": "p",
            "runtime": "r",
            "harness": "claude-code",
            "environment_id": "base",
            "status": "idle",
            "effort": "low",
        }
        self.turns = [{"id": "run_prev", "session_id": "ses_b", "status": "completed"}]
        self.supported, self.lose = True, False
        self.calls, self.sent = [], {}

    def request(self, method, path, payload=None, **kwargs):
        self.calls.append((method, path, payload))
        if "/capabilities?" in path:
            return {
                "session_effort": self.supported,
                "harnesses": [{"name": "claude-code", "effort": True}],
            }, {}
        if path.startswith("/api/agents/agent_b/runs"):
            return {"runs": self.turns}, {}
        if path == "/api/agents/agent_b":
            return self.agent, {}
        if method == "PATCH":
            self.session["effort"] = payload["effort"]
            return {"effort": payload["effort"], "applies_from": "next_message"}, {}
        if method == "POST" and path == "/session":
            return {"id": "ses_b"}, {}
        if method == "POST":
            key = kwargs["headers"]["Idempotency-Key"]
            self.sent.setdefault(key, {"turn_id": "run_next"})
            if self.lose:
                self.lose = False
                raise RemoteError("Accepted reply lost", unknown_outcome=True)
            return self.sent[key], {}
        if "/turns/" in path:
            return self.turns[-1], {}
        return self.session, {}


class SessionEffortTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = Journal(Path(self.tmp.name) / "journal.sqlite3")
        self.root = self.journal.admit(
            Task("text", "effort", "owner/repo", "Test", "Read only"),
            "a" * 64,
            purpose="calibration",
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

    def tearDown(self):
        self.journal.close()
        self.tmp.cleanup()

    def send(self, prompt="remember context", effort="high", operation="op_one"):
        return self.adapter.send(
            self.journal, self.root, "ses_b", "run_prev", prompt, effort, operation
        )

    def test_same_session_set_then_send_and_completed_replay_has_no_writes(self):
        result = self.send()
        before = len(self.api.calls)
        self.assertEqual(self.send()["turn_id"], result["turn_id"])
        self.assertEqual(len(self.api.calls), before)
        self.assertEqual(self.api.agent["config"]["effort"], "low")
        self.assertEqual(self.api.session["effort"], "high")
        self.assertFalse(any(c[1] == "/session" for c in self.api.calls))

    def test_unknown_reply_reuses_original_key_without_reapplying_effort(self):
        self.api.lose = True
        with self.assertRaises(RemoteError):
            self.send()
        self.assertEqual(self.send()["turn_id"], "run_next")
        self.assertEqual(len(self.api.sent), 1)
        self.assertEqual(sum(c[0] == "PATCH" for c in self.api.calls), 1)
        with self.assertRaises(PolicyError):
            self.send(effort="low")

    def test_unsupported_runtime_or_other_session_scope_cannot_patch_or_send(self):
        self.api.supported = False
        with self.assertRaises(PolicyError):
            self.send()
        self.assertFalse(any(c[0] in {"PATCH", "POST"} for c in self.api.calls))
        self.api.supported = True
        self.api.session["project_id"] = "another"
        with self.assertRaises(PolicyError):
            self.send()

    def test_stale_anchor_and_unresolved_competing_operation_refuse_new_message(self):
        self.api.turns.insert(0, {"id": "run_newer", "session_id": "ses_b"})
        with self.assertRaisesRegex(PolicyError, "latest"):
            self.send()
        self.api.turns.pop(0)
        self.api.lose = True
        with self.assertRaises(RemoteError):
            self.send()
        with self.assertRaisesRegex(PolicyError, "unresolved"):
            self.send(operation="op_two")

    def test_session_create_field_is_opt_in_and_capability_checked(self):
        Collegium(self.api).dispatch(
            self.journal,
            self.root,
            0,
            binding=self.binding,
            selection=self.binding.selection,
            prompt="test",
            execution_enabled=True,
            session_owned_effort=True,
        )
        created = next(c[2] for c in self.api.calls if c[:2] == ("POST", "/session"))
        self.assertEqual(created["effort"], "low")

    def observation(self):
        def frame(n, effort):
            trace = str(n) * 32
            return [
                {"type": "user.message", "traceparent": "00-" + trace + "-" + "a" * 16 + "-01"},
                {
                    "type": "session.status_running",
                    "execution_id": "exec" + str(n),
                    "effort": effort,
                },
                {
                    "type": "agent.tool_use",
                    "id": "use" + str(n),
                    "tool_use_id": "tool" + str(n),
                    "name": "Bash",
                    "input": {"command": CLAUDE_PROBE_COMMAND},
                },
                {
                    "type": "agent.tool_result",
                    "id": "result" + str(n),
                    "tool_use_id": "tool" + str(n),
                    "is_error": False,
                    "content": "COLLEGIUM_RUNTIME_PROBE="
                    + json.dumps(
                        [
                            {
                                "pid": n * 10,
                                "harness": "claude-code",
                                "model": "sonnet",
                                "effort": effort,
                            }
                        ]
                    ),
                },
                {
                    "type": "session.status_idle",
                    "execution_id": "exec" + str(n),
                    "usage": {"models": {"claude-sonnet-5-5": {}}},
                },
            ]

        return {
            "session": self.api.session,
            "turn": {
                "id": "run_high",
                "session_id": "ses_b",
                "trace_id": "2" * 32,
                "status": "completed",
                "cut_off": False,
                "error": None,
            },
            "events": frame(1, "low") + frame(2, "high") + frame(3, "low"),
            "effort_stamps": {
                "turns": [
                    {
                        "execution_id": "exec2",
                        "effort": {"level": "high", "sent": "high", "source": "session"},
                    }
                ]
            },
        }

    def test_turn_scope_uses_historical_pin_echo_and_probe_even_after_effort_changes(self):
        observed = self.observation()
        proof = turn_evidence(observed, self.binding, "high")
        self.assertEqual(proof["process_id"], 20)
        self.assertEqual(proof["echo"], "high")
        # Existing stage acceptance still refuses reused sessions.
        observed["session"]["harness_release"] = "claude-code-test"
        with self.assertRaisesRegex(PolicyError, "fresh single-turn"):
            runtime_evidence(observed, self.binding, session_id="ses_b", turn_id="run_high")

    def test_pin_echo_process_and_continuity_mismatch_cannot_pass(self):
        for kind in ["pin", "echo", "lost", "probe", "model"]:
            observed = copy.deepcopy(self.observation())
            if kind == "pin":
                observed["effort_stamps"]["turns"][0]["effort"]["level"] = "low"
            if kind == "echo":
                observed["events"][6]["effort"] = "low"
            if kind == "lost":
                observed["events"][6]["conversation_lost"] = True
            if kind == "probe":
                observed["events"][8]["content"] = observed["events"][3]["content"]
            if kind == "model":
                observed["events"][9]["usage"]["models"] = {"other": {}}
            with self.subTest(kind=kind), self.assertRaises(PolicyError):
                turn_evidence(observed, self.binding, "high")

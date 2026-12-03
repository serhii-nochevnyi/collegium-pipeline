"""Opt-in ADR0077 continuation of an existing session; legacy workers stay fresh."""

import json
import re
from urllib.parse import quote

from .domain import PolicyError, digest
from .platform import agent_digest

LEVELS = {"low", "medium", "high", "xhigh", "max"}


class SessionContinuations:
    def __init__(self, http, binding):
        self.http, self.binding = http, binding

    def capability(self):
        b = self.binding
        caps, _ = self.http.request(
            "GET",
            "/api/runtime-harnesses/"
            + quote(b.runtime, safe="")
            + "/capabilities?project="
            + quote(b.project_id, safe=""),
        )
        harness = next((h for h in caps.get("harnesses", []) if h["name"] == b.harness), {})
        if caps.get("session_effort") is not True or harness.get("effort") is not True:
            raise PolicyError("Runtime/harness does not advertise session-owned effort")
        return caps

    def scope(self, session_id):
        self.capability()
        b = self.binding
        agent, _ = self.http.request("GET", "/api/agents/" + b.agent_id)
        if agent_digest(agent) != b.approved_agent_digest:
            raise PolicyError("Continuation agent configuration changed")
        session, _ = self.http.request("GET", "/session/" + quote(session_id, safe=""))
        for key, expected in {
            "agent_id": b.agent_id,
            "project_id": b.project_id,
            "runtime": b.runtime,
            "harness": b.harness,
            "environment_id": b.environment_id,
        }.items():
            if session.get(key) != expected:
                raise PolicyError("Continuation session leaves its pinned scope")
        return session

    def observe(self, session_id, turn_id):
        from .platform import Collegium

        value = Collegium(self.http).observations(session_id, turn_id)
        stamps, _ = self.http.request("GET", "/session/" + quote(session_id, safe="") + "/efforts")
        value["effort_stamps"] = stamps
        return value

    def send(self, journal, root, session_id, previous_turn_id, prompt, effort, operation_id):
        if effort is not None and effort not in LEVELS:
            raise PolicyError("Invalid explicit session effort")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", operation_id) or not prompt.strip():
            raise PolicyError("Continuation needs a stable operation ID and prompt")
        b = self.binding
        request = {
            "session_id": session_id,
            "previous_turn_id": previous_turn_id,
            "prompt": prompt,
            "effort": effort,
            "binding": b.approved_agent_digest,
        }
        journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS session_continuations "
            "(id TEXT PRIMARY KEY, root TEXT NOT NULL, request TEXT NOT NULL, "
            "phase TEXT NOT NULL, turn_id TEXT)"
        )
        journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS session_continuation_claims "
            "(session_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL)"
        )
        encoded = json.dumps(request, sort_keys=True)
        row = journal.connection.execute(
            "SELECT * FROM session_continuations WHERE id=?", (operation_id,)
        ).fetchone()
        if row and (row["root"] != root or row["request"] != encoded):
            raise PolicyError("Continuation intent changed; do not reuse its identity")
        if row and row["turn_id"]:
            journal.checkpoint({"kind": "tick", "run_id": root})
            return {"session_id": session_id, "turn_id": row["turn_id"], "replayed": True}
        if row and row["phase"] not in {"effort", "message"}:
            raise PolicyError("Continuation requires reconciliation; no automatic replay")
        session = self.scope(session_id)
        prior, _ = self.http.request(
            "GET", "/session/" + quote(session_id, safe="") + "/turns/" + previous_turn_id
        )
        if (
            prior.get("id") != previous_turn_id
            or prior.get("session_id") != session_id
            or prior.get("status") != "completed"
        ):
            raise PolicyError("Previous session turn is not a confirmed completed anchor")
        if not row:
            if session.get("status") not in {"idle", "completed"}:
                raise PolicyError("Continuation waits for the prior turn to finish")
            turns, _ = self.http.request("GET", "/api/agents/" + b.agent_id + "/runs?limit=100")
            latest = next((t for t in turns["runs"] if t.get("session_id") == session_id), None)
            if not latest or latest["id"] != previous_turn_id:
                raise PolicyError("Continuation anchor is no longer the session's latest turn")
            with journal.transaction():
                owner = journal.connection.execute(
                    "SELECT operation_id FROM session_continuation_claims WHERE session_id=?",
                    (session_id,),
                ).fetchone()
                if owner and owner[0] != operation_id:
                    raise PolicyError("An unresolved continuation owns this session")
                journal.connection.execute(
                    "INSERT OR IGNORE INTO session_continuation_claims VALUES(?,?)",
                    (session_id, operation_id),
                )
                journal.connection.execute(
                    "INSERT INTO session_continuations VALUES(?,?,?,'effort',NULL)",
                    (operation_id, root, encoded),
                )
                journal._event(
                    root,
                    "session_continuation_intent",
                    {
                        "operation_id": operation_id,
                        "request_digest": digest(request),
                    },
                )
            phase = "effort"
        else:
            phase = row["phase"]
        operation = {
            "kind": "session_continue",
            "run_id": root,
            "operation_id": operation_id,
            "request_digest": digest(request),
        }
        if phase == "effort":
            journal.checkpoint({**operation, "phase": "session_update"})
            changed, _ = self.http.request(
                "PATCH", "/session/" + quote(session_id, safe=""), {"effort": effort}
            )
            if changed.get("effort") != effort or changed.get("applies_from") != "next_message":
                raise PolicyError("Session effort update was not acknowledged")
            with journal.transaction():
                journal.connection.execute(
                    "UPDATE session_continuations SET phase='message' WHERE id=?", (operation_id,)
                )
        # An uncertain response repeats only the original, documented idempotency key
        # in the same session. It never creates a session or reapplies a later effort.
        journal.checkpoint({**operation, "phase": "prompt"})
        started, _ = self.http.request(
            "POST",
            "/session/" + quote(session_id, safe="") + "/prompt_async",
            {"parts": [{"type": "text", "text": prompt}], "model": {"modelID": b.api_model}},
            headers={"Idempotency-Key": operation_id},
        )
        turn = started.get("turn_id")
        if not isinstance(turn, str) or not turn:
            raise PolicyError("Continuation response omitted its turn identity")
        with journal.transaction():
            journal.connection.execute(
                "UPDATE session_continuations SET phase='sent',turn_id=? WHERE id=?",
                (turn, operation_id),
            )
            journal.connection.execute(
                "DELETE FROM session_continuation_claims WHERE session_id=? AND operation_id=?",
                (session_id, operation_id),
            )
            journal._event(
                root,
                "session_continued",
                {
                    "operation_id": operation_id,
                    "session_id": session_id,
                    "turn_id": turn,
                    "effort": effort,
                },
            )
        journal.checkpoint({"kind": "tick", "run_id": root})
        return {"session_id": session_id, "turn_id": turn, "replayed": False}


def turn_evidence(
    observed, binding, requested_effort, *, expected_source="session", usage_mode=None
):
    """Correlate this turn's immutable pin, echo and process; never whole-session tools."""
    from .effort import parse_probe, probe_command, tool_result

    session, turn, events = observed["session"], observed["turn"], observed["events"]
    if (
        requested_effort not in LEVELS
        or turn.get("status") != "completed"
        or (
            turn.get("session_id") != session.get("id")
            or session.get("agent_id") != binding.agent_id
            or session.get("project_id") != binding.project_id
            or session.get("runtime") != binding.runtime
            or session.get("harness") != binding.harness
            or turn.get("cut_off") is not False
            or turn.get("error") is not None
        )
    ):
        raise PolicyError("Continuation turn/session identity or terminal status differs")
    trace = turn.get("trace_id")
    users = [
        n
        for n, e in enumerate(events)
        if e.get("type") == "user.message"
        and trace
        and e.get("traceparent", "").startswith("00-" + trace + "-")
    ]
    if len(users) != 1:
        raise PolicyError("Continuation trace is missing or ambiguous")
    start = users[0]
    running = next(
        (
            n
            for n in range(start + 1, len(events))
            if events[n].get("type") == "session.status_running"
        ),
        None,
    )
    if running is None:
        raise PolicyError("Continuation lacks runtime start echo")
    execution = events[running].get("execution_id")
    end = next(
        (
            n
            for n in range(running + 1, len(events))
            if events[n].get("type") == "session.status_idle"
            and events[n].get("execution_id") == execution
        ),
        None,
    )
    if not execution or end is None:
        raise PolicyError("Continuation lacks a correlated runtime end")
    scoped = events[start : end + 1]
    if sum(e.get("type") == "user.message" for e in scoped) != 1 or any(
        e.get("conversation_lost") is True for e in scoped
    ):
        raise PolicyError("Continuation lost conversation or interleaved another message")
    stamps = [
        s["effort"]
        for s in observed.get("effort_stamps", {}).get("turns", [])
        if s.get("execution_id") == execution
    ]
    if len(stamps) != 1:
        raise PolicyError("Continuation lacks one immutable native effort stamp")
    pin = stamps[0]
    if (
        pin.get("level") != requested_effort
        or pin.get("sent") != requested_effort
        or (events[running].get("effort") != requested_effort)
        or pin.get("source") not in {expected_source, None}
    ):
        raise PolicyError("Requested, pinned and applied session effort differ")
    frame = {**observed, "events": scoped}
    use, result = tool_result(
        frame, probe_command(binding.harness), index=0, harness=binding.harness
    )
    process = parse_probe(result.get("output", ""), harness=binding.harness)
    if process["effort"] != requested_effort or process["model"] != binding.api_model:
        raise PolicyError("Continuation process model/effort differs")
    if any(
        e.get("parent_tool_use_id")
        or (e.get("type") == "agent.tool_use" and e.get("name") in {"Agent", "Task", "Workflow"})
        for e in scoped
    ):
        raise PolicyError("Continuation worker delegated outside its budget")
    served = None
    if binding.harness == "claude-code":
        from .effort import CLAUDE_EFFORT_LEVELS

        models = events[end].get("usage", {}).get("models", {})
        if not isinstance(models, dict) or len(models) != 1:
            raise PolicyError("Continuation served-model telemetry is ambiguous")
        served = next(iter(models))
        model_name = served.split("/")[-1]
        alias = binding.api_model.split("/")[-1]
        matches = (
            model_name == alias
            if alias.startswith("claude-")
            else model_name.startswith("claude-" + alias + "-")
        )
        if not matches or requested_effort not in CLAUDE_EFFORT_LEVELS.get(model_name, set()):
            raise PolicyError("Continuation served model/effort is not approved")
    keys = (
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
    )
    usage = events[end].get("usage", {})
    previous = next(
        (
            e.get("usage", {})
            for e in reversed(events[:start])
            if e.get("type") == "session.status_idle"
        ),
        {},
    )
    counters = {k: usage.get(k, 0) for k in keys}
    before = {k: previous.get(k, 0) for k in keys}
    usage_verified = (
        usage_mode == "session_cumulative"
        and all(
            type(counters[k]) is int and type(before[k]) is int and counters[k] >= before[k] >= 0
            for k in keys
        )
        and all(k in usage for k in keys[:2])
    )
    return {
        "session_id": session["id"],
        "turn_id": turn["id"],
        "execution_id": execution,
        "requested_effort": requested_effort,
        "pin": pin,
        "echo": events[running]["effort"],
        "process_id": process["pid"],
        "process_effort": process["effort"],
        "process_model": process["model"],
        "served_model": served,
        "probe_tool_use_id": use["tool_use_id"],
        "conversation_lost": False,
        "usage_verified": usage_verified,
        "observed_token_delta": sum(counters[k] - before[k] for k in keys)
        if usage_verified
        else None,
    }

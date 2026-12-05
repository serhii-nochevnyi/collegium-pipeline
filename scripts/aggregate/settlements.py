"""Positive settlement facts from a verified source journal and exact DEV turn."""

import json
import re

from .ledger import Denied, digest, uint


def events(connection, root):
    return [
        {"sequence": seq, "kind": kind, "data": json.loads(data)}
        for seq, kind, data in connection.execute(
            "SELECT sequence,kind,data FROM events WHERE run_id=? ORDER BY sequence", (root,)
        )
    ]


def single(rows, reason):
    if len(rows) != 1:
        raise Denied(reason)
    return rows[0]


def tokens(usage):
    """Normalize cache-inclusive OpenAI vs cache-exclusive Anthropic counters once."""
    if not isinstance(usage, dict):
        raise Denied("terminal_usage_unknown")
    names = (
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "cache_write_input_tokens",
    )
    if any(not uint(usage[n]) for n in names if n in usage) or any(
        n not in usage for n in names[:2]
    ):
        raise Denied("terminal_usage_unknown")
    created = usage.get("cache_creation_input_tokens", usage.get("cache_write_input_tokens", 0))
    if (
        "cache_creation_input_tokens" in usage
        and "cache_write_input_tokens" in usage
        and usage["cache_creation_input_tokens"] != usage["cache_write_input_tokens"]
    ):
        raise Denied("terminal_usage_unknown")
    read = usage.get("cache_read_input_tokens", 0)
    if "cached_input_tokens" in usage:
        cached = usage["cached_input_tokens"]
        if cached > usage["input_tokens"] or (
            "cache_read_input_tokens" in usage and read != cached
        ):
            raise Denied("terminal_usage_unknown")
        read = 0  # Already included in OpenAI input_tokens.
    total = usage["input_tokens"] + usage["output_tokens"] + read + created
    if not uint(total):
        raise Denied("terminal_usage_unknown")
    return total


def job_dispatch(connection, job, before):
    rows = events(connection, job)
    requests = [r for r in rows if r["kind"] == "dispatch_request"]
    request = single(requests, "settlement_dispatch_ambiguous")
    if request["sequence"] >= before:
        raise Denied("settlement_fact_after_command")
    data = request["data"]
    binding = data.get("request", {}).get("binding")
    if not isinstance(binding, dict) or not isinstance(data.get("intent"), str):
        raise Denied("settlement_dispatch_differ")
    return rows, data, binding


def read_paid_usage(connection, root, job, before, source, http):
    """Derive exact native tokens; neither task input nor a cached total is usage."""
    rows, request, binding = job_dispatch(connection, job, before)
    launch = single([r for r in rows if r["kind"] == "launched"], "settlement_launch_ambiguous")
    value = launch["data"]
    if launch["sequence"] >= before or value.get("intent") != request["intent"]:
        raise Denied("settlement_launch_differ")
    session_id, turn_id = value.get("session_id"), value.get("turn_id")
    if any(
        not isinstance(x, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", x)
        for x in (session_id, turn_id)
    ):
        raise Denied("settlement_launch_differ")
    path = "/session/" + session_id
    session, _ = http.request("GET", path)
    turn, _ = http.request("GET", path + "/turns/" + turn_id)
    if (
        binding.get("project_id") != source["project_id"]
        or session.get("id") != session_id
        or session.get("agent_id") != binding.get("agent_id")
        or session.get("project_id") != source["project_id"]
        or any(session.get(k) != binding.get(k) for k in ("runtime", "harness"))
        or turn.get("id") != turn_id
        or turn.get("session_id") != session_id
        or turn.get("status") not in {"completed", "failed", "cancelled"}
        or not turn.get("finished_at")
    ):
        raise Denied("settlement_native_turn_differ")
    history, _ = http.request("GET", path + "/runtime_events/list")
    data = history.get("data")
    trace = turn.get("trace_id")
    if (
        history.get("has_more") is not False
        or not isinstance(data, list)
        or any(not isinstance(e, dict) for e in data)
        or not isinstance(trace, str)
        or not re.fullmatch(r"[a-f0-9]{32}", trace)
    ):
        raise Denied("settlement_turn_history_incomplete")
    start = single(
        [
            n
            for n, e in enumerate(data)
            if e.get("type") == "user.message"
            and isinstance(e.get("traceparent"), str)
            and re.fullmatch(r"00-" + trace + r"-[a-f0-9]{16}-[a-f0-9]{2}", e["traceparent"])
        ],
        "settlement_turn_trace_ambiguous",
    )
    end = next(
        (n for n in range(start + 1, len(data)) if data[n].get("type") == "user.message"), len(data)
    )
    span = data[start:end]
    running = single(
        [e for e in span if e.get("type") == "session.status_running"],
        "settlement_execution_ambiguous",
    )
    execution = running.get("execution_id")
    if not isinstance(execution, str) or not execution:
        raise Denied("settlement_execution_ambiguous")
    idle = single(
        [
            e
            for e in span
            if e.get("type") == "session.status_idle" and e.get("execution_id") == execution
        ],
        "settlement_terminal_usage_missing",
    )
    actual = tokens(idle.get("usage"))
    again, _ = http.request("GET", path + "/turns/" + turn_id)
    if again != turn:
        raise Denied("settlement_turn_changed")
    return {
        "kind": "native_turn_usage",
        "root": root,
        "job": job,
        "session_id": session_id,
        "turn_id": turn_id,
        "execution_id": execution,
        "tokens": actual,
        "billed_cost_usd": None,
        "observation_digest": digest({"session": session, "turn": turn, "span": span}),
    }


def paid_usage(connection, command, root, before, source, http):
    proof = read_paid_usage(connection, root, command["arguments"]["job"], before, source, http)
    if proof["tokens"] != command["arguments"]["tokens"]:
        raise Denied("settlement_usage_claim_differ")
    return proof


def prepared_job(connection, command, before, *, history=None):
    """The native ledger must additionally verify the job is still unsubmitted."""
    from types import SimpleNamespace

    from . import consumption
    from .admission import job_stage

    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_steps'"
    ).fetchone():
        raise Denied("prepared_retirement_original_missing")
    root, job = (command["arguments"][k] for k in ("root", "job"))
    worker = connection.execute(
        "SELECT source_id,config_digest,pending_intent FROM runs WHERE id=?", (job,)
    ).fetchone()
    parent = connection.execute("SELECT config_digest FROM runs WHERE id=?", (root,)).fetchone()
    stops = [
        e
        for e in events(connection, root)
        if e["kind"] == "manual_shutdown"
        and e["data"].get("mode") in {"cancel", "drain"}
        and e["sequence"] < before
    ]
    if (
        not worker
        or not parent
        or not worker[0].startswith(root + ":")
        or worker[1] != parent[0]
        or worker[2] is not None
        or not stops
        or any(e["kind"] not in {"admitted", "job_started"} for e in events(connection, job))
        or connection.execute(
            "SELECT 1 FROM aggregate_admission_steps WHERE root=? AND key=?",
            (root, "submit:" + job),
        ).fetchone()
    ):
        raise Denied("prepared_retirement_requires_unsubmitted_shutdown")
    row = connection.execute(
        "SELECT document FROM aggregate_admission_steps WHERE root=? AND key=?",
        (root, "prepare:" + job),
    ).fetchone()
    if row is None:
        raise Denied("prepared_retirement_original_missing")
    phase = json.loads(row[0])
    anchor = connection.execute(
        "SELECT document FROM aggregate_client_binding WHERE id=1"
    ).fetchone()
    reader = SimpleNamespace(
        journal=SimpleNamespace(connection=connection, get=lambda _: {"config_digest": parent[0]}),
        binding=json.loads(anchor[0]),
        writer=command["origin"],
    )
    _, observed = consumption._observed(reader, root, phase["request_digest"], history=history)
    original = observed["request"]["command"]
    if (
        original != phase["command"]
        or original["operation"] != "prepare_job"
        or original["arguments"].get("root") != root
        or original["arguments"].get("job") != job
        or original["arguments"].get("stage") != job_stage(worker[0])
        or json.loads(observed["receipt"])["body"]["result"].get("status") != "prepared"
    ):
        raise Denied("prepared_retirement_original_differ")
    return {
        "kind": "source_prepared_shutdown",
        "root": root,
        "job": job,
        "prepare_request": phase["request_digest"],
        "sequence": stops[-1]["sequence"],
    }


def absent_job(
    connection, command, before, *, permanent_guard=False, history=None, preparing=False
):
    if command["arguments"].get("prepared_only") is True:
        return prepared_job(connection, command, before, history=history)
    job = command["arguments"]["job"]
    rows, request, _ = job_dispatch(connection, job, before)
    if any(r["kind"] == "launched" for r in rows):
        raise Denied("settlement_job_has_launch")
    sessions = [r for r in rows if r["kind"] == "session_created"]
    kind = "prompt" if sessions else "session_create"
    if sessions and (
        len(sessions) != 1
        or sessions[0]["sequence"] >= before
        or sessions[0]["data"].get("intent") != request["intent"]
    ):
        raise Denied("settlement_session_ambiguous")
    operation = {"kind": kind, "run_id": job, "intent": request["intent"]}
    barriers = [
        r
        for r in rows
        if r["kind"] in {"effect_attempt", "effect_not_started"}
        and r["data"].get("operation") == operation
    ]
    if not barriers and sessions:
        from . import job_abandonment

        return job_abandonment.before_prompt(
            connection,
            command,
            request,
            sessions[0],
            before,
            preparing=preparing,
            permanent_guard=permanent_guard,
            history=history,
        )
    prefix = [r for r in barriers if r["sequence"] < before]
    if (
        not prefix
        or barriers[-1]["kind"] != "effect_not_started"
        or len(prefix) % 2
        or len(barriers) % 2
        or any(
            row["kind"] != ("effect_attempt" if n % 2 == 0 else "effect_not_started")
            for n, row in enumerate(barriers)
        )
    ):
        raise Denied("settlement_positive_absence_missing")
    proof = {
        "kind": "source_before_effect_refusal",
        "job": job,
        "operation_digest": digest(operation),
        "sequence": prefix[-1]["sequence"],
    }
    from . import job_abandonment

    proof = job_abandonment.checked(connection, command, request, proof, before, history=history)
    if barriers[-1]["sequence"] >= before and not (
        permanent_guard and proof["kind"] == "source_job_permanent_absence"
    ):
        raise Denied("settlement_positive_absence_missing")
    return proof


def write(connection, command, root, before):
    rows = events(connection, root)
    intent = single([r for r in rows if r["sequence"] == before], "settlement_intent_missing")
    original = intent["data"]["action_digest"]
    matching = [
        r for r in rows if r["kind"] == "broker_intent" and r["data"].get("identity") == original
    ]
    if not matching:
        raise Denied("settlement_write_intent_missing")
    last = matching[-1]
    key = last["data"].get("key")
    if (
        last["sequence"] >= before
        or not isinstance(key, str)
        or any(
            r["kind"] == "broker_intent"
            and r["data"].get("key") == key
            and r["data"].get("identity") != original
            for r in rows
        )
    ):
        raise Denied("settlement_write_identity_differ")
    done = [r for r in rows if r["kind"] == "broker_done" and r["data"].get("key") == key]
    if command["arguments"]["outcome"] == "settled":
        proof = single(done, "settlement_write_not_observed")
        if (
            proof["data"].get("identity") != original
            or not last["sequence"] < proof["sequence"] < before
            or not isinstance(proof["data"].get("result"), dict)
            or not proof["data"]["result"]
        ):
            raise Denied("settlement_write_proof_differ")
        return {
            "kind": "source_broker_observed",
            "action_digest": original,
            "sequence": proof["sequence"],
            "result_digest": digest(proof["data"]["result"]),
        }
    proof = single(
        [
            r
            for r in rows
            if r["kind"] == "broker_not_started"
            and r["data"].get("intent_sequence") == last["sequence"]
        ],
        "settlement_positive_absence_missing",
    )
    if (
        done
        or proof["data"].get("key") != key
        or proof["data"].get("identity") != original
        or not last["sequence"] < proof["sequence"] < before
    ):
        raise Denied("settlement_write_proof_differ")
    for attempted in matching:
        refused = single(
            [
                r
                for r in rows
                if r["kind"] == "broker_not_started"
                and r["data"].get("intent_sequence") == attempted["sequence"]
            ],
            "settlement_earlier_write_unresolved",
        )
        if (
            refused["data"].get("key") != key
            or refused["data"].get("identity") != original
            or not attempted["sequence"] < refused["sequence"] < before
        ):
            raise Denied("settlement_earlier_write_unresolved")
    return {
        "kind": "source_broker_before_effect_refusal",
        "action_digest": original,
        "sequence": proof["sequence"],
    }


def checked(
    connection,
    command,
    root,
    before,
    source,
    http,
    *,
    policy=None,
    authority_binding=None,
    source_code_ref=None,
):
    from . import bindings

    operation = command["operation"]
    history = None
    if (
        operation == "absent_job"
        or operation == "settle_write"
        and command["arguments"]["outcome"] == "absent"
    ) and bindings.has_client_history(connection):
        history = bindings.native_client_history(
            connection, policy, authority_binding, source, source_code_ref, http
        )
    if operation == "usage":
        return paid_usage(connection, command, root, before, source, http)
    if operation == "absent_job":
        contract = source.get("job_abandonment_guard") == {
            "schema_version": "aggregate-job-abandonment/v1",
            "approved_digest": source.get("approved_digest"),
        }
        return absent_job(connection, command, before, permanent_guard=contract, history=history)
    if operation == "settle_write":
        proof = write(connection, command, root, before)
        if command["arguments"]["outcome"] == "absent":
            from .writes import permanent_checked

            if source.get("write_abandonment_guard") != {
                "schema_version": "aggregate-write-retirement/v1",
                "approved_digest": source.get("approved_digest"),
            }:
                raise Denied("settlement_write_guard_required")
            return permanent_checked(
                connection, root, proof["action_digest"], proof, before, source, history=history
            )
        return proof
    return None

"""One-time source claim of a current permit; effect adapters must enforce it.

No external API is called here. Claimed is local first-use evidence, not an
installed effect boundary or an unrestricted worker/session/turn capability.
"""

import json
import re

from . import bindings, native_reply, origin, state_file
from .client_hold import canonical, pending
from .ledger import Denied, digest, encoded, root_id


def _observed(client, root, wanted):
    db = client.journal.connection
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"aggregate_client_requests", "aggregate_client_observations"} <= tables:
        raise Denied("consumption_source_observation_missing")
    row = db.execute(
        "SELECT root,document,state FROM aggregate_client_requests WHERE request_digest=?",
        (wanted,),
    ).fetchone()
    observed = db.execute(
        "SELECT document FROM aggregate_client_observations WHERE request_digest=?", (wanted,)
    ).fetchone()
    if row is None or row[0] != root or row[2] != 2 or observed is None:
        raise Denied("consumption_requires_acknowledged_request")
    document, observation = json.loads(row[1]), json.loads(observed[0])
    if (
        observation["request"] != document["request"]
        or document["request_digest"] != wanted
        or observation["request_digest"] != wanted
        or digest(observation["request"]) != wanted
        or observation["authority_binding"] != client.binding
        or state_file.sha(observation["receipt"].encode()) != observation["receipt_digest"]
        or observation["request"]["root"] != root
        or any(
            observation["request"]["command"]["origin"][k] != client.writer[k]
            for k in ("project_id", "automation_id")
        )
        or document["config_digest"] != client.journal.get(root)["config_digest"]
    ):
        raise Denied("consumption_source_binding_differ")
    return document, observation


def _scope(client, root, document, operation, *, first_prompt=False):
    db = client.journal.connection
    if (
        isinstance(operation, dict)
        and db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='aggregate_job_abandonments'"
        ).fetchone()
        and db.execute(
            "SELECT 1 FROM aggregate_job_abandonments WHERE job=?", (operation.get("run_id"),)
        ).fetchone()
    ):
        raise Denied("aggregate_job_permanently_abandoned")
    if any(e["kind"] == "manual_shutdown" for e in client.journal.events(root)):
        raise Denied("consumption_source_shutdown_requested")
    if not isinstance(operation, dict) or len(encoded(operation)) > 2_100_000:
        raise Denied("consumption_operation_schema")
    if (
        not root_id(operation.get("run_id"))
        or canonical(client.journal, operation["run_id"]) != root
    ):
        raise Denied("consumption_operation_root_differ")
    command = document["request"]["command"]
    kind, identity = command["operation"], command["arguments"].get("identity")
    if kind == "submit_job":
        job = client.journal.get(identity)
        parent = client.journal.get(root)
        continued = not first_prompt and operation.get("kind") == "prompt"
        if continued:
            from . import continuations

            requests = [
                e["data"]["request"]
                for e in client.journal.events(identity)
                if e["kind"] == "dispatch_request"
                and e["data"].get("intent") == operation.get("intent")
            ]
            if len(requests) != 1:
                raise Denied("continuation_dispatch_missing")
            continuations.validate(client, root, identity, requests[0])
        if (
            set(operation) != {"kind", "run_id", "intent"}
            or operation["kind"] != ("prompt" if first_prompt or continued else "session_create")
            or operation["run_id"] != identity
            or not root_id(operation["intent"])
            or client.journal.get(identity)["pending_intent"] != operation["intent"]
            or (job["repository"], job["config_digest"])
            != (parent["repository"], parent["config_digest"])
        ):
            raise Denied("consumption_job_dispatch_differ")
    elif kind == "submit_write":
        if (
            set(operation) != {"kind", "run_id", "key", "operation", "payload"}
            or operation["kind"] != "broker"
            or operation["run_id"] != root
        ):
            raise Denied("consumption_write_descriptor_differ")
        original = digest(
            {
                "run": root,
                "key": operation["key"],
                "operation": operation["operation"],
                "payload": operation["payload"],
            }
        )
        from .writes import guard

        guard(client.journal, root, original)
        if (
            document["action_digest"] != original
            or origin.budget_action(client.policy["epoch"], root, original) != identity
        ):
            raise Denied("consumption_write_identity_differ")
    else:
        raise Denied("consumption_requires_submit_permit")
    if pending(client.journal, root) is not None:
        raise Denied("consumption_root_rpc_still_held")
    events = [
        e
        for e in client.journal.events(operation["run_id"])
        if e["kind"] in {"effect_attempt", "effect_not_started"}
        and e["data"]["operation"].get("kind") != "tick"
    ]
    if (
        not events
        or events[-1]["kind"] != "effect_attempt"
        or events[-1]["data"]["operation"] != operation
    ):
        raise Denied("consumption_requires_current_effect_attempt")
    acknowledged = [
        e["sequence"]
        for e in client.journal.events(root)
        if e["kind"] == "aggregate_ack_confirmed"
        and e["data"].get("request_digest") == document["request_digest"]
    ]
    if not acknowledged or events[-1]["sequence"] <= max(acknowledged):
        raise Denied("consumption_effect_precedes_acknowledged_permit")
    return kind, identity, events


def _prompt_binding(client, root, wanted, operation):
    """The first prompt belongs to the already claimed session creation only.

    These are source journal facts, not proof of the remote session's owner.
    The eventual HTTP adapter must also verify the actual native session.
    """
    db = client.journal.connection
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "aggregate_permit_consumptions" not in tables:
        raise Denied("consumption_prompt_requires_session_claim")
    row = db.execute(
        "SELECT document FROM aggregate_permit_consumptions WHERE kind=? AND identity=?",
        ("submit_job", operation["run_id"]),
    ).fetchone()
    if row is None:
        raise Denied("consumption_prompt_requires_session_claim")
    claim = json.loads(row[0])
    expected = {**operation, "kind": "session_create"}
    if (
        claim["binding"]["root"] != root
        or claim["binding"]["request_digest"] != wanted
        or claim["binding"]["operation_digest"] != digest(expected)
        or claim["binding"]["binding_digest"] != digest(client.binding)
        or claim["binding"]["config_digest"] != client.journal.get(root)["config_digest"]
    ):
        raise Denied("consumption_prompt_session_claim_differ")
    history = client.journal.events(operation["run_id"])
    claims = [
        e
        for e in client.journal.events(root)
        if e["kind"] == "aggregate_permit_consumed" and e["data"] == claim
    ]
    created = [e for e in history if e["kind"] == "session_created"]
    requests = [
        e
        for e in history
        if e["kind"] == "dispatch_request" and e["data"].get("intent") == operation["intent"]
    ]
    intents = [
        e
        for e in history
        if e["kind"] == "dispatch_intent" and e["data"].get("intent") == operation["intent"]
    ]
    launched = [e for e in history if e["kind"] == "launched"]
    if (
        len(created) != 1
        or len(claims) != 1
        or created[0]["data"].get("intent") != operation["intent"]
        or not isinstance(created[0]["data"].get("session_id"), str)
        or not created[0]["data"]["session_id"]
        or created[0]["sequence"] <= claim["attempt_sequence"]
        or created[0]["sequence"] <= claims[0]["sequence"]
        or len(requests) != 1
        or len(intents) != 1
        or (
            len(requests) == 1
            and len(intents) == 1
            and (
                intents[0]["data"].get("request_digest") != digest(requests[0]["data"]["request"])
                or intents[0]["sequence"] >= requests[0]["sequence"]
            )
        )
        or requests[0]["sequence"] >= claim["attempt_sequence"]
        or requests[0]["data"]["request"].get("config") != client.journal.get(root)["config_digest"]
        or any(
            e["kind"] == "effect_not_started"
            and e["sequence"] > claim["attempt_sequence"]
            and e["data"].get("operation") == expected
            for e in history
        )
        or len(launched) > 1
        or any(
            e["data"].get("intent") != operation["intent"]
            or e["data"].get("session_id") != created[0]["data"]["session_id"]
            or not isinstance(e["data"].get("turn_id"), str)
            or not e["data"]["turn_id"]
            for e in launched
        )
    ):
        raise Denied("consumption_prompt_dispatch_differ")
    return {
        "session_id": created[0]["data"]["session_id"],
        "dispatch_digest": digest(requests[0]["data"]),
        "session_attempt": claim["attempt_sequence"],
        "session_created": created[0]["sequence"],
    }


def _broker_identity(operation):
    return digest(
        {
            "run": operation["run_id"],
            "key": operation["key"],
            "operation": operation["operation"],
            "payload": operation["payload"],
        }
    )


def _cache_completed(attempts, history, before):
    descriptor = attempts[0]["data"]["operation"]
    payload = descriptor.get("payload")
    if (
        set(descriptor) != {"kind", "run_id", "key", "payload"}
        or descriptor["kind"] != "epic_context"
        or not isinstance(payload, dict)
        or set(payload) != {"role", "index", "artifact_digest", "context_digest"}
        or payload["role"] not in {"child", "integration"}
        or payload["index"] is not None
        and (type(payload["index"]) is not int or payload["index"] < 0)
        or any(
            not isinstance(payload[k], str) or not re.fullmatch(r"[a-f0-9]{64}", payload[k])
            for k in ("artifact_digest", "context_digest")
        )
        or descriptor["key"]
        != "context:" + digest({k: descriptor[k] for k in ("kind", "run_id", "payload")})
    ):
        return False
    identity = digest(descriptor)
    intended = any(
        e["kind"] == "epic_context_intent"
        and e["sequence"] < attempts[0]["sequence"]
        and e["data"] == {"operation": descriptor, "idempotency_key": identity}
        for e in history
    )
    return intended and any(
        e["kind"] == "epic_context_acknowledged"
        and attempts[-1]["sequence"] < e["sequence"] < before
        and e["data"].get("operation_digest") == identity
        and e["data"].get("context_digest") == payload["context_digest"]
        and e["data"].get("role") == payload["role"]
        and e["data"].get("index") == payload["index"]
        and type(e["data"].get("observed")) is bool
        and e["data"].get("repository_mutation") is False
        for e in history
    )


def _unstarted(events, operation, history):
    outstanding = {}
    for event in events:
        identity = digest(event["data"]["operation"])
        if event["kind"] == "effect_attempt":
            outstanding.setdefault(identity, []).append(event)
        else:
            if outstanding.get(identity):
                outstanding[identity].pop()
    remaining = []
    for attempts in outstanding.values():
        # Only the typed immutable-byte cache has idempotent multi-attempt ACKs.
        # It cannot carry repository/paid effects and never refunds a write grant.
        if attempts and _cache_completed(attempts, history, events[-1]["sequence"]):
            continue
        # A semantic done marker does not identify which of several outstanding
        # network attempts it observed. Keep that ambiguous history held.
        if len(attempts) > 1:
            raise Denied("consumption_prior_effect_unresolved")
        for attempt in attempts:
            descriptor = attempt["data"]["operation"]
            done = descriptor.get("kind") == "broker" and any(
                e["kind"] == "broker_done"
                and attempt["sequence"] < e["sequence"] < events[-1]["sequence"]
                and e["data"].get("key") == descriptor.get("key")
                and e["data"].get("identity") == _broker_identity(descriptor)
                and isinstance(e["data"].get("result"), dict)
                and e["data"]["result"]
                for e in history
            )
            if not done:
                remaining.append(attempt["sequence"])
    if remaining != [events[-1]["sequence"]]:
        raise Denied("consumption_prior_effect_unresolved")


def _first_attempt(client, kind, identity, events, operation, selected, prompt_binding=None):
    history = client.journal.events(operation["run_id"])
    events = [
        e
        for e in history
        if e["kind"] in {"effect_attempt", "effect_not_started"}
        and e["data"]["operation"].get("kind") != "tick"
    ]
    if (
        not events
        or events[-1]["sequence"] != selected
        or events[-1]["kind"] != "effect_attempt"
        or events[-1]["data"]["operation"] != operation
    ):
        raise Denied("consumption_effect_attempt_changed")
    if prompt_binding is not None:
        if selected <= prompt_binding["session_created"]:
            raise Denied("consumption_prompt_precedes_session")
        if any(e["kind"] == "launched" for e in history):
            raise Denied("consumption_worker_already_started")
        events = [e for e in events if e["sequence"] != prompt_binding["session_attempt"]]
    _unstarted(events, operation, history)
    if (
        kind == "submit_job"
        and prompt_binding is None
        and any(e["kind"] in {"session_created", "launched"} for e in history)
    ):
        raise Denied("consumption_worker_already_started")
    if kind == "submit_write" and any(
        e["kind"] == "broker_done"
        and e["data"].get("key") == operation["key"]
        and e["data"].get("identity") == _broker_identity(operation)
        for e in history
    ):
        raise Denied("consumption_write_already_done")


def consume(client, root, wanted, operation, http):
    return _consume(client, root, wanted, operation, http)


def consume_first_prompt(client, root, wanted, operation, http):
    return _consume(client, root, wanted, operation, http, first_prompt=True)


def _consume(client, root, wanted, operation, http, *, first_prompt=False):
    if client.journal.connection.in_transaction:
        raise Denied("aggregate_client_requires_idle_journal")
    operation = json.loads(encoded(operation))
    document, observed = _observed(client, root, wanted)
    kind, identity, events = _scope(client, root, document, operation, first_prompt=first_prompt)
    if first_prompt and kind != "submit_job":
        raise Denied("consumption_prompt_requires_job")
    prompt_binding = _prompt_binding(client, root, wanted, operation) if first_prompt else None
    table = "aggregate_first_prompts" if first_prompt else "aggregate_permit_consumptions"
    selected = events[-1]["sequence"]
    immutable = {
        "root": root,
        "request_digest": wanted,
        "kind": kind,
        "identity": identity,
        "operation_digest": digest(operation),
        "config_digest": document["config_digest"],
        "binding_digest": digest(client.binding),
        "receipt_digest": observed["receipt_digest"],
    }
    if first_prompt:
        immutable["prompt"] = prompt_binding
    with client.journal.transaction():
        client.journal.connection.execute(
            f"CREATE TABLE IF NOT EXISTS {table} "
            "(kind TEXT,identity TEXT,document TEXT NOT NULL,PRIMARY KEY(kind,identity))"
        )
        prior = client.journal.connection.execute(
            f"SELECT document FROM {table} WHERE kind=? AND identity=?",
            (kind, identity),
        ).fetchone()
    if prior:
        if json.loads(prior[0])["binding"] != immutable:
            raise Denied("consumption_identity_rebound")
        checkpoint = bindings.durable_tick(client.journal, root, client.native)
        return {
            "claimed": False,
            "must_reconcile": True,
            "checkpoint": checkpoint,
            "native_grant": False,
        }
    _first_attempt(client, kind, identity, events, operation, selected, prompt_binding)
    proof = native_reply.current_permit(
        client.binding,
        client.policy,
        client.binding["authority"]["project_id"],
        http,
        document["request"],
        observed["receipt"],
        observed["native"]["version"],
    )
    with client.journal.transaction():
        latest, latest_observed = _observed(client, root, wanted)
        if latest != document or latest_observed != observed:
            raise Denied("consumption_source_observation_changed")
        _, _, events = _scope(client, root, latest, operation, first_prompt=first_prompt)
        if first_prompt and _prompt_binding(client, root, wanted, operation) != prompt_binding:
            raise Denied("consumption_prompt_binding_changed")
        _first_attempt(client, kind, identity, events, operation, selected, prompt_binding)
        stored = {
            "binding": immutable,
            "attempt_sequence": selected,
            "source": client.writer,
            "native": proof,
        }
        changed = client.journal.connection.execute(
            f"INSERT OR IGNORE INTO {table} VALUES(?,?,?)",
            (kind, identity, encoded(stored).decode()),
        ).rowcount
        if changed != 1:
            raise Denied("consumption_already_claimed_concurrently")
        client.journal._event(
            root,
            "aggregate_first_prompt_consumed" if first_prompt else "aggregate_permit_consumed",
            stored,
        )
    checkpoint = bindings.durable_tick(client.journal, root, client.native)
    # Fence stop/settlement/registry changes during the source checkpoint. A
    # failed final fence cannot restore the first-use flag; reconcile instead.
    native_reply.current_permit(
        client.binding,
        client.policy,
        client.binding["authority"]["project_id"],
        http,
        document["request"],
        observed["receipt"],
        proof["native"]["version"],
    )
    with client.journal.transaction():
        latest, latest_observed = _observed(client, root, wanted)
        if latest != document or latest_observed != observed:
            raise Denied("consumption_source_observation_changed")
        _, _, events = _scope(client, root, document, operation, first_prompt=first_prompt)
        if first_prompt and _prompt_binding(client, root, wanted, operation) != prompt_binding:
            raise Denied("consumption_prompt_binding_changed")
        _first_attempt(client, kind, identity, events, operation, selected, prompt_binding)
    return {
        "claimed": True,
        "must_reconcile": False,
        "checkpoint": checkpoint,
        "native_grant": False,
    }

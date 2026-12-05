"""Durable direct prompt response, verified read-only without a live Controller."""

import json
import re
from types import SimpleNamespace
from urllib.parse import quote

from . import bindings, consumption, continuations
from .client_hold import canonical
from .ledger import Denied, digest
from .origin import DEV


def claim(client, root, job, intent):
    journal = client.journal
    row = journal.connection.execute(
        "SELECT document FROM aggregate_permit_consumptions WHERE kind='submit_job' AND identity=?",
        (job,),
    ).fetchone()
    if row is None:
        raise Denied("continuation_receipt_has_no_consumed_grant")
    value = json.loads(row[0])
    bound = value["binding"]
    operation = {"kind": "prompt", "run_id": job, "intent": intent}
    if (
        bound["root"] != root
        or bound["config_digest"] != journal.get(root)["config_digest"]
        or bound["binding_digest"]
        != digest(bindings.binding_for_request(client, root, bound["request_digest"]))
        or bound["operation_digest"] != digest(operation)
    ):
        raise Denied("continuation_receipt_consumption_differ")
    _, observed = consumption._observed(client, root, bound["request_digest"])
    if (
        observed["request"]["command"]["operation"] != "submit_job"
        or observed["request"]["command"]["arguments"] != {"identity": job}
        or json.loads(observed["receipt"])["body"]["result"].get("value")
        != {"status": 2, "may_submit": True, "must_reconcile": False}
    ):
        raise Denied("continuation_receipt_original_grant_differ")
    consumed = [
        e
        for e in journal.events(root)
        if e["kind"] == "aggregate_permit_consumed" and e["data"] == value
    ]
    attempts = [e for e in journal.events(job) if e["sequence"] == value["attempt_sequence"]]
    if (
        len(consumed) != 1
        or len(attempts) != 1
        or attempts[0]["kind"] != "effect_attempt"
        or attempts[0]["data"].get("operation") != operation
        or consumed[0]["sequence"] <= value["attempt_sequence"]
    ):
        raise Denied("continuation_receipt_original_attempt_differ")
    return value, consumed[0]["sequence"]


def record(client, root, job, intent, request, wanted, reply):
    source = continuations.validate(client, root, job, request)
    if (
        not isinstance(reply, dict)
        or reply.get("session_id") != source["session_id"]
        or not isinstance(reply.get("turn_id"), str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", reply["turn_id"])
        or reply["turn_id"] == source["previous_turn_id"]
        or reply.get("status") not in {"starting", "running", "completed"}
    ):
        raise Denied("continuation_direct_response_differ")
    with client.journal.transaction():
        original, _ = claim(client, root, job, intent)
        if original["source"] != client.writer or original["binding"]["request_digest"] != wanted:
            raise Denied("continuation_direct_response_source_differ")
        if any(e["kind"] == "continuation_prompt_receipt" for e in client.journal.events(job)):
            raise Denied("continuation_direct_response_already_recorded")
        client.journal._event(
            job,
            "continuation_prompt_receipt",
            {
                "intent": intent,
                "request_digest": wanted,
                "dispatch_digest": digest(request),
                "claim_digest": digest(original),
                "source": client.writer,
                "session_id": reply["session_id"],
                "turn_id": reply["turn_id"],
            },
        )
    bindings.durable_tick(client.journal, root, client.native)


def verify(journal, job, request, http):
    if http.origin != DEV:
        raise Denied("continuation_receipt_requires_dev")
    root = canonical(journal, job)
    intent = journal.get(job)["pending_intent"]
    tables = {
        r[0]
        for r in journal.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if not {"aggregate_client_binding", "aggregate_permit_consumptions"} <= tables:
        raise Denied("continuation_original_receipt_missing")
    row = journal.connection.execute(
        "SELECT document FROM aggregate_permit_consumptions WHERE kind='submit_job' AND identity=?",
        (job,),
    ).fetchone()
    if row is None:
        raise Denied("continuation_original_receipt_missing")
    original = json.loads(row[0])
    reader = SimpleNamespace(
        journal=journal,
        writer=original["source"],
        binding=json.loads(
            journal.connection.execute(
                "SELECT document FROM aggregate_client_binding WHERE id=1"
            ).fetchone()[0]
        ),
    )
    bindings.reader_history(reader, http)
    source = continuations.validate(reader, root, job, request)
    dispatched = continuations._one(journal, job, "dispatch_request")["data"]
    intended = continuations._one(journal, job, "dispatch_intent")["data"]
    if (
        dispatched.get("intent") != intent
        or dispatched.get("request") != request
        or intended.get("intent") != intent
        or intended.get("request_digest") != digest(request)
        or request.get("config") != journal.get(job)["config_digest"]
        or request.get("acceptance") != journal.get(job)["task"]
    ):
        raise Denied("continuation_receipt_dispatch_differ")
    original, after = claim(reader, root, job, intent)
    rows = [e for e in journal.events(job) if e["kind"] == "continuation_prompt_receipt"]
    if len(rows) != 1:
        raise Denied("continuation_original_receipt_missing")
    saved = rows[0]["data"]
    if (
        rows[0]["sequence"] <= after
        or saved.get("intent") != intent
        or saved.get("dispatch_digest") != digest(request)
        or saved.get("request_digest") != original["binding"]["request_digest"]
        or saved.get("claim_digest") != digest(original)
        or saved.get("source") != original["source"]
        or saved.get("session_id") != source["session_id"]
        or not isinstance(saved.get("turn_id"), str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", saved["turn_id"])
        or saved["turn_id"] == source["previous_turn_id"]
    ):
        raise Denied("continuation_original_receipt_differ")
    path = "/session/" + quote(source["session_id"], safe="")
    session, _ = http.request("GET", path)
    turn, _ = http.request("GET", path + "/turns/" + quote(saved["turn_id"], safe=""))
    binding = request["binding"]
    identity = {
        k: binding[k] for k in ("agent_id", "project_id", "runtime", "harness", "environment_id")
    }
    identity.update(id=source["session_id"], name=source["session_name"])
    if (
        any(session.get(k) != v for k, v in identity.items())
        or turn.get("id") != saved["turn_id"]
        or turn.get("session_id") != source["session_id"]
        or not isinstance(turn.get("trace_id"), str)
        or not re.fullmatch(r"[a-f0-9]{32}", turn["trace_id"])
    ):
        raise Denied("continuation_receipt_native_turn_differ")
    return {"session_id": source["session_id"], "turn_id": saved["turn_id"], "intent": intent}


def recover(journal, job, request, http):
    receipt = verify(journal, job, request, http)
    launched = [e["data"] for e in journal.events(job) if e["kind"] == "launched"]
    if launched:
        if len(launched) != 1 or any(launched[0].get(k) != v for k, v in receipt.items()):
            raise Denied("continuation_recovered_launch_differ")
        return receipt
    if journal.get(job)["state"] == "reconciling":
        stage = continuations._one(journal, job, "dispatch_request")["data"]["stage"]
        from collegium_pipeline.store import STAGES

        if stage not in STAGES:
            raise Denied("continuation_recovered_stage_differ")
        with journal.transaction():
            journal.connection.execute(
                "UPDATE runs SET state=?,version=version+1 WHERE id=?", (stage, job)
            )
            journal._event(
                job, "launch_reconciled", {"intent": receipt["intent"], "original_receipt": True}
            )
    journal.record_launch(job, receipt["intent"], receipt["session_id"], receipt["turn_id"])
    return receipt

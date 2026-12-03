"""Bounded settlement RPCs from verified terminal facts, never inferred absence."""

import json

from . import client_hold, consumption, job_abandonment, settlements
from .admission import job_stage
from .ledger import Denied, digest
from .origin import DEV
from .transport import JsonHttp, RemoteError


def _existing(flow, root, job):
    db = flow.client.journal.connection
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_steps'"
    ).fetchone():
        return None
    row = db.execute(
        "SELECT document FROM aggregate_admission_steps WHERE root=? AND key=?",
        (root, "settle:" + job),
    ).fetchone()
    return json.loads(row[0]) if row else None


def _result(flow, root, document):
    try:
        _, observed = consumption._observed(flow.client, root, document["request_digest"])
    except Denied:
        return None
    return json.loads(observed["receipt"])["body"]["result"]


def settle_job(flow, root, job):
    client, journal = flow.client, flow.client.journal
    if journal.connection.in_transaction or flow.access.origin != DEV:
        raise Denied("settlement_requires_idle_dev_source")
    if job == root or client_hold.canonical(journal, job) != root:
        raise Denied("settlement_worker_parent_differ")
    stage = job_stage(journal.get(job)["source_id"])
    db = journal.connection
    table = db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_roots'"
    ).fetchone()
    plan = (
        db.execute(
            "SELECT document FROM aggregate_admission_roots WHERE root=?", (root,)
        ).fetchone()
        if table
        else None
    )
    if plan is None:
        raise Denied("settlement_root_not_registered")
    plan = json.loads(plan[0])
    if plan["binding"] != client.binding or any(
        plan[k] != journal.get(root)[k] for k in ("config_digest", "repository")
    ):
        raise Denied("settlement_root_policy_differ")
    table = db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_steps'"
    ).fetchone()
    submit = (
        db.execute(
            "SELECT document FROM aggregate_admission_steps WHERE root=? AND key=?",
            (root, "submit:" + job),
        ).fetchone()
        if table
        else None
    )
    if submit is None:
        raise Denied("settlement_original_submission_missing")
    _, original = consumption._observed(client, root, json.loads(submit[0])["request_digest"])
    if original["request"]["command"]["operation"] != "submit_job" or original["request"][
        "command"
    ]["arguments"] != {"identity": job}:
        raise Denied("settlement_original_submission_differ")
    existing = _existing(flow, root, job)
    if existing:
        command = existing["command"]
        if (
            command["operation"] not in {"usage", "absent_job"}
            or command["arguments"].get("job") != job
        ):
            raise Denied("settlement_phase_rebound")
        if command["operation"] == "usage" and (
            command["arguments"].get("root") != root or command["arguments"].get("stage") != stage
        ):
            raise Denied("settlement_phase_scope_differ")
        command = {**command, "origin": client.writer}
    else:
        history = journal.events(job)
        before = journal.connection.execute(
            "SELECT COALESCE(MAX(sequence),0)+1 FROM events"
        ).fetchone()[0]
        if any(e["kind"] == "launched" for e in history):
            # Reuse the authority's strict actual-turn verifier. The actor will
            # independently verify these facts again before committing usage.
            http = JsonHttp(flow.access.origin, flow.access.headers, timeout=30)
            try:
                proof = settlements.read_paid_usage(
                    journal.connection, root, job, before, client.writer, http
                )
            except (RemoteError, OSError) as error:
                raise Denied("settlement_native_evidence_unavailable") from error
            command = flow._command(
                "usage", root=root, job=job, stage=stage, tokens=proof["tokens"]
            )
        else:
            if plan.get("allow_job_abandonment") is not True:
                raise Denied("settlement_job_abandonment_not_enabled")
            command = flow._command("absent_job", job=job)
            job_abandonment.abandon(client, root, job)
            before = journal.connection.execute(
                "SELECT COALESCE(MAX(sequence),0)+1 FROM events"
            ).fetchone()[0]
            proof = settlements.absent_job(journal.connection, command, before)
        journal.record(
            root,
            "aggregate_job_settlement_observed",
            {"job": job, "proof": proof, "proof_digest": digest(proof)},
        )
    result = flow._step(root, "settle:" + job, command)
    return {**result, "job": job}


def settle_ready(flow, root):
    """Progress one available settlement, keeping independent running jobs viable.

    Observation-only uncertainty retains its native reservation. It cannot free
    capacity or masquerade as zero usage; other admissions still face ledger caps.
    """
    journal = flow.client.journal
    pending = client_hold.pending(journal, root)
    if pending:
        wanted = pending["document"]["request_digest"]
        rows = (
            journal.connection.execute(
                "SELECT key,document FROM aggregate_admission_steps WHERE root=?",
                (root,),
            ).fetchall()
            if journal.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_steps'"
            ).fetchone()
            else []
        )
        matching = [r[0] for r in rows if json.loads(r[1])["request_digest"] == wanted]
        if len(matching) == 1 and matching[0].startswith("write-settle:"):
            from . import writes

            return writes.flush(flow, root)
        if len(matching) == 1 and matching[0].startswith("settle:"):
            return settle_job(flow, root, matching[0].removeprefix("settle:"))
        return {"state": "idle", "native_grant": False}
    waiting = []
    jobs = journal.connection.execute(
        "SELECT id FROM runs WHERE source_id LIKE ? ORDER BY id", (root + ":%",)
    ).fetchall()
    if len(jobs) > 128:
        raise Denied("settlement_source_job_scan_limit")
    for (job,) in jobs:
        existing = _existing(flow, root, job)
        if existing and (_result(flow, root, existing) or {}).get("status") == "prepared":
            continue
        history = journal.events(job)
        if not existing and not any(
            e["kind"] in {"launched", "effect_not_started"} for e in history
        ):
            continue
        try:
            return settle_job(flow, root, job)
        except Denied as error:
            if client_hold.pending(journal, root) is not None:
                return {"state": "held", "reason": str(error), "job": job, "native_grant": False}
            # Missing native terminal facts cannot free this job's capacity.
            waiting.append({"job": job, "reason": str(error)})
    return {"state": "idle", "waiting": waiting, "native_grant": False}


def finish_root(flow, root, *, close=False):
    """One bounded finalization tick; close only after every admitted job settles.

    Closing is a native RPC and needs its own original receipt and ACK. No job,
    worker or write is launched here. Unknown outcomes keep the original hold.
    """
    journal = flow.client.journal
    if type(close) is not bool:
        raise Denied("settlement_close_policy_differ")
    if journal.connection.in_transaction or client_hold.canonical(journal, root) != root:
        raise Denied("settlement_requires_idle_canonical_root")
    table = journal.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_roots'"
    ).fetchone()
    row = (
        journal.connection.execute(
            "SELECT document FROM aggregate_admission_roots WHERE root=?", (root,)
        ).fetchone()
        if table
        else None
    )
    if row is None:
        raise Denied("settlement_root_not_registered")
    plan = json.loads(row[0])
    if (
        flow.access.origin != DEV
        or plan["binding"] != flow.client.binding
        or any(plan[k] != journal.get(root)[k] for k in ("config_digest", "repository"))
    ):
        raise Denied("settlement_root_policy_differ")
    steps = (
        journal.connection.execute(
            "SELECT key,document FROM aggregate_admission_steps WHERE root=? ORDER BY key",
            (root,),
        ).fetchall()
        if journal.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_steps'"
        ).fetchone()
        else []
    )
    if len(steps) > 400:
        raise Denied("settlement_source_job_scan_limit")
    documents = {key: json.loads(value) for key, value in steps}
    # A prior close request owns the root until its exact result is ACKed.
    if "finish-root" in documents:
        if not close:
            state = (
                journal.connection.execute(
                    "SELECT state FROM aggregate_client_requests WHERE request_digest=?",
                    (documents["finish-root"]["request_digest"],),
                ).fetchone()
                if journal.connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='aggregate_client_requests'"
                ).fetchone()
                else None
            )
            if state is None or state[0] not in {1, 2}:
                return flow._held("explicit_close_authorization_required")
        return flow._step(root, "finish-root", flow._command("close", root=root))
    pending = client_hold.pending(journal, root)
    if pending:
        matching = [
            key
            for key, document in documents.items()
            if document["request_digest"] == pending["document"]["request_digest"]
        ]
        if len(matching) == 1 and matching[0].startswith("write-settle:"):
            from . import writes

            return writes.flush(flow, root)
        if len(matching) == 1 and matching[0].startswith("settle:") and pending["state"] == 0:
            # A staged usage/absence RPC with positive no-POST state can use
            # its original phase (or guarded owner-change retirement). This
            # never authorizes fresh reserve/prepare/submit or a staged close.
            try:
                result = settle_job(flow, root, matching[0].removeprefix("settle:"))
            except Denied as error:
                return flow._held(str(error))
            return result if result["state"] != "ready" else flow._held("job_settled_next_tick")
        if len(matching) != 1 or pending["state"] != 1:
            return flow._held("root_command_unresolved")
        # Observe/ACK the exact already-submitted phase, including admission
        # phases caught by shutdown. Never create a new prepare/submit here.
        document = documents[matching[0]]
        result = flow._step(
            root, matching[0], document["command"], action_digest=document.get("action_digest")
        )
        return (
            result
            if result["state"] in {"held", "denied"}
            else flow._held("root_command_reconciliation")
        )
    from . import writes

    written = writes.flush(flow, root)
    if written["state"] != "ready":
        return written
    prepared = {key.removeprefix("prepare:") for key in documents if key.startswith("prepare:")}
    submitted = {key.removeprefix("submit:") for key in documents if key.startswith("submit:")}
    for job in sorted(prepared | submitted):
        if job not in submitted:
            return flow._held("prepared_job_requires_reconciliation")
        existing = _existing(flow, root, job)
        if existing and (_result(flow, root, existing) or {}).get("status") == "prepared":
            continue
        try:
            result = settle_job(flow, root, job)
            return result if result["state"] != "ready" else flow._held("job_settled_next_tick")
        except Denied as error:
            return flow._held(str(error))
    if "reserve" not in documents or not close:
        return {
            "state": "ready",
            "native_grant": False,
            "unreserved": "reserve" not in documents,
            "reservation_retained": "reserve" in documents,
        }
    # Authority close independently rejects unresolved paid jobs and writes.
    return flow._step(root, "finish-root", flow._command("close", root=root))

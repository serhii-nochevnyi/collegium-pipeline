"""Permanent no-future-effect source barrier for one positively unstarted job."""

import json

from . import bindings, settlements
from .ledger import Denied, digest, encoded


def checked(connection, command, request, proof, before, *, history=None):
    job = command["arguments"]["job"]
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_job_abandonments'"
    ).fetchone():
        return proof
    row = connection.execute(
        "SELECT document FROM aggregate_job_abandonments WHERE job=?", (job,)
    ).fetchone()
    if row is None:
        return proof
    document = json.loads(row[0])
    worker = connection.execute(
        "SELECT source_id,config_digest FROM runs WHERE id=?", (job,)
    ).fetchone()
    root = worker[0].split(":", 1)[0]
    parent = connection.execute("SELECT config_digest FROM runs WHERE id=?", (root,)).fetchone()
    markers = [
        e
        for e in settlements.events(connection, root)
        if e["kind"] == "aggregate_job_permanently_abandoned" and e["data"] == document
    ]
    if len(markers) != 1:
        raise Denied("settlement_job_abandonment_differ")
    anchor = bindings.barrier_binding(connection, markers[0]["sequence"], history)
    if (
        document.get("schema_version") != "aggregate-job-abandonment/v1"
        or document.get("root") != root
        or document.get("job") != job
        or document.get("intent") != request["intent"]
        or document.get("config_digest") != worker[1]
        or parent is None
        or parent[0] != worker[1]
        or document.get("binding_digest") != digest(anchor)
        or document.get("dispatch_digest") != digest(request)
        or document.get("owner")
        != {k: command["origin"][k] for k in ("project_id", "automation_id")}
        or document.get("absence", {}).get("operation_digest") != proof["operation_digest"]
        or proof["kind"] == "source_shutdown_before_prompt"
        and document.get("absence") != proof
        or not isinstance(document["absence"].get("sequence"), int)
        or document["absence"]["sequence"] > proof["sequence"]
        or not document["absence"]["sequence"] < markers[0]["sequence"] < before
    ):
        raise Denied("settlement_job_abandonment_differ")
    return {
        "kind": "source_job_permanent_absence",
        "job": job,
        "operation_digest": proof["operation_digest"],
        "sequence": document["absence"]["sequence"],
        "tombstone_digest": digest(document),
        "abandonment_sequence": markers[0]["sequence"],
    }


def before_prompt(
    connection, command, request, session, before, *, preparing, permanent_guard, history
):
    job = command["arguments"]["job"]
    root = (
        connection.execute("SELECT source_id FROM runs WHERE id=?", (job,))
        .fetchone()[0]
        .split(":", 1)[0]
    )
    dispatched = connection.execute(
        "SELECT MIN(sequence) FROM events WHERE run_id=? AND kind='dispatch_request'", (job,)
    ).fetchone()[0]
    stops = [
        e
        for e in settlements.events(connection, root)
        if e["kind"] == "manual_shutdown"
        and e["data"].get("mode") in {"cancel", "drain"}
        and dispatched < e["sequence"] < before
    ]
    claimed = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_first_prompts'"
    ).fetchone()
    if (
        not stops
        or claimed
        and connection.execute(
            "SELECT 1 FROM aggregate_first_prompts WHERE kind='submit_job' AND identity=?", (job,)
        ).fetchone()
    ):
        raise Denied("settlement_positive_absence_missing")
    proof = {
        "kind": "source_shutdown_before_prompt",
        "job": job,
        "operation_digest": digest({"kind": "prompt", "run_id": job, "intent": request["intent"]}),
        "sequence": session["sequence"],
        "shutdown_sequence": stops[0]["sequence"],
    }
    result = checked(connection, command, request, proof, before, history=history)
    if not preparing and (not permanent_guard or result["kind"] != "source_job_permanent_absence"):
        raise Denied("settlement_positive_absence_missing")
    return result


def abandon(client, root, job):
    journal = client.journal
    command = {"operation": "absent_job", "arguments": {"job": job}, "origin": client.writer}
    if journal.connection.in_transaction:
        raise Denied("job_abandonment_requires_idle_journal")
    history = bindings.local_client_history(client)
    with journal.transaction():
        before = journal.connection.execute(
            "SELECT COALESCE(MAX(sequence),0)+1 FROM events"
        ).fetchone()[0]
        proof = settlements.absent_job(
            journal.connection, command, before, history=history, preparing=True
        )
        _, request, _ = settlements.job_dispatch(journal.connection, job, before)
        worker = journal.get(job)
        if (
            worker["source_id"].split(":", 1)[0] != root
            or worker["config_digest"] != journal.get(root)["config_digest"]
        ):
            raise Denied("job_abandonment_root_differ")
        journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS aggregate_job_abandonments "
            "(job TEXT PRIMARY KEY,document TEXT NOT NULL)"
        )
        row = journal.connection.execute(
            "SELECT document FROM aggregate_job_abandonments WHERE job=?", (job,)
        ).fetchone()
        if row is None:
            document = {
                "schema_version": "aggregate-job-abandonment/v1",
                "root": root,
                "job": job,
                "intent": request["intent"],
                "config_digest": worker["config_digest"],
                "binding_digest": digest(client.binding),
                "dispatch_digest": digest(request),
                "owner": {k: client.writer[k] for k in ("project_id", "automation_id")},
                "absence": proof,
            }
            journal.connection.execute(
                "INSERT INTO aggregate_job_abandonments VALUES(?,?)",
                (job, encoded(document).decode()),
            )
            journal._event(root, "aggregate_job_permanently_abandoned", document)
    return bindings.durable_tick(journal, root, client.native)

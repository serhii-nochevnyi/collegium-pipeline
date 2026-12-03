"""Permanent no-future-effect source barrier for one positively unstarted job."""

import json

from . import bindings, settlements
from .ledger import Denied, digest, encoded


def checked(connection, command, request, proof, before):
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
    anchor = connection.execute(
        "SELECT document FROM aggregate_client_binding WHERE id=1"
    ).fetchone()
    markers = [
        e
        for e in settlements.events(connection, root)
        if e["kind"] == "aggregate_job_permanently_abandoned" and e["data"] == document
    ]
    if (
        document.get("schema_version") != "aggregate-job-abandonment/v1"
        or document.get("root") != root
        or document.get("job") != job
        or document.get("intent") != request["intent"]
        or document.get("config_digest") != worker[1]
        or parent is None
        or parent[0] != worker[1]
        or anchor is None
        or document.get("binding_digest") != digest(json.loads(anchor[0]))
        or document.get("dispatch_digest") != digest(request)
        or document.get("owner")
        != {k: command["origin"][k] for k in ("project_id", "automation_id")}
        or document.get("absence", {}).get("operation_digest") != proof["operation_digest"]
        or not isinstance(document["absence"].get("sequence"), int)
        or document["absence"]["sequence"] > proof["sequence"]
        or len(markers) != 1
        or not document["absence"]["sequence"] < markers[0]["sequence"] < before
    ):
        raise Denied("settlement_job_abandonment_differ")
    # Later attempts rejected by the permanent guard may add more paired
    # no-effect markers. They cannot change this original immutable barrier.
    return {
        "kind": "source_job_permanent_absence",
        "job": job,
        "operation_digest": proof["operation_digest"],
        "sequence": document["absence"]["sequence"],
        "tombstone_digest": digest(document),
        "abandonment_sequence": markers[0]["sequence"],
    }


def abandon(client, root, job):
    journal = client.journal
    command = {"operation": "absent_job", "arguments": {"job": job}, "origin": client.writer}
    if journal.connection.in_transaction:
        raise Denied("job_abandonment_requires_idle_journal")
    with journal.transaction():
        before = journal.connection.execute(
            "SELECT COALESCE(MAX(sequence),0)+1 FROM events"
        ).fetchone()[0]
        proof = settlements.absent_job(journal.connection, command, before)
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

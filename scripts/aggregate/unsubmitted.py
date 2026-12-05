import json

from . import bindings, outbox
from .ledger import Denied, digest, encoded


def retire(client, root, request, *, phase_key=None):
    journal = client.journal
    request = json.loads(encoded(outbox.request_checked(request)))
    if (
        journal.connection.in_transaction
        or request["root"] != root
        or any(
            request["command"]["origin"][k] != client.writer[k]
            for k in ("project_id", "automation_id")
        )
    ):
        raise Denied("unsubmitted_source_scope_differ")
    wanted = digest(request)
    with journal.transaction():
        journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS aggregate_unsubmitted_requests "
            "(request_id TEXT PRIMARY KEY,document TEXT NOT NULL)"
        )
        old = journal.connection.execute(
            "SELECT document FROM aggregate_unsubmitted_requests WHERE request_id=?",
            (request["id"],),
        ).fetchone()
        if old:
            if json.loads(old[0])["request"] != request:
                raise Denied("unsubmitted_identity_rebound")
        else:
            table = journal.connection.execute(
                "SELECT sql FROM sqlite_master WHERE name='aggregate_client_requests'"
            ).fetchone()
            row = (
                journal.connection.execute(
                    "SELECT root,document,state,item_id,native_run "
                    "FROM aggregate_client_requests WHERE request_id=?",
                    (request["id"],),
                ).fetchone()
                if table
                else None
            )
            if phase_key is not None:
                phase = journal.connection.execute(
                    "SELECT document FROM aggregate_admission_steps WHERE root=? AND key=?",
                    (root, phase_key),
                ).fetchone()
                if phase is None:
                    raise Denied("unsubmitted_original_phase_missing")
                phase = json.loads(phase[0])
                issued = bindings.binding_for_phase(client, root, phase_key, phase)
                if phase["request_digest"] != wanted:
                    raise Denied("unsubmitted_original_phase_differ")
            elif row:
                issued = bindings.binding_for_request(client, root, wanted)
            else:
                raise Denied("unsubmitted_original_custody_missing")
            if row:
                if (
                    row[0] != root
                    or json.loads(row[1])["request"] != request
                    or row[2] != 0
                    or row[3] is not None
                    or row[4] is not None
                ):
                    raise Denied("unsubmitted_request_outcome_not_positive")
                if "(0,1,2,3)" not in table[0].replace(" ", ""):
                    raise Denied("unsubmitted_requires_explicit_schema_migration")
                changed = journal.connection.execute(
                    "UPDATE aggregate_client_requests SET state=3 WHERE request_digest=? "
                    "AND state=0 AND item_id IS NULL AND native_run IS NULL",
                    (wanted,),
                ).rowcount
                if changed != 1:
                    raise Denied("unsubmitted_request_changed")
            document = {
                "request": request,
                "request_digest": wanted,
                "source": client.writer,
                "binding_digest": digest(issued),
                "reason": "no_post_preparation",
            }
            journal.connection.execute(
                "INSERT INTO aggregate_unsubmitted_requests VALUES(?,?)",
                (request["id"], encoded(document).decode()),
            )
            journal._event(root, "aggregate_request_permanently_unsubmitted", document)
    checkpoint = bindings.durable_tick(journal, root, client.native)
    return {"retired": True, "checkpoint": checkpoint, "native_grant": False}

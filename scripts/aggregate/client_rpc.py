"""One fixed native POST after signed source preparation; never automatic replay.

The caller supplies its own access, not an authority key. No POST response is
permission for an external effect; exact committed reply observation is separate.
"""

from . import bindings, client_ack, native_state
from .client_hold import pending
from .ledger import Denied
from .origin import DEV
from .transport import JsonHttp, RemoteError


def _before_post_refused(client, root, wanted, prepared, ack):
    """Only this invocation owns the returned preparation; it has not POSTed."""
    with client.journal.transaction():
        if ack:
            row = client_ack._get(client, root, wanted)
            if row is None or row[2] != 1 or row[3] is not None or row[4] is not None:
                raise Denied("aggregate_rpc_preparation_changed")
            import json

            if json.loads(row[1])["ack"] != prepared["payload"]["data"]["ack"]:
                raise Denied("aggregate_rpc_preparation_changed")
            client.journal.connection.execute(
                "UPDATE aggregate_client_ack_intents SET state=0 WHERE request_digest=?", (wanted,)
            )
        else:
            row = pending(client.journal, root)
            if (
                row is None
                or row["state"] != 1
                or row["item_id"] is not None
                or row["native_run"] is not None
                or row["document"]["request_digest"] != wanted
                or row["document"]["request"] != prepared["payload"]["data"]["request"]
            ):
                raise Denied("aggregate_rpc_preparation_changed")
            client.journal.connection.execute(
                "UPDATE aggregate_client_requests SET state=0 WHERE request_digest=?", (wanted,)
            )
        client.journal._event(
            root,
            "aggregate_rpc_before_post_refused",
            {
                "request_digest": wanted,
                "kind": "ack" if ack else "command",
            },
        )
    # Persist known non-submission when possible; a failed tick still cannot
    # make a POST happen. Cold restored state1 stays observation-only.
    bindings.durable_tick(client.journal, root, client.native)


def _receipt(value, automation):
    if not isinstance(value, dict):
        raise Denied("aggregate_rpc_response_schema")
    item, run = value.get("item"), value.get("run")
    if (
        not isinstance(item, dict)
        or not native_state.item_identity(item.get("id"))
        or item.get("status") not in {"queued", "consumed"}
        or run is not None
        and (
            not isinstance(run, dict)
            or not native_state.identity(run.get("id"), "run")
            or run.get("automation_id") != automation
            or run.get("item_id") != item["id"]
        )
        or item["status"] == "queued"
        and run is not None
        or item["status"] == "consumed"
        and run is None
    ):
        raise Denied("aggregate_rpc_response_identity_differ")
    return item["id"], run["id"] if run is not None else None


def submit(client, root, wanted, access, *, ack=False):
    """Send command/ACK once; all uncertainty stays observation-only.

    Bare HTTP errors are not non-enqueue evidence, even when the status is4xx.
    Do not copy raw errors/response bodies/headers into the journal or output.
    A queued item's future run can be resolved by existing observation adapters.
    """
    if client.journal.connection.in_transaction:
        raise Denied("aggregate_client_requires_idle_journal")
    if getattr(access, "origin", None) != DEV or client.binding["server"] != DEV:
        raise Denied("aggregate_rpc_is_dev_only")
    if ack:
        existing = client_ack._get(client, root, wanted)
        if existing is not None and existing[2] == 1:
            return {"submitted": False, "must_observe": True, "native_grant": False}
    else:
        existing = pending(client.journal, root)
        if existing is None or existing["document"]["request_digest"] != wanted:
            raise Denied("aggregate_client_request_not_held")
        if existing["state"] == 1:
            return {"submitted": False, "must_observe": True, "native_grant": False}
    # This compiled strict transport never reuses a caller's old request method.
    http = JsonHttp(access.origin, access.headers, timeout=30)
    try:
        path, revision = native_state.owner_checked(http, client.binding["authority"])
    except (RuntimeError, OSError) as error:
        raise Denied("aggregate_rpc_preflight_unavailable") from error
    prepared = client.prepare_ack(root, wanted) if ack else client.prepare_submission(root, wanted)
    if not prepared.get("may_post"):
        return {"submitted": False, "must_observe": True, "native_grant": False}
    try:
        last_path, last_revision = native_state.owner_checked(http, client.binding["authority"])
        if last_path != path or last_revision != revision:
            raise Denied("aggregate_rpc_authority_changed")
        guard = getattr(client.journal, "aggregate_rpc_guard", None)
        if guard is not None:
            guard(root)
    except Exception as error:
        _before_post_refused(client, root, wanted, prepared, ack)
        raise Denied("aggregate_rpc_before_post_refused") from error
    # The native manual API has no atomic code precondition. Operationally the
    # approved target must stay fixed through this last HTTP gap; consumers
    # still verify its exact committed producer before any external permission.
    try:
        response, _ = http.request("POST", path + "/run", prepared["payload"])
    except (RemoteError, OSError):
        # Native manual API has no caller idempotency key. A failed POST may
        # have enqueued/started a run, so do not roll back or prepare again.
        return {"submitted": None, "must_observe": True, "native_grant": False}
    item, run = _receipt(response, client.binding["authority"]["automation_id"])
    stored = (
        client.record_ack_receipt(root, wanted, item_id=item, native_run=run)
        if ack
        else client.record_receipt(root, wanted, item_id=item, native_run=run)
    )
    return {
        "submitted": True,
        "must_observe": True,
        "item_id": item,
        "native_run": run,
        "checkpoint": stored["checkpoint"],
        "native_grant": False,
    }

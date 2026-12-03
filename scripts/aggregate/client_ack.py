"""Durable exact ACK intent and observation, separate from permit consumption."""

import json
from uuid import uuid4

from . import acks, bindings, native_reply, native_state, state_file
from .client_hold import pending
from .ledger import Denied, digest, encoded


def _idle(client):
    if client.journal.connection.in_transaction:
        raise Denied("aggregate_client_requires_idle_journal")


def _held(client, root, wanted):
    held = pending(client.journal, root)
    if held is None or held["state"] != 1 or held["document"]["request_digest"] != wanted:
        raise Denied("ack_request_not_held")
    return held


def _get(client, root, wanted):
    db = client.journal.connection
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_client_ack_intents'"
    ).fetchone():
        return None
    row = db.execute(
        "SELECT root,document,state,item_id,native_run FROM aggregate_client_ack_intents "
        "WHERE request_digest=?",
        (wanted,),
    ).fetchone()
    if row is not None and row[0] != root:
        raise Denied("ack_root_differ")
    return row


def _observed(client, root, wanted):
    held = _held(client, root, wanted)
    db = client.journal.connection
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_client_observations'"
    ).fetchone():
        raise Denied("ack_response_not_observed")
    row = db.execute(
        "SELECT document FROM aggregate_client_observations WHERE request_digest=?",
        (wanted,),
    ).fetchone()
    if row is None:
        raise Denied("ack_response_not_observed")
    observation = json.loads(row[0])
    if (
        observation["request"] != held["document"]["request"]
        or observation["request_digest"] != wanted
        or observation["authority_binding"] != client.binding
        or state_file.sha(observation["receipt"].encode()) != observation["receipt_digest"]
    ):
        raise Denied("ack_observation_differ")
    return observation


def prepare(client, root, wanted):
    _idle(client)
    observation = _observed(client, root, wanted)
    with client.journal.transaction():
        _held(client, root, wanted)
        client.journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS aggregate_client_ack_intents "
            "(request_digest TEXT PRIMARY KEY,root TEXT NOT NULL,document TEXT NOT NULL,"
            "state INTEGER NOT NULL CHECK(state IN (0,1,2)),item_id TEXT,native_run TEXT)"
        )
        existing = _get(client, root, wanted)
        if existing is not None and existing[2] != 0:
            return {"may_post": False, "must_observe": True, "native_grant": False}
        ack = {
            "id": str(uuid4()),
            "request": observation["request"],
            "receipt_digest": observation["receipt_digest"],
            "origin": client.writer,
        }
        acks.checked(ack)
        document = {"ack": ack, "request_digest": wanted, "binding_digest": digest(client.binding)}
        if existing is None:
            client.journal.connection.execute(
                "INSERT INTO aggregate_client_ack_intents VALUES(?,?,?,1,NULL,NULL)",
                (wanted, root, encoded(document).decode()),
            )
        else:
            client.journal.connection.execute(
                "UPDATE aggregate_client_ack_intents SET document=?,state=1 "
                "WHERE request_digest=? AND state=0",
                (encoded(document).decode(), wanted),
            )
        client.journal._event(root, "aggregate_ack_intent", document)
    try:
        checkpoint = bindings.durable_tick(client.journal, root, client.native)
    except Exception:
        # This invocation has not returned a payload, so no ACK POST can have
        # been authorized by it. Preserve this local positive before-return
        # fact. A cold restored state1 remains observation-only; never infer
        # non-submission merely from a failed checkpoint/unknown remote state.
        with client.journal.transaction():
            client.journal.connection.execute(
                "UPDATE aggregate_client_ack_intents SET state=0 "
                "WHERE request_digest=? AND document=? AND state=1 "
                "AND item_id IS NULL AND native_run IS NULL",
                (wanted, encoded(document).decode()),
            )
            client.journal._event(
                root,
                "aggregate_ack_preparation_not_returned",
                {
                    "request_digest": wanted,
                    "ack_id": ack["id"],
                },
            )
        raise
    return {
        "may_post": True,
        "must_observe": False,
        "checkpoint": checkpoint,
        "payload": {"data": {"action": "aggregate", "operation": "ack", "ack": ack}},
        "native_grant": False,
    }


def record(client, root, wanted, *, item_id=None, native_run=None):
    _idle(client)
    if (
        item_id is None
        and native_run is None
        or item_id is not None
        and not native_state.item_identity(item_id)
        or native_run is not None
        and not native_state.identity(native_run, "run")
    ):
        raise Denied("ack_rpc_identity_differ")
    with client.journal.transaction():
        row = _get(client, root, wanted)
        _held(client, root, wanted)
        if row is None or row[2] != 1:
            raise Denied("ack_rpc_not_submitted")
        if (
            row[3] is not None
            and item_id is not None
            and row[3] != item_id
            or row[4] is not None
            and native_run is not None
            and row[4] != native_run
        ):
            raise Denied("ack_rpc_identity_changed")
        item_id, native_run = item_id or row[3], native_run or row[4]
        client.journal.connection.execute(
            "UPDATE aggregate_client_ack_intents SET item_id=?,native_run=? WHERE request_digest=?",
            (item_id, native_run, wanted),
        )
        client.journal._event(
            root,
            "aggregate_ack_rpc_receipt",
            {
                "request_digest": wanted,
                "item_id": item_id,
                "native_run": native_run,
            },
        )
    checkpoint = bindings.durable_tick(client.journal, root, client.native)
    return {"checkpoint": checkpoint, "native_grant": False}


def confirm(client, root, wanted, http):
    _idle(client)
    row = _get(client, root, wanted)
    if row is None:
        raise Denied("ack_rpc_not_submitted")
    if row[2] == 2:
        checkpoint = bindings.durable_tick(client.journal, root, client.native)
        return {
            "acknowledged": True,
            "duplicate": True,
            "checkpoint": checkpoint,
            "native_grant": False,
        }
    observed = _observed(client, root, wanted)
    document = json.loads(row[1])
    acks.checked(document["ack"])
    if document != {
        "ack": document["ack"],
        "request_digest": wanted,
        "binding_digest": digest(client.binding),
    } or (document["ack"]["request"], document["ack"]["receipt_digest"]) != (
        observed["request"],
        observed["receipt_digest"],
    ):
        raise Denied("ack_source_intent_differ")
    proof = native_reply.confirm_ack(
        client.binding,
        client.policy,
        client.binding["authority"]["project_id"],
        http,
        document["ack"],
        observed["native"]["version"],
    )
    with client.journal.transaction():
        current = _get(client, root, wanted)
        _held(client, root, wanted)
        if current is None or current[1] != row[1] or current[2] != 1:
            raise Denied("ack_source_intent_changed")
        client.journal.connection.execute(
            "UPDATE aggregate_client_ack_intents SET state=2 WHERE request_digest=?", (wanted,)
        )
        client.journal.connection.execute(
            "UPDATE aggregate_client_requests SET state=2 WHERE request_digest=? AND state=1",
            (wanted,),
        )
        client.journal._event(root, "aggregate_ack_confirmed", proof)
    checkpoint = bindings.durable_tick(client.journal, root, client.native)
    return {
        "acknowledged": True,
        "duplicate": False,
        "checkpoint": checkpoint,
        "native_grant": False,
    }


def rearm(client, root, wanted, http):
    """Retire a proven terminal/non-applied ACK before a new single preparation.

    This does not retry the old POST. The native run must already be known and
    terminal, with the original reply still retained. Unknown submissions and
    bare HTTP errors cannot use this route. Source state/event is checkpointed
    before the separate prepare call can yield a fresh POST payload.
    """
    _idle(client)
    observed = _observed(client, root, wanted)
    before = _get(client, root, wanted)
    if before is None or before[2] != 1:
        raise Denied("ack_rearm_requires_pending_submission")
    document = json.loads(before[1])
    acks.checked(document["ack"])
    if document != {
        "ack": document["ack"],
        "request_digest": wanted,
        "binding_digest": digest(client.binding),
    } or (document["ack"]["request"], document["ack"]["receipt_digest"]) != (
        observed["request"],
        observed["receipt_digest"],
    ):
        raise Denied("ack_source_intent_differ")
    proof = native_reply.terminal_ack_not_applied(
        client.binding,
        client.policy,
        client.binding["authority"]["project_id"],
        http,
        document["ack"],
        before[4],
        before[3],
        observed_version=observed["native"]["version"],
    )
    with client.journal.transaction():
        current = _get(client, root, wanted)
        _held(client, root, wanted)
        if current is None or tuple(current) != tuple(before):
            raise Denied("ack_source_intent_changed")
        client.journal._event(root, "aggregate_ack_terminal_not_applied", proof)
        client.journal.connection.execute(
            "UPDATE aggregate_client_ack_intents SET state=0,item_id=NULL,native_run=NULL "
            "WHERE request_digest=? AND state=1",
            (wanted,),
        )
    checkpoint = bindings.durable_tick(client.journal, root, client.native)
    return {"retry_ready": True, "may_post": False, "checkpoint": checkpoint, "native_grant": False}

"""Exact source-observed ACKs. Task fields alone never authorize removal."""

import json
import re

from . import bindings, custody, outbox, state_file
from .ledger import Denied, digest, encoded, root_id


def checked(ack):
    if (
        not isinstance(ack, dict)
        or set(ack) != {"id", "request", "receipt_digest", "origin"}
        or not root_id(ack["id"])
        or not isinstance(ack["receipt_digest"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", ack["receipt_digest"])
    ):
        raise Denied("ack_schema_differ")
    outbox.request_checked(ack["request"])
    custody.context_checked(ack["origin"])
    if any(
        ack["origin"][k] != ack["request"]["command"]["origin"][k]
        for k in ("automation_id", "project_id")
    ):
        raise Denied("ack_source_owner_differ")
    return ack


def removal(ack):
    checked(ack)
    return {
        "root": ack["request"]["root"],
        "request_id": ack["request"]["id"],
        "receipt_digest": ack["receipt_digest"],
    }


def source_checked(
    connection, ack, policy, authority_binding, *, source=None, source_code_ref=None, http=None
):
    checked(ack)
    wanted = digest(ack["request"])
    tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"aggregate_client_observations", "aggregate_client_ack_intents"} <= tables:
        raise Denied("ack_source_has_no_durable_observation")
    observation = connection.execute(
        "SELECT document FROM aggregate_client_observations WHERE request_digest=?", (wanted,)
    ).fetchone()
    intent = connection.execute(
        "SELECT document,state FROM aggregate_client_ack_intents WHERE request_digest=?", (wanted,)
    ).fetchone()
    if observation is None or intent is None or intent[1] != 1:
        raise Denied("ack_source_has_no_current_intent")
    observed, document = json.loads(observation[0]), json.loads(intent[0])
    anchor = bindings.checked(
        observed["authority_binding"], policy, authority_binding["project_id"]
    )
    historical = anchor["authority"] != authority_binding or (
        "aggregate_client_binding_migrations" in tables
        and connection.execute(
            "SELECT 1 FROM aggregate_client_binding_migrations LIMIT 1"
        ).fetchone()
    )
    if historical:
        frames = bindings.native_client_history(
            connection, policy, authority_binding, source, source_code_ref, http
        )
        current = bindings.checked(
            json.loads(
                connection.execute(
                    "SELECT document FROM aggregate_client_binding WHERE id=1"
                ).fetchone()[0]
            ),
            policy,
            authority_binding["project_id"],
        )
        if anchor != bindings.request_history_binding(
            connection, current, frames, ack["request"]["root"], wanted
        ):
            raise Denied("ack_source_issued_authority_differ")
    if (
        observed["request_digest"] != wanted
        or observed["request"] != ack["request"]
        or observed["receipt_digest"] != ack["receipt_digest"]
        or state_file.sha(observed["receipt"].encode()) != ack["receipt_digest"]
        or document != {"ack": ack, "request_digest": wanted, "binding_digest": digest(anchor)}
        or intent[0] != encoded(document).decode()
    ):
        raise Denied("ack_source_observation_or_intent_differ")
    return removal(ack)

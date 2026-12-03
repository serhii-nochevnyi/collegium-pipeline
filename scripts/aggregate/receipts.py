"""Current-state retention of unresolved submit receipts, not native authority.

The native adapter must commit this canonical registry together with its matching
checkpoint and authenticate the predecessor's successful native commit first.
Historical archive retention is insufficient for unresolved effects.
"""

import json

from . import commands, custody
from .ledger import EMPTY, Denied, encoded, root_id

MAX_BYTES = 600_000
SLOT_BYTES = 16_384  # Entire command + signed receipt + JSON framing, reserved upfront.


def identities(snapshot):
    values = {}
    for table, kind, id_index in (
        ("authority_jobs", "submit_job", 2),
        ("authority_effects", "submit_write", 2),
    ):
        for row in snapshot[table]:
            if row[id_index] != EMPTY:
                values[(kind, row[id_index])] = (row[0], row[-1])
    return values


def checked(records, snapshot, policy, owner, key):
    custody.checked(snapshot, policy)
    if not isinstance(records, list) or len(encoded(records)) > MAX_BYTES:
        raise Denied("receipt_registry_capacity")
    ids, seen = identities(snapshot), set()
    for record in records:
        if (
            not isinstance(record, dict)
            or set(record) != {"root", "command", "receipt"}
            or not root_id(record["root"])
            or not isinstance(record["receipt"], str)
            or len(encoded(record)) > SLOT_BYTES
        ):
            raise Denied("receipt_registry_schema")
        command = commands.command_checked(record["command"])
        if command["operation"] not in {"submit_job", "submit_write"}:
            raise Denied("receipt_registry_not_submit")
        identity = (command["operation"], command["arguments"]["identity"])
        if identity in seen or ids.get(identity) != (record["root"], 2):
            raise Denied("receipt_registry_identity_differ")
        seen.add(identity)
        receipt = record["receipt"].encode()
        try:
            value = json.loads(receipt)
        except json.JSONDecodeError as error:
            raise Denied("receipt_registry_schema") from error
        if not isinstance(value, dict) or not isinstance(value.get("body"), dict):
            raise Denied("receipt_registry_schema")
        writer = value["body"].get("producer")
        custody.context_checked(writer)
        if any(writer[k] != owner[k] for k in ("automation_id", "project_id")):
            raise Denied("receipt_registry_owner_differ")
        body = commands.receipt_header_checked(receipt, policy, writer, key, command)
        if body["result"] != {
            "status": "prepared",
            "value": {"status": 2, "may_submit": True, "must_reconcile": False},
        }:
            raise Denied("receipt_registry_not_original_permit")
    required = {identity for identity, (_, state) in ids.items() if state == 2}
    if seen != required:
        raise Denied("receipt_registry_unresolved_receipt_missing")
    slots = sum(policy["job_slots"].values()) + policy["write_slots"]
    roots = sum(row[2] == 0 for row in snapshot["authority_roots"])
    if roots * slots * SLOT_BYTES + 2 > MAX_BYTES:
        raise Denied("receipt_registry_reserve_exhausted")
    return records


def advance(records, previous, prepared, policy, owner, writer, key, command, *, denial_code=None):
    """Carry immutable permits, add a replay-verified permit, retire terminal only."""
    if not isinstance(records, list):
        raise Denied("receipt_registry_schema")
    records = json.loads(encoded(records))
    command = json.loads(encoded(commands.command_checked(command)))
    if previous is None:
        if records:
            raise Denied("receipt_registry_without_prior_state")
    else:
        prior = custody.verify(previous, policy, owner, key)["snapshot"]
        checked(records, prior, policy, owner, key)
    commands.replay_checked(
        previous, prepared, policy, owner, writer, key, command, denial_code=denial_code
    )
    following = custody.verify(prepared["checkpoint"], policy, owner, key)["snapshot"]
    body = commands.receipt_checked(
        prepared["receipt"], prepared["checkpoint"], policy, writer, key, command
    )
    if command["operation"] in {"submit_job", "submit_write"} and body["result"] == {
        "status": "prepared",
        "value": {"status": 2, "may_submit": True, "must_reconcile": False},
    }:
        identity = (command["operation"], command["arguments"]["identity"])
        root, status = identities(following)[identity]
        if status != 2:
            raise Denied("receipt_registry_submit_state_differ")
        records.append({"root": root, "command": command, "receipt": prepared["receipt"].decode()})
    ids = identities(following)
    carried = []
    for record in records:
        op = record["command"]
        identity = (op["operation"], op["arguments"]["identity"])
        if identity not in ids:
            raise Denied("receipt_registry_identity_disappeared")
        if ids[identity][1] == 2:
            carried.append(record)
        elif ids[identity][1] not in {3, 4}:
            raise Denied("receipt_registry_unsettled_retirement")
    checked(carried, following, policy, owner, key)
    return carried

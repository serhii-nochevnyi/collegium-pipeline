"""Bounded first-result retention. ACK provenance belongs to the source adapter.

Private preparation only: neither an outbox entry nor a locally valid MAC grants
an external effect. The consumer must verify the exact native committed producer.
"""

import hashlib
import json
import re

from . import commands, custody
from .ledger import Denied, encoded, root_id

MAX_BYTES = 200_000
SLOT_BYTES = 16_384
SLOTS = (MAX_BYTES - 2) // SLOT_BYTES


def request_checked(request):
    if (
        not isinstance(request, dict)
        or set(request) != {"id", "root", "command"}
        or not root_id(request["id"])
        or not root_id(request["root"])
        or len(encoded(request)) > 8192
    ):
        raise Denied("response_request_schema")
    command = commands.command_checked(request["command"])
    arguments = command["arguments"]
    root = arguments.get("root", arguments.get("request", {}).get("root"))
    if root is not None and root != request["root"]:
        raise Denied("response_request_root_differ")
    return request


def open_roots(snapshot):
    return {row[0] for row in snapshot["authority_roots"] if row[2] == 0}


def credit(records, snapshot, root=None):
    occupied = open_roots(snapshot) | {r["request"]["root"] for r in records}
    if root is not None:
        occupied.add(root)
    if len(occupied) > SLOTS or len(occupied) * SLOT_BYTES + 2 > MAX_BYTES:
        raise Denied("response_credit_exhausted")


def checked(records, snapshot, policy, owner, key):
    custody.checked(snapshot, policy)
    if not isinstance(records, list) or len(encoded(records)) > MAX_BYTES:
        raise Denied("response_outbox_capacity")
    roots, identities = set(), set()
    for record in records:
        if (
            not isinstance(record, dict)
            or set(record) != {"request", "receipt"}
            or not isinstance(record["receipt"], str)
            or len(encoded(record)) > SLOT_BYTES
        ):
            raise Denied("response_outbox_schema")
        request = request_checked(record["request"])
        if request["root"] in roots or request["id"] in identities:
            raise Denied("response_outbox_duplicate_identity")
        roots.add(request["root"])
        identities.add(request["id"])
        raw = record["receipt"].encode()
        try:
            envelope = json.loads(raw)
            writer = envelope["body"]["producer"]
        except (ValueError, KeyError, TypeError) as error:
            raise Denied("response_receipt_schema") from error
        custody.context_checked(writer)
        if any(writer[k] != owner[k] for k in ("project_id", "automation_id")):
            raise Denied("response_receipt_owner_differ")
        body = commands.receipt_header_checked(raw, policy, writer, key, request["command"])
        result = body["result"]
        if (
            not isinstance(result, dict)
            or result.get("status") not in {"prepared", "denied"}
            or result["status"] == "prepared"
            and (set(result) != {"status", "value"} or not isinstance(result["value"], dict))
            or result["status"] == "denied"
            and (
                set(result) != {"status", "code"}
                or not isinstance(result["code"], str)
                or not re.fullmatch(r"[a-z_]{1,100}", result["code"])
            )
        ):
            raise Denied("response_result_schema")
    credit(records, snapshot)
    return records


def acknowledged(records, acknowledgements):
    """Apply adapter-authenticated, durably observed ACKs; never an event field."""
    records = json.loads(encoded(records))
    if not isinstance(acknowledgements, (list, tuple)) or len(acknowledgements) > SLOTS:
        raise Denied("response_ack_schema")
    seen = set()
    for ack in acknowledgements:
        if (
            not isinstance(ack, dict)
            or set(ack) != {"root", "request_id", "receipt_digest"}
            or not root_id(ack["root"])
            or not root_id(ack["request_id"])
            or not isinstance(ack["receipt_digest"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", ack["receipt_digest"])
            or ack["root"] in seen
        ):
            raise Denied("response_ack_schema")
        seen.add(ack["root"])
        matching = [r for r in records if r["request"]["root"] == ack["root"]]
        if not matching:
            raise Denied("response_ack_not_retained")
        record = matching[0]
        if (
            record["request"]["id"] != ack["request_id"]
            or hashlib.sha256(record["receipt"].encode()).hexdigest() != ack["receipt_digest"]
        ):
            raise Denied("response_ack_identity_differ")
        records.remove(record)
    return records


def lookup(records, request):
    request_checked(request)
    by_id = [r for r in records if r["request"]["id"] == request["id"]]
    if by_id:
        if by_id[0]["request"] != request:
            raise Denied("response_request_identity_changed")
        return by_id[0]
    if any(r["request"]["root"] == request["root"] for r in records):
        raise Denied("response_previous_result_unacknowledged")
    return None


def append(records, request, receipt, snapshot, policy, owner, key):
    records = json.loads(encoded(records))
    if lookup(records, request) is not None:
        return checked(records, snapshot, policy, owner, key)
    records.append({"request": json.loads(encoded(request)), "receipt": receipt.decode()})
    return checked(records, snapshot, policy, owner, key)

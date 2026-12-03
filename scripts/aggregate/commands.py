"""Deterministic typed-command preparation, not a native authorization endpoint.

The caller authenticates source scopes/evidence and provides the verified current
checkpoint. Returned bytes are prepared artifacts only; no external effect is
permitted until the adapter verifies the exact successful native producer and
its committed state. Unknown responses observe the original request/run.
"""

import hashlib
import hmac
import json
import re
import sqlite3

from . import custody
from .ledger import STAGES, Denied, Ledger, digest, encoded, root_id, uint

FIELDS = {
    "reserve": {"request"},
    "prepare_job": {"root", "job", "stage", "maximum"},
    "prepare_write": {"root", "action"},
    "submit_job": {"identity"},
    "submit_write": {"identity"},
    "usage": {"root", "job", "stage", "tokens"},
    "settle_write": {"action", "outcome"},
    "absent_job": {"job"},
    "close": {"root"},
    "stop": set(),
    "status": set(),
}
MAX_RECEIPT = 8192


def command_checked(command):
    if (
        not isinstance(command, dict)
        or set(command) != {"operation", "arguments", "origin"}
        or not isinstance(command["operation"], str)
        or command["operation"] not in FIELDS
        or not isinstance(command["arguments"], dict)
        or set(command["arguments"]) != FIELDS[command["operation"]]
        or len(encoded(command)) > 4096
    ):
        raise Denied("invalid_typed_command")
    custody.context_checked(command["origin"])
    arguments = command["arguments"]
    if any(
        not root_id(v) for k, v in arguments.items() if k in {"root", "job", "action", "identity"}
    ):
        raise Denied("invalid_typed_command_arguments")
    if (
        ("stage" in arguments and arguments["stage"] not in STAGES)
        or ("outcome" in arguments and arguments["outcome"] not in ("settled", "absent"))
        or any(not uint(v) for k, v in arguments.items() if k in {"maximum", "tokens"})
    ):
        raise Denied("invalid_typed_command_arguments")
    if "request" in arguments:
        value = arguments["request"]
        if (
            not isinstance(value, dict)
            or set(value) != {"root", "domains", "tokens"}
            or not root_id(value["root"])
            or not isinstance(value["domains"], list)
            or not 3 <= len(value["domains"]) <= 4
            or any(not isinstance(d, str) for d in value["domains"])
            or not isinstance(value["tokens"], dict)
            or set(value["tokens"]) != set(STAGES)
            or any(not uint(n) for n in value["tokens"].values())
        ):
            raise Denied("invalid_typed_command_arguments")
    return command


def apply(ledger, command):
    command_checked(command)
    operation, arguments = command["operation"], command["arguments"]
    try:
        if operation in {"submit_job", "submit_write"}:
            result = ledger.submitted(arguments["identity"], job=operation == "submit_job")
        elif operation == "absent_job":
            result = ledger.settle_job_absent(**arguments)
        else:
            result = getattr(ledger, operation)(**arguments)
        return {"status": "prepared", "value": result or {}}
    except Denied as error:
        code = str(error)
        return {
            "status": "denied",
            "code": code if re.fullmatch(r"[a-z_]{1,100}", code) else "operation_denied",
        }


def execute(previous, policy, owner, writer, key, command, *, denial_code=None):
    """Use a scratch cache; no live cache, native state or network is changed."""
    command = json.loads(encoded(command_checked(command)))
    if denial_code is not None and (
        not isinstance(denial_code, str) or not re.fullmatch(r"[a-z_]{1,100}", denial_code)
    ):
        raise Denied("invalid_forced_denial_code")
    policy = json.loads(encoded(policy))
    writer = json.loads(encoded(custody.context_checked(writer)))
    owner = dict(owner)
    if set(owner) != {"project_id", "automation_id"} or any(
        writer[k] != v for k, v in owner.items()
    ):
        raise Denied("command_writer_differ")
    connection = sqlite3.connect(":memory:")
    try:
        if previous is None:
            ledger = Ledger(connection, policy)
        else:
            ledger, _ = custody.restore(connection, previous, policy, owner, key)
        baseline = json.loads(encoded(ledger.snapshot()))
        result = (
            apply(ledger, command)
            if denial_code is None
            else {"status": "denied", "code": denial_code}
        )
        following = ledger.snapshot()
        custody.forward(baseline, following, policy)
        parent = hashlib.sha256(previous).hexdigest() if previous is not None else None
        checkpoint = custody.seal(following, policy, writer, key, parent=parent)
    finally:
        connection.close()
    body = {
        "schema_version": "aggregate-command/v1",
        "request_digest": digest(command),
        "policy_digest": digest(policy),
        "producer": writer,
        "checkpoint": hashlib.sha256(checkpoint).hexdigest(),
        "result": result,
        "requires_native_commit": True,
    }
    signature = hmac.new(key.encode(), encoded(body), hashlib.sha256).hexdigest()
    receipt = encoded({"body": body, "mac": signature})
    if len(receipt) > MAX_RECEIPT:
        raise Denied("command_receipt_capacity")
    return {"checkpoint": checkpoint, "receipt": receipt, "native_verified": False}


def receipt_header_checked(receipt, policy, writer, key, command):
    """Verify a retained signed receipt header; no archive or native grant."""
    if not isinstance(receipt, bytes) or len(receipt) > MAX_RECEIPT:
        raise Denied("command_receipt_capacity")
    value = json.loads(receipt)
    if not isinstance(value, dict) or set(value) != {"body", "mac"} or encoded(value) != receipt:
        raise Denied("command_receipt_schema")
    body = value["body"]
    if (
        not isinstance(value["mac"], str)
        or not hmac.compare_digest(
            value["mac"], hmac.new(key.encode(), encoded(body), hashlib.sha256).hexdigest()
        )
        or not isinstance(body, dict)
        or set(body)
        != {
            "schema_version",
            "request_digest",
            "policy_digest",
            "producer",
            "checkpoint",
            "result",
            "requires_native_commit",
        }
        or body["schema_version"] != "aggregate-command/v1"
        or body["request_digest"] != digest(command_checked(command))
        or body["policy_digest"] != digest(policy)
        or body["producer"] != custody.context_checked(writer)
        or not isinstance(body["checkpoint"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", body["checkpoint"])
        or body["requires_native_commit"] is not True
    ):
        raise Denied("command_receipt_binding_differ")
    return body


def receipt_checked(receipt, checkpoint, policy, writer, key, command):
    """Check complete local artifacts; native producer proof remains required."""
    body = receipt_header_checked(receipt, policy, writer, key, command)
    if body["checkpoint"] != hashlib.sha256(checkpoint).hexdigest():
        raise Denied("command_receipt_binding_differ")
    state = custody.verify(
        checkpoint, policy, {k: writer[k] for k in ("project_id", "automation_id")}, key
    )
    if state["context"] != writer:
        raise Denied("command_checkpoint_producer_differ")
    return body


def replay_checked(previous, prepared, policy, owner, writer, key, command, *, denial_code=None):
    """Replay against the same prior state before any adapter publishes a candidate."""
    expected = execute(previous, policy, owner, writer, key, command, denial_code=denial_code)
    if (
        set(prepared) != set(expected)
        or prepared["native_verified"] is not False
        or prepared["checkpoint"] != expected["checkpoint"]
        or prepared["receipt"] != expected["receipt"]
    ):
        raise Denied("command_replay_differ")
    return expected

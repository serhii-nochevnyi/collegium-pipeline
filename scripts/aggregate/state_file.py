"""One atomic local state file; platform commit proof remains mandatory.

Binary framing avoids re-escaping the already canonical checkpoint JSON. Only
this bounded file belongs in the native state folder; staging stays outside it.
"""

import hashlib
import hmac
import json
import os
import re
import tempfile
from pathlib import Path

from . import commands, custody, outbox, receipts
from .ledger import Denied, digest, encoded

MAGIC = b"COLLEGIUM_AGGREGATE_STATE_V2\n"
NAME = "aggregate-state.bin"
PARTS = ("checkpoint", "registry", "receipt", "command", "responses")
LIMITS = (custody.MAX_WIRE, receipts.MAX_BYTES, commands.MAX_RECEIPT, 4096, outbox.MAX_BYTES)
MAX_HEADER = 4096
MAX_FILE = len(MAGIC) + 8 + MAX_HEADER + sum(LIMITS)
assert MAX_FILE + 20_480 < 5 * 1024 * 1024


def sha(value):
    return hashlib.sha256(value).hexdigest()


def _frame(blob):
    """Structure and part hashes ONLY. Never authentication or a native grant."""
    if not isinstance(blob, bytes) or len(blob) > MAX_FILE or not blob.startswith(MAGIC):
        raise Denied("authority_state_file_schema")
    position = len(MAGIC)
    width = blob[position : position + 8]
    if len(width) != 8 or not re.fullmatch(rb"[0-9]{8}", width):
        raise Denied("authority_state_file_header")
    size = int(width)
    position += 8
    if not 0 < size <= MAX_HEADER:
        raise Denied("authority_state_file_header")
    raw = blob[position : position + size]
    header = json.loads(raw)
    if (
        not isinstance(header, dict)
        or set(header) != {"body", "mac"}
        or encoded(header) != raw
        or not isinstance(header["mac"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", header["mac"])
    ):
        raise Denied("authority_state_file_signature")
    body = header["body"]
    if (
        not isinstance(body, dict)
        or set(body) != {"schema_version", "context", "policy_digest", "parent", "parts"}
        or body["schema_version"] != "aggregate-state/v2"
        or not isinstance(body["policy_digest"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", body["policy_digest"])
        or body["parent"] is not None
        and (
            not isinstance(body["parent"], str) or not re.fullmatch(r"[a-f0-9]{64}", body["parent"])
        )
        or not isinstance(body["parts"], dict)
        or set(body["parts"]) != set(PARTS)
    ):
        raise Denied("authority_state_file_binding")
    custody.context_checked(body["context"])
    position += size
    parts = {}
    for name, limit in zip(PARTS, LIMITS, strict=True):
        descriptor = body["parts"][name]
        if (
            not isinstance(descriptor, dict)
            or set(descriptor) != {"size", "sha256"}
            or type(descriptor["size"]) is not int
            or not 0 < descriptor["size"] <= limit
        ):
            raise Denied("authority_state_file_part")
        data = blob[position : position + descriptor["size"]]
        if len(data) != descriptor["size"] or sha(data) != descriptor["sha256"]:
            raise Denied("authority_state_file_part")
        parts[name] = data
        position += len(data)
    if position != len(blob):
        raise Denied("authority_state_file_trailing_bytes")
    return header, parts


def decode(blob, policy, owner, key):
    if not isinstance(key, str) or not key:
        raise Denied("authority_state_file_schema")
    header, parts = _frame(blob)
    body = header["body"]
    if not hmac.compare_digest(
        header["mac"], hmac.new(key.encode(), encoded(body), hashlib.sha256).hexdigest()
    ):
        raise Denied("authority_state_file_signature")
    if body["policy_digest"] != digest(policy):
        raise Denied("authority_state_file_binding")
    writer = custody.context_checked(body["context"])
    if set(owner) != {"project_id", "automation_id"} or any(
        writer[k] != v for k, v in owner.items()
    ):
        raise Denied("authority_state_file_owner")
    registry, command = json.loads(parts["registry"]), json.loads(parts["command"])
    if encoded(registry) != parts["registry"] or encoded(command) != parts["command"]:
        raise Denied("authority_state_file_noncanonical")
    commands.receipt_checked(parts["receipt"], parts["checkpoint"], policy, writer, key, command)
    snapshot = custody.verify(parts["checkpoint"], policy, owner, key)["snapshot"]
    receipts.checked(registry, snapshot, policy, owner, key)
    responses = json.loads(parts["responses"])
    if encoded(responses) != parts["responses"]:
        raise Denied("authority_state_file_noncanonical")
    outbox.checked(responses, snapshot, policy, owner, key)
    return {
        **parts,
        "registry": registry,
        "responses": responses,
        "command": command,
        "header": body,
        "native_verified": False,
    }


def prepare(
    previous,
    policy,
    owner,
    writer,
    key,
    command,
    *,
    request=None,
    verified_acks=(),
    denial_code=None,
):
    """Outbox request/ACK arguments are internal adapter inputs, not task data."""
    prior = decode(previous, policy, owner, key) if previous is not None else None
    checkpoint = prior["checkpoint"] if prior else None
    records = prior["responses"] if prior else []
    if request is not None:
        outbox.request_checked(request)
        if isinstance(verified_acks, (list, tuple)) and any(
            isinstance(ack, dict) and ack.get("request_id") == request["id"]
            for ack in verified_acks
        ):
            raise Denied("response_request_acknowledged_and_reused")
    records = outbox.acknowledged(records, verified_acks)
    replay = False
    if request is not None:
        outbox.request_checked(request)
        if request["command"] != command:
            raise Denied("response_request_command_differ")
        replay = outbox.lookup(records, request) is not None
        if replay:
            command = {"operation": "status", "arguments": {}, "origin": writer}
        else:
            # Even a denied first reservation must have response credit BEFORE evaluation.
            snapshot = (
                custody.verify(checkpoint, policy, owner, key)["snapshot"]
                if checkpoint
                else {"authority_roots": []}
            )
            outbox.credit(records, snapshot, request["root"])
    prepared = commands.execute(
        checkpoint, policy, owner, writer, key, command, denial_code=denial_code
    )
    registry = receipts.advance(
        prior["registry"] if prior else [],
        checkpoint,
        prepared,
        policy,
        owner,
        writer,
        key,
        command,
        denial_code=denial_code,
    )
    following_snapshot = custody.verify(prepared["checkpoint"], policy, owner, key)["snapshot"]
    if request is not None and not replay:
        records = outbox.append(
            records, request, prepared["receipt"], following_snapshot, policy, owner, key
        )
    else:
        outbox.checked(records, following_snapshot, policy, owner, key)
    parts = {
        "checkpoint": prepared["checkpoint"],
        "registry": encoded(registry),
        "responses": encoded(records),
        "receipt": prepared["receipt"],
        "command": encoded(commands.command_checked(command)),
    }
    body = {
        "schema_version": "aggregate-state/v2",
        "context": writer,
        "policy_digest": digest(policy),
        "parent": sha(previous) if previous is not None else None,
        "parts": {k: {"size": len(v), "sha256": sha(v)} for k, v in parts.items()},
    }
    header = encoded(
        {"body": body, "mac": hmac.new(key.encode(), encoded(body), hashlib.sha256).hexdigest()}
    )
    if len(header) > MAX_HEADER:
        raise Denied("authority_state_file_header_capacity")
    blob = MAGIC + f"{len(header):08d}".encode() + header + b"".join(parts[k] for k in PARTS)
    decode(blob, policy, owner, key)
    return blob


def load(directory, policy, owner, key):
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        raise Denied("authority_state_directory_differ")
    entries = list(directory.iterdir())
    if not entries:
        return None  # Caller must also prove native no_committed_history.
    if (
        len(entries) != 1
        or entries[0].name != NAME
        or entries[0].is_symlink()
        or not entries[0].is_file()
    ):
        raise Denied("authority_state_directory_differ")
    with entries[0].open("rb") as handle:
        blob = handle.read(MAX_FILE + 1)
    decode(blob, policy, owner, key)
    return blob


def sync_directory(directory):
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write(directory, blob, policy, owner, key):
    following = decode(blob, policy, owner, key)
    directory = Path(directory)
    current = load(directory, policy, owner, key)
    if current == blob:
        sync_directory(directory)
        return False
    if following["header"]["parent"] != (sha(current) if current is not None else None):
        raise Denied("authority_state_parent_changed")
    previous_checkpoint = (
        decode(current, policy, owner, key)["checkpoint"] if current is not None else None
    )
    checkpoint_parent = custody.verify(following["checkpoint"], policy, owner, key)["parent"]
    if checkpoint_parent != (sha(previous_checkpoint) if previous_checkpoint is not None else None):
        raise Denied("authority_checkpoint_parent_changed")
    with tempfile.TemporaryDirectory(prefix="aggregate-stage-", dir=directory.parent) as stage:
        stage = Path(stage)
        if stage.stat().st_dev != directory.stat().st_dev:
            raise Denied("authority_state_atomic_filesystem_required")
        candidate = stage / NAME
        with candidate.open("xb") as handle:
            handle.write(blob)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(candidate, directory / NAME)
        sync_directory(directory)
    return True

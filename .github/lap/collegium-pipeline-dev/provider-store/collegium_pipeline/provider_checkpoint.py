"""Independent provider-ledger snapshots; no task admissions or delivery namespace.

The exchange adapter must verify the installed helper and successful native run.
This module supplies the bounded signed protocol, CAS store and cold SQLite import;
it does not claim that a callback alone proves cloud persistence.
"""

import base64
import hashlib
import hmac
import json
import math
import os
import re
import zlib
from pathlib import Path
from uuid import uuid4

from . import epic_integration_contract as contract
from .domain import PolicyError, digest
from .provider_events import checked, policy_checked
from .store import CheckpointError
from .transport import RemoteError

MAX_RAW = 4_000_000
MAX_PACKED = 120_000
COLUMNS = (
    "id",
    "policy_digest",
    "fingerprint",
    "proof",
    "received_at",
    "state",
    "attempts",
    "available_at",
    "lease",
    "lease_until",
    "observation_digest",
    "refetched_at",
    "reason",
)


def verified(proof, key):
    if (
        not key
        or not isinstance(proof, dict)
        or set(proof) != {"body", "mac"}
        or not isinstance(proof["body"], dict)
        or not isinstance(proof["mac"], str)
        or not hmac.compare_digest(proof["mac"], contract.signed(proof["body"], key)["mac"])
    ):
        raise PolicyError("Provider checkpoint signature differs")
    return proof["body"]


def rows_checked(rows, policy, key):
    if not isinstance(rows, list) or len(rows) > policy["max_receipts"]:
        raise PolicyError("Provider checkpoint exceeds its receipt bound")
    identities = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(COLUMNS):
            raise PolicyError("Provider checkpoint row schema differs")
        _, identity, fingerprint = checked(json.loads(row["proof"]), policy, key)
        if (
            row["id"] != identity
            or row["fingerprint"] != fingerprint
            or row["policy_digest"] != digest(policy)
            or identity in identities
            or row["state"] not in {"pending", "processing", "processed", "retry", "held"}
            or type(row["attempts"]) is not int
            or row["attempts"] < 0
        ):
            raise PolicyError("Provider checkpoint changed its original receipt identity")
        identities.add(identity)
        for name in ("received_at", "available_at", "lease_until", "refetched_at"):
            value = row[name]
            if value is None and name in {"lease_until", "refetched_at"}:
                continue
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise PolicyError("Provider checkpoint time is invalid")
        if row["state"] == "processing":
            if (
                not isinstance(row["lease"], str)
                or not re.fullmatch(r"[0-9a-f]{32}", row["lease"])
                or row["lease_until"] is None
            ):
                raise PolicyError("Processing receipt lacks its original lease")
        elif row["lease"] is not None or row["lease_until"] is not None:
            raise PolicyError("Settled receipt cannot retain a processing lease")
        if row["observation_digest"] is not None:
            contract.sha(row["observation_digest"], 64)
        if row["state"] == "processed" and (
            row["observation_digest"] is None or row["refetched_at"] is None
        ):
            raise PolicyError("Processed receipt needs its refetch witness")
        if row["reason"] not in {
            None,
            "provider_refetch_failed",
            "provider_refetch_requires_inspection",
            "provider_retry_exhausted",
        }:
            raise PolicyError("Provider checkpoint cannot retain raw exception content")
    return rows


def export(journal, policy, key):
    rows = [
        dict(row)
        for row in journal.connection.execute("SELECT * FROM provider_hints ORDER BY id").fetchall()
    ]
    rows_checked(rows, policy, key)
    return {
        "schema_version": "provider-ledger-snapshot/v1",
        "policy_digest": digest(policy),
        "rows": rows,
    }


def packed(snapshot):
    raw = contract.encoded(snapshot)
    if len(raw) > MAX_RAW:
        raise PolicyError("Provider checkpoint exceeds its raw size bound")
    data = zlib.compress(raw, 9)
    if len(data) > MAX_PACKED:
        raise PolicyError("Provider checkpoint exceeds its independent transfer bound")
    return base64.b64encode(data).decode(), hashlib.sha256(data).hexdigest()


def unpack(text, identity, policy, key):
    if not isinstance(text, str) or len(text) > MAX_PACKED * 4 // 3 + 4:
        raise PolicyError("Provider checkpoint transfer is oversized")
    data = base64.b64decode(text, validate=True)
    if len(data) > MAX_PACKED or hashlib.sha256(data).hexdigest() != identity:
        raise PolicyError("Provider checkpoint transfer identity differs")
    decoder = zlib.decompressobj()
    raw = decoder.decompress(data, MAX_RAW + 1)
    if len(raw) > MAX_RAW or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise PolicyError("Provider checkpoint is oversized or incomplete")
    snapshot = json.loads(raw)
    if (
        not isinstance(snapshot, dict)
        or set(snapshot) != {"schema_version", "policy_digest", "rows"}
        or snapshot["schema_version"] != "provider-ledger-snapshot/v1"
        or snapshot["policy_digest"] != digest(policy)
    ):
        raise PolicyError("Provider checkpoint belongs to another policy")
    rows_checked(snapshot["rows"], policy, key)
    return snapshot


class Store:
    """Single-controller helper core. Native adapter supplies actual write-owner check."""

    def __init__(self, directory, policy, key, write_owner_check):
        self.policy, self.key = policy_checked(policy), key
        if not callable(write_owner_check):
            raise PolicyError("Provider checkpoint store needs an actual native owner verifier")
        self.write_owner_check = write_owner_check
        self.directory = Path(directory) / digest(policy)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.directory / "head.json"

    def exchange(self, proof):
        body = verified(proof, self.key)
        if (
            body.get("schema_version") != "provider-ledger-store/v1"
            or body.get("policy_digest") != digest(self.policy)
            or body.get("owner") != self.policy["owner"]
            or body.get("operation") not in {"head", "put"}
            or not isinstance(body.get("request_id"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", body["request_id"])
        ):
            raise PolicyError("Provider checkpoint request scope differs")
        current = (
            verified(json.loads(self.path.read_text()), self.key) if self.path.exists() else None
        )
        if current:
            self.validate_head(current)
        if body["operation"] == "head":
            if set(body) != {"schema_version", "policy_digest", "owner", "operation", "request_id"}:
                raise PolicyError("Provider checkpoint read accepts no mutation fields")
        else:
            if set(body) != {
                "schema_version",
                "policy_digest",
                "owner",
                "operation",
                "parent",
                "checkpoint",
                "snapshot",
                "native_identity",
                "request_id",
            }:
                raise PolicyError("Provider checkpoint write schema differs")
            proposed = unpack(body["snapshot"], body["checkpoint"], self.policy, self.key)
            if current and current["checkpoint"] == body["checkpoint"]:
                return self.response(body, current)
            if (current["checkpoint"] if current else None) != body["parent"]:
                raise PolicyError("Provider checkpoint CAS parent changed; reconcile original head")
            if current:
                previous = unpack(current["snapshot"], current["checkpoint"], self.policy, self.key)
                if not forward_rows(previous["rows"], proposed["rows"]):
                    raise PolicyError("Provider store cannot discard or rewind retained receipts")
            identity = body["native_identity"]
            if (
                not isinstance(identity, dict)
                or set(identity) != {"automation_id", "run_id", "attempt_id"}
                or identity.get("automation_id") != self.policy["owner"]
                or any(
                    not isinstance(identity[k], str)
                    or not re.fullmatch(prefix + r"_[0-9a-f]{32}", identity[k])
                    for k, prefix in [
                        ("automation_id", "aut"),
                        ("run_id", "run"),
                        ("attempt_id", "att"),
                    ]
                )
            ):
                raise PolicyError("Provider checkpoint requires its actual native write identity")
            self.write_owner_check(identity)
            head = {k: body[k] for k in ("checkpoint", "parent", "snapshot")}
            if current:
                self.atomic(self.directory / "previous.json", contract.signed(current, self.key))
            self.atomic(self.path, contract.signed(head, self.key))
            current = head
        return self.response(body, current)

    def response(self, request, head):
        return contract.signed(
            {
                "schema_version": "provider-ledger-receipt/v1",
                "policy_digest": digest(self.policy),
                "owner": self.policy["owner"],
                "request_id": request["request_id"],
                "head": head,
            },
            self.key,
        )

    def validate_head(self, head):
        if not isinstance(head, dict) or set(head) != {"checkpoint", "parent", "snapshot"}:
            raise PolicyError("Provider checkpoint head schema differs")
        contract.sha(head["checkpoint"], 64)
        if head["parent"] is not None:
            contract.sha(head["parent"], 64)
        unpack(head["snapshot"], head["checkpoint"], self.policy, self.key)

    @staticmethod
    def atomic(path, value):
        temporary = path.with_suffix(".tmp")
        with temporary.open("w") as stream:
            stream.write(json.dumps(value, separators=(",", ":")))
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)


def forward_rows(local, remote):
    """The independent helper may be newer than the caller's last native snapshot."""
    indexed = {row["id"]: row for row in remote}
    for row in local:
        new = indexed.get(row["id"])
        if (
            new is None
            or any(
                new[k] != row[k] for k in ("policy_digest", "fingerprint", "proof", "received_at")
            )
            or new["attempts"] < row["attempts"]
        ):
            return False
        if row["state"] in {"processed", "held"} and new != row:
            return False
        if (
            row["state"] == "processing"
            and new["state"] == "processing"
            and new["attempts"] == row["attempts"]
            and new["lease"] != row["lease"]
        ):
            return False
        if new["state"] == "pending" and row["state"] != "pending":
            return False
    return True


def compact(journal):
    if journal.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise CheckpointError("Provider journal compaction requires inspection")


class Checkpoint:
    def __init__(self, journal, policy, key, exchange, identity):
        self.journal, self.policy, self.key = journal, policy_checked(policy), key
        self.exchange, self.identity, self.parent, self.initialized = (
            exchange,
            identity,
            None,
            False,
        )
        self.staged_write = False

    def call(self, operation, **fields):
        request_id = uuid4().hex
        proof = contract.signed(
            {
                "schema_version": "provider-ledger-store/v1",
                "policy_digest": digest(self.policy),
                "owner": self.policy["owner"],
                "operation": operation,
                "request_id": request_id,
                **fields,
            },
            self.key,
        )
        body = verified(self.exchange(proof), self.key)
        if (
            set(body) != {"schema_version", "policy_digest", "owner", "request_id", "head"}
            or body["schema_version"] != "provider-ledger-receipt/v1"
            or body["owner"] != self.policy["owner"]
            or body["request_id"] != request_id
            or body["policy_digest"] != digest(self.policy)
        ):
            raise PolicyError("Provider checkpoint response scope differs")
        head = body["head"]
        if head is not None:
            if not isinstance(head, dict) or set(head) != {"checkpoint", "parent", "snapshot"}:
                raise PolicyError("Provider checkpoint response head differs")
            unpack(head["snapshot"], head["checkpoint"], self.policy, self.key)
        return head

    def prepare(self, snapshot):
        prepare = getattr(self.exchange, "prepare", None)
        if not callable(prepare):
            return
        if not self.initialized:
            raise CheckpointError("Restore the original provider store before local mutation")
        text, identity = packed(snapshot)
        prepare(
            contract.signed(
                {
                    "schema_version": "provider-ledger-store/v1",
                    "policy_digest": digest(self.policy),
                    "owner": self.policy["owner"],
                    "operation": "put",
                    "request_id": uuid4().hex,
                    "parent": self.parent,
                    "checkpoint": identity,
                    "snapshot": text,
                    "native_identity": self.identity,
                },
                self.key,
            )
        )

    def restore(self, *, persist_staged=True):
        head = self.call("head")
        local = export(self.journal, self.policy, self.key)
        staged = getattr(self.exchange, "staged_put", lambda: None)()
        if staged:
            text, identity = packed(local)
            parent = head["checkpoint"] if head else None
            if staged["checkpoint"] == parent:
                # The original proposal was already acknowledged independently.
                # Normal forward-only import below remains authoritative.
                self.exchange.retire_staged()
            elif (
                (not head and not local["rows"])
                or head
                and head["checkpoint"] == identity
                and head["snapshot"] == text
            ):
                # The local SQL transaction rolled back after preparation and
                # never dispatched its proposal. The authoritative remote/local
                # states agree; no acknowledged receipt is discarded.
                self.exchange.retire_staged()
            elif (
                staged["parent"] == parent
                and staged["checkpoint"] == identity
                and staged["snapshot"] == text
            ):
                # A verified pre-enqueue refusal left local rows ahead. Retain
                # them only with the exact signed proposal and original remote
                # parent. The store rechecks the CURRENT native write owner.
                unpack(text, identity, self.policy, self.key)
                self.parent, self.initialized, self.staged_write = parent, True, True
                if persist_staged:
                    self.save()
                compact(self.journal)
                return head
            else:
                raise PolicyError("Staged provider write no longer matches its original parent")
        if head:
            snapshot = unpack(head["snapshot"], head["checkpoint"], self.policy, self.key)
            if not forward_rows(local["rows"], snapshot["rows"]):
                raise PolicyError("Local provider receipts diverge; reconcile before restoration")
            if local != snapshot:
                with self.journal.transaction():
                    self.journal.connection.execute("DELETE FROM provider_hints")
                    for row in snapshot["rows"]:
                        self.journal.connection.execute(
                            "INSERT INTO provider_hints("
                            + ",".join(COLUMNS)
                            + ") VALUES("
                            + ",".join("?" for _ in COLUMNS)
                            + ")",
                            tuple(row[k] for k in COLUMNS),
                        )
            self.parent = head["checkpoint"]
        elif local["rows"]:
            raise PolicyError("Unanchored local provider receipts require inspection")
        compact(self.journal)
        self.initialized = True
        return head

    def save(self):
        if not self.initialized:
            raise CheckpointError("Restore the original provider store before processing")
        text, identity = packed(export(self.journal, self.policy, self.key))
        try:
            head = self.call(
                "put",
                parent=self.parent,
                checkpoint=identity,
                snapshot=text,
                native_identity=self.identity,
            )
        except (OSError, PolicyError, RemoteError) as exc:
            raise CheckpointError("Provider checkpoint was not confirmed") from exc
        if not head or head["checkpoint"] != identity or head["snapshot"] != text:
            raise CheckpointError("Provider checkpoint response differs from the original upload")
        self.parent = identity
        self.staged_write = False
        # This dedicated journal contains receipt metadata only. Compact its WAL
        # after the independent acknowledgement, before the native state archive.
        compact(self.journal)
        return identity

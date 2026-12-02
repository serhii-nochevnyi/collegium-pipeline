"""Bounded durable wake-up hints; provider refetch never grants delivery authority.

The caller authenticates native ingress before signing a hint. This ledger is
single-controller SQLite state, retained by its existing independent checkpoint.
It neither installs triggers nor dispatches agents or repository mutations.
"""

import hmac
import json
import re
import time
from uuid import uuid4

from . import epic_integration_contract as contract
from .credentials import DEV_SERVER
from .domain import PolicyError, digest
from .store import CheckpointError
from .transport import RemoteError

EVENTS = {
    "check_suite": {"completed"},
    "workflow_run": {"completed"},
    "pull_request_review": {"submitted"},
    "pull_request": {"opened", "reopened", "synchronize", "ready_for_review", "closed"},
}


def policy_checked(policy):
    if (
        not isinstance(policy, dict)
        or set(policy)
        != {
            "schema_version",
            "server",
            "project_id",
            "owner",
            "connection_id",
            "repository",
            "repository_id",
            "events",
            "max_receipts",
        }
        or policy["schema_version"] != "provider-events/v1"
        or policy["server"] != DEV_SERVER
        or not isinstance(policy["project_id"], str)
        or not re.fullmatch(r"prj_[0-9a-f]{32}", policy["project_id"])
        or not isinstance(policy["owner"], str)
        or not re.fullmatch(r"aut_[0-9a-f]{32}", policy["owner"])
        or not isinstance(policy["connection_id"], str)
        or not policy["connection_id"].startswith("ghc_")
        or not isinstance(policy["repository"], str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", policy["repository"])
        or any(part in {".", ".."} for part in policy["repository"].split("/"))
        or type(policy["repository_id"]) is not int
        or policy["repository_id"] <= 0
        or not isinstance(policy["events"], list)
        or not policy["events"]
        or any(not isinstance(event, str) or event not in EVENTS for event in policy["events"])
        or len(set(policy["events"])) != len(policy["events"])
        or type(policy["max_receipts"]) is not int
        or not 1 <= policy["max_receipts"] <= 512
    ):
        raise PolicyError("Provider hints require an explicit bounded DEV repository policy")
    return policy


def checked(proof, policy, key):
    policy_checked(policy)
    if (
        not key
        or not isinstance(proof, dict)
        or set(proof) != {"body", "mac"}
        or not isinstance(proof["body"], dict)
        or not isinstance(proof["mac"], str)
        or not hmac.compare_digest(proof["mac"], contract.signed(proof["body"], key)["mac"])
        or len(contract.encoded(proof)) > 8192
    ):
        raise PolicyError("Provider hint needs its bounded authenticated receipt")
    body = proof["body"]
    if (
        set(body)
        != {
            "schema_version",
            "policy_digest",
            "provider",
            "provenance",
            "delivery_id",
            "event",
            "action",
            "references",
            "payload_digest",
            "native_origin",
        }
        or body["schema_version"] != "provider-hint/v1"
        or body["policy_digest"] != digest(policy)
        or body["provider"] != "github"
        or not isinstance(body["provenance"], str)
        or body["provenance"] not in {"native-github", "manual-service"}
        or not isinstance(body["delivery_id"], str)
        or not 1 <= len(body["delivery_id"]) <= 200
        or not isinstance(body["event"], str)
        or body["event"] not in policy["events"]
        or not isinstance(body["action"], str)
        or body["action"] not in EVENTS[body["event"]]
        or not isinstance(body["references"], dict)
        or not body["references"]
        or not set(body["references"])
        <= {"pull_request", "workflow_run", "check_suite", "head_sha"}
        or not isinstance(body["native_origin"], dict)
        or set(body["native_origin"])
        != {"automation_id", "run_id", "attempt_id", "item_id", "event_digest"}
        or body["native_origin"]["automation_id"] != policy["owner"]
    ):
        raise PolicyError("Provider hint changed its admitted source or scope")
    for name in ("payload_digest",):
        contract.sha(body[name], 64)
    contract.sha(body["native_origin"]["event_digest"], 64)
    for name in ("run_id", "attempt_id", "item_id"):
        value = body["native_origin"][name]
        if not isinstance(value, str) or not 1 <= len(value) <= 200:
            raise PolicyError("Provider hint lacks its original native identity")
    for name, value in body["references"].items():
        if name == "head_sha":
            contract.sha(value)
        elif type(value) is not int or value <= 0:
            raise PolicyError("Provider references must be exact positive identifiers")
    identity = digest(
        {
            "project": policy["project_id"],
            "owner": policy["owner"],
            "connection": policy["connection_id"],
            "repository": policy["repository_id"],
            "provider": body["provider"],
            "provenance": body["provenance"],
            "delivery": body["delivery_id"],
        }
    )
    fingerprint = digest({k: v for k, v in body.items() if k != "native_origin"})
    return body, identity, fingerprint


class RefetchDeferred(RemoteError):
    """A read adapter's parsed Retry-After; no raw provider headers are persisted."""

    def __init__(self, seconds):
        if type(seconds) not in (int, float) or not 0 <= seconds <= 86400:
            raise PolicyError("Provider retry delay requires inspection")
        super().__init__("Provider read deferred")
        self.seconds = seconds


def owner_target(policy, row):
    target = row.get("target") or {}
    if (
        row.get("status") not in {"active", "paused"}
        or target.get("kind") != "script"
        or target.get("command") != "python3 provider-events/entry.py"
        or target.get("secrets") != ["project/PIPELINE_CONTROL_KEY"]
        or any(target.get(k) for k in ("mcp_servers", "variables"))
        or target.get("repositories")
        != [
            {
                "type": "github_repository",
                "url": "https://github.com/" + policy["repository"],
                "connection": policy["connection_id"],
                "access": "read",
            }
        ]
    ):
        raise PolicyError("Provider owner requires its exact read-only repository target")


class Ledger:
    def __init__(self, journal, policy, key, checkpoint, *, clock=time.time):
        self.journal, self.policy, self.key = journal, policy_checked(policy), key
        if not callable(checkpoint):
            raise PolicyError("Provider receipt processing needs independent persistence")
        self.checkpoint, self.clock = checkpoint, clock
        journal.connection.execute("""
            CREATE TABLE IF NOT EXISTS provider_hints (
                id TEXT PRIMARY KEY, policy_digest TEXT NOT NULL, fingerprint TEXT NOT NULL,
                proof TEXT NOT NULL, received_at REAL NOT NULL, state TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, available_at REAL NOT NULL DEFAULT 0,
                lease TEXT, lease_until REAL, observation_digest TEXT, refetched_at REAL,
                reason TEXT
            )
        """)

    def receive(self, proof):
        _, identity, fingerprint = checked(proof, self.policy, self.key)
        with self.journal.transaction():
            row = self.journal.connection.execute(
                "SELECT * FROM provider_hints WHERE id=?", (identity,)
            ).fetchone()
            if row is not None:
                if row["policy_digest"] != digest(self.policy) or row["fingerprint"] != fingerprint:
                    raise PolicyError(
                        "Conflicting provider redelivery cannot replace its original receipt"
                    )
                result = {"id": identity, "duplicate": True, "state": row["state"]}
            else:
                count = self.journal.connection.execute(
                    "SELECT COUNT(*) FROM provider_hints"
                ).fetchone()[0]
                if count >= self.policy["max_receipts"]:
                    raise PolicyError("Provider receipt capacity reached; witnesses preserved")
                self.journal.connection.execute(
                    "INSERT INTO provider_hints"
                    "(id,policy_digest,fingerprint,proof,received_at,state) "
                    "VALUES(?,?,?,?,?,?)",
                    (
                        identity,
                        digest(self.policy),
                        fingerprint,
                        json.dumps(proof),
                        self.clock(),
                        "pending",
                    ),
                )
                result = {"id": identity, "duplicate": False, "state": "pending"}
            self.check_size()
        # Redelivery must also retry persistence after a previous checkpoint failure.
        self.checkpoint()
        return result

    def process_one(self, read_state):
        now = self.clock()
        with self.journal.transaction():
            row = self.journal.connection.execute(
                "SELECT * FROM provider_hints WHERE policy_digest=? AND "
                "(state='pending' OR (state='retry' AND available_at<=?) OR "
                "(state='processing' AND lease_until<=?)) ORDER BY received_at,id LIMIT 1",
                (digest(self.policy), now, now),
            ).fetchone()
            if row is None:
                return None
            proof = json.loads(row["proof"])
            body, identity, fingerprint = checked(proof, self.policy, self.key)
            if identity != row["id"] or fingerprint != row["fingerprint"]:
                raise PolicyError("Persisted provider receipt differs from its original identity")
            lease = uuid4().hex
            self.journal.connection.execute(
                "UPDATE provider_hints SET state='processing',attempts=attempts+1,"
                "lease=?,lease_until=? WHERE id=?",
                (lease, now + 120, identity),
            )
            self.check_size()
        self.checkpoint()  # A refetch never starts before its claimed receipt is durable.
        try:
            # Payload, old status, conclusions and model/task content never reach
            # this callback. It must reread the actual current provider state.
            observed = read_state(
                {
                    "provider": body["provider"],
                    "repository": self.policy["repository"],
                    "repository_id": self.policy["repository_id"],
                    "connection_id": self.policy["connection_id"],
                    "references": body["references"],
                }
            )
            if not isinstance(observed, dict) or len(contract.encoded(observed)) > 16384:
                raise PolicyError("Provider refetch requires bounded current-state evidence")
        except CheckpointError:
            raise
        except (RemoteError, OSError) as exc:
            exhausted = row["attempts"] + 1 >= 8
            state = "held" if exhausted else "retry"
            self._finish(
                identity,
                lease,
                state=state,
                available_at=self.clock()
                + max(
                    min(300, 2 ** min(row["attempts"] + 1, 8)),
                    exc.seconds if isinstance(exc, RefetchDeferred) else 0,
                ),
                reason="provider_retry_exhausted" if exhausted else "provider_refetch_failed",
            )
            return {"id": identity, "state": state}
        except (PolicyError, ValueError, TypeError):
            self._finish(
                identity, lease, state="held", reason="provider_refetch_requires_inspection"
            )
            return {"id": identity, "state": "held"}
        self._finish(
            identity,
            lease,
            state="processed",
            observation_digest=digest(observed),
            refetched_at=self.clock(),
        )
        return {"id": identity, "state": "processed", "observation_digest": digest(observed)}

    def _finish(self, identity, lease, **fields):
        with self.journal.transaction():
            changed = self.journal.connection.execute(
                "UPDATE provider_hints SET "
                + ",".join(name + "=?" for name in fields)
                + ",lease=NULL,lease_until=NULL WHERE id=? AND state='processing' AND lease=?",
                (*fields.values(), identity, lease),
            ).rowcount
            if changed != 1:
                raise PolicyError(
                    "A stale provider processor cannot complete another owner's receipt"
                )
            self.check_size()
        self.checkpoint()

    def check_size(self):
        # Check inside the same SQL transaction, before committing local state
        # or starting a provider read. A full checkpoint keeps the prior durable
        # receipt/lease; it never becomes a local-ahead recovery problem.
        from .provider_checkpoint import export, packed

        snapshot = export(self.journal, self.policy, self.key)
        packed(snapshot)
        owner = getattr(self.checkpoint, "__self__", None)
        prepare = getattr(owner, "prepare", None)
        if callable(prepare):
            prepare(snapshot)

    def status(self):
        import zlib

        from .provider_checkpoint import MAX_PACKED, MAX_RAW, export

        raw = contract.encoded(export(self.journal, self.policy, self.key))
        compressed_size = len(zlib.compress(raw, 9))
        rows = self.journal.connection.execute(
            "SELECT state,COUNT(*) AS n FROM provider_hints WHERE policy_digest=? GROUP BY state",
            (digest(self.policy),),
        ).fetchall()
        diagnostics = self.journal.connection.execute(
            "SELECT MIN(CASE WHEN state='retry' THEN available_at "
            "WHEN state='processing' THEN lease_until "
            "WHEN state='pending' THEN received_at END) AS next_due,"
            "MAX(refetched_at) AS latest_refetch FROM provider_hints WHERE policy_digest=?",
            (digest(self.policy),),
        ).fetchone()
        states = {r["state"]: r["n"] for r in rows}
        retained = self.journal.connection.execute(
            "SELECT COUNT(*) FROM provider_hints"
        ).fetchone()[0]
        return {
            "states": states,
            "next_due": diagnostics["next_due"],
            "latest_refetch": diagnostics["latest_refetch"],
            "required_action": (
                "inspect_held_receipts"
                if states.get("held")
                else "receipt_capacity_reached"
                if retained >= self.policy["max_receipts"]
                else None
            ),
            "capacity": self.policy["max_receipts"],
            "capacity_kind": "receipt_ceiling_subject_to_snapshot_bytes",
            "snapshot_bytes": {
                "raw": len(raw),
                "raw_limit": MAX_RAW,
                "compressed": compressed_size,
                "compressed_limit": MAX_PACKED,
            },
            "retained": retained,
            "trigger_activation_performed": False,
            "delivery_authority": False,
        }

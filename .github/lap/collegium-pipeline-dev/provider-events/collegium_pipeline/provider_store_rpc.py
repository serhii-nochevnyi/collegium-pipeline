"""Frozen native checkpoint helper transport with a bounded original-call witness.

Only one unresolved request is retained. A lost acknowledgement observes its
original native item/run; no replacement POST is issued for that request.
"""

import json
import os
import re
import time
from pathlib import Path

from . import epic_integration_contract as contract
from .domain import PolicyError, digest
from .provider_checkpoint import verified
from .provider_events import policy_checked
from .transport import RemoteError


def binding_digest(row, code):
    return digest(
        {k: row.get(k) for k in ("project_id", "status", "target", "triggers", "limits")}
        | {"files": code.get("current", {}).get("files")}
    )


class Exchange:
    def __init__(
        self, policy, binding, http, key, directory, *, clock=time.monotonic, pause=time.sleep
    ):
        self.policy, self.http, self.key = policy_checked(policy), http, key
        if (
            getattr(http, "origin", None) != policy["server"]
            or not isinstance(binding, dict)
            or set(binding) != {"automation_id", "approved_digest"}
            or not isinstance(binding["automation_id"], str)
            or not re.fullmatch(r"aut_[0-9a-f]{32}", binding["automation_id"])
        ):
            raise PolicyError("Provider store needs its exact DEV helper binding")
        contract.sha(binding["approved_digest"], 64)
        self.binding, self.clock, self.pause = binding, clock, pause
        self.path = "/api/automations/" + binding["automation_id"]
        self.directory = Path(directory) / digest(policy)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.pending, self.last = self.directory / "pending.json", self.directory / "last.json"
        self.staged = self.directory / "staged.json"

    def scope(self):
        row, _ = self.http.request("GET", self.path)
        code, _ = self.http.request("GET", self.path + "/code")
        target = row.get("target") or {}
        current = code.get("current") or {}
        files = current.get("files") or {}
        if (
            row.get("id") != self.binding["automation_id"]
            or row.get("project_id") != self.policy["project_id"]
            or row.get("status") != "paused"
            or target.get("kind") != "script"
            or target.get("command") != "python3 provider-store/entry.py"
            or target.get("secrets") != ["project/PIPELINE_CONTROL_KEY"]
            or any(target.get(k) for k in ("repositories", "mcp_servers", "variables"))
            or type(current.get("version")) is not int
            or json.loads(files.get("provider-store/policy.json", "null")) != self.policy
            or binding_digest(row, code) != self.binding["approved_digest"]
        ):
            raise PolicyError("Provider store helper differs from its frozen code or scope")
        self.code_ref = "v" + str(current["version"])
        return self.code_ref

    def prepare(self, proof):
        # Called within the SQL mutation, before COMMIT. No network operation
        # can fail between local commit and creation of its exact signed proposal.
        if self.pending.exists():
            return  # Uncertain original requests must be reconciled first.
        if not getattr(self, "code_ref", None):
            raise PolicyError("Restore the verified helper before preparing local receipts")
        self.atomic(
            self.staged,
            {
                "request_digest": digest(proof),
                "proof": proof,
                "stage": "prepared",
                "remote_run": None,
                "item_id": None,
                "code_ref": self.code_ref,
            },
        )

    def __call__(self, proof):
        body = verified(proof, self.key)
        if (
            body.get("owner") != self.policy["owner"]
            or body.get("policy_digest") != digest(self.policy)
            or not isinstance(body.get("request_id"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", body["request_id"])
            or len(contract.encoded(proof)) > 200000
        ):
            raise PolicyError("Provider store RPC requires a bounded original signed request")
        code_ref = self.scope()
        identity = digest(proof)
        if self.pending.exists():
            record = json.loads(self.pending.read_text())
            if record.get("stage") == "not_enqueued":
                # The pinned native route refused before inserting an item.
                # Retain a signed PUT proposal so a new owner can reconcile its
                # unchanged parent; a HEAD refusal needs no write recovery.
                original = self.original(record, code_ref)
                if original["operation"] == "put":
                    self.atomic(self.staged, record)
                self.pending.unlink()
            else:
                result = self.observe(record, code_ref)
                self.finish(record)
                if record["request_digest"] == identity:
                    return result
        if self.last.exists():
            record = json.loads(self.last.read_text())
            if record["request_digest"] == identity:
                return self.observe({**record, "proof": proof}, code_ref)
        record = {
            "request_digest": identity,
            "proof": proof,
            "stage": "intent",
            "remote_run": None,
            "item_id": None,
            "code_ref": code_ref,
        }
        self.atomic(self.pending, record)  # Original identity exists before POST.
        try:
            ack, _ = self.http.request("POST", self.path + "/run", {"data": proof})
        except RemoteError as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            error = detail.get("error") or {}
            # HTTP status/unknown_outcome alone is insufficient: target startup
            # can fail after insertion. Only this native pre-enqueue limit is
            # recognized (run.rs/by_hand + limited.rs, pinned v0.299.0).
            no_item = (
                not exc.unknown_outcome
                and exc.status == 429
                and isinstance(error, dict)
                and error.get("code") == "automation_limit"
                and isinstance(error.get("message"), str)
                and error["message"].startswith("runs_per_hour:")
            )
            record["stage"] = "not_enqueued" if no_item else "unknown"
            self.atomic(self.pending, record)
            raise
        record.update(
            stage="submitted",
            remote_run=(ack.get("run") or {}).get("id"),
            item_id=(ack.get("item") or {}).get("id"),
        )
        self.atomic(self.pending, record)
        result = self.observe(record, code_ref)
        self.finish(record)
        return result

    def original(self, record, code_ref):
        proof = record.get("proof")
        if (
            not isinstance(proof, dict)
            or digest(proof) != record.get("request_digest")
            or record.get("code_ref") != code_ref
        ):
            raise PolicyError("Original provider RPC needs inspection before another call")
        request = verified(proof, self.key)
        if request.get("owner") != self.policy["owner"] or request.get("policy_digest") != digest(
            self.policy
        ):
            raise PolicyError("Persisted provider RPC belongs to another admitted policy")
        return request

    def staged_put(self, code_ref=None):
        if not self.staged.exists():
            return None
        record = json.loads(self.staged.read_text())
        body = self.original(record, code_ref or self.scope())
        if (
            record.get("stage") not in {"not_enqueued", "prepared"}
            or body.get("operation") != "put"
        ):
            raise PolicyError("Provider recovery needs its original unsubmitted write")
        return body

    def retire_staged(self):
        self.staged.unlink(missing_ok=True)

    def observe(self, record, code_ref):
        request = self.original(record, code_ref)
        proof = record["proof"]
        if record.get("stage") not in {"intent", "unknown", "submitted"}:
            raise PolicyError("Provider RPC requires its original native observation")
        deadline = self.clock() + 120
        while self.clock() < deadline:
            remote_run = record.get("remote_run")
            if not remote_run:
                history, _ = self.http.request("GET", self.path + "/runs?limit=100")
                matches = []
                for summary in history.get("runs", []):
                    if record.get("item_id") and summary.get("item_id") != record["item_id"]:
                        continue
                    detail, _ = self.http.request("GET", self.path + "/runs/" + summary["id"])
                    if (detail.get("item") or {}).get("event", {}).get("data") == proof:
                        matches.append(detail["id"])
                if len(matches) > 1:
                    raise PolicyError("Provider RPC has ambiguous original native run identity")
                if matches:
                    record["remote_run"] = remote_run = matches[0]
                    self.atomic(self.pending, record)
            if remote_run:
                row, _ = self.http.request("GET", self.path + "/runs/" + remote_run)
                item = row.get("item") or {}
                event = item.get("event") or {}
                if (
                    row.get("id") != remote_run
                    or row.get("automation_id") != self.binding["automation_id"]
                    or row.get("code_ref") != code_ref
                    or item.get("source") != "manual"
                    or event.get("type") != "lap.automation.manual"
                    or event.get("data") != proof
                    or record.get("item_id")
                    and row.get("item_id") != record["item_id"]
                ):
                    raise PolicyError("Provider RPC differs from its original native request")
                if row.get("status") not in {"queued", "running", "waiting"}:
                    if row.get("status") != "succeeded" or row.get("output_cut") is not False:
                        raise PolicyError("Provider store native run did not confirm persistence")
                    result = json.loads(row.get("output_tail") or "null")
                    body = verified(result, self.key)
                    if (
                        body.get("policy_digest") != digest(self.policy)
                        or body.get("owner") != self.policy["owner"]
                        or body.get("request_id") != request["request_id"]
                    ):
                        raise PolicyError("Provider store receipt belongs to another request")
                    return result
            self.pause(1)
        raise RemoteError(
            "Observe the original provider store RPC before continuing",
            unknown_outcome=request.get("operation") == "put",
        )

    def finish(self, record):
        self.atomic(self.last, {k: v for k, v in record.items() if k != "proof"})
        original = record["proof"]["body"]
        if original["operation"] == "put" and self.staged.exists():
            staged = self.staged_put(record["code_ref"])
            if original["checkpoint"] == staged["checkpoint"]:
                self.retire_staged()
        self.pending.unlink(missing_ok=True)

    @staticmethod
    def atomic(path, record):
        temporary = path.with_suffix(".tmp")
        with temporary.open("w") as stream:
            os.chmod(temporary, 0o600)
            stream.write(json.dumps(record, separators=(",", ":")))
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)

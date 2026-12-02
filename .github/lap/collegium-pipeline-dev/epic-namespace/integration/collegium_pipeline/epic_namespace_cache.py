"""Helper-only filesystem cache and current native-owner verification."""

import base64
import fcntl
import json
import os
import tempfile
import time
from pathlib import Path

from . import epic_integration_contract as contract
from .epic_namespace import (
    PART,
    STATE_LIMIT,
    current_authority,
    decoded_context,
    policy_checked,
    receipt,
    ref_checked,
    sha,
    verified_request,
)


def parent_checked(body, policy, http):
    """Verify the current person-started controller, not an earlier cached owner."""
    caller, ref = body["native_identity"], body["ref"]
    path = "/api/automations/" + policy["owner"]
    owner, _ = http.request("GET", path)
    run, _ = http.request("GET", path + "/runs/" + caller["run_id"])
    attempts = run.get("attempts") or []
    item = run.get("item") or {}
    event = item.get("event") or {}
    data = event.get("data") or {}
    if (
        owner.get("project_id") != policy["project_id"]
        or owner.get("status") != "paused"
        or owner.get("running_run_id") != caller["run_id"]
        or run.get("id") != caller["run_id"]
        or run.get("automation_id") != policy["owner"]
        or run.get("status") != "running"
        or run.get("started_by", {}).get("kind") != "person"
        or not 1 <= len(attempts) <= 2
        or attempts[0].get("n") != 1
        or attempts[-1].get("id") != caller["attempt_id"]
        or attempts[-1].get("status") != "running"
        or attempts[-1].get("n") != len(attempts)
        or len(attempts) == 2
        and (attempts[0].get("status") != "failed" or attempts[0].get("reason") != "executor_lost")
        or item.get("source") != "manual"
        or event.get("type") != "lap.automation.manual"
        or data.get("action") != "epic"
        or data.get("profile") != "epic-template"
        or data.get("operation") not in {"start", "start-jira", "resume"}
    ):
        raise ValueError("Namespace effect lacks its current person-started native owner")
    if data["operation"] == "resume":
        if data.get("run_id") != ref["origin"]["root_id"]:
            raise ValueError("Namespace resume belongs to another canonical root")
    elif data["operation"] == "start":
        if ref["intake"] != {"source": "snapshot"}:
            raise ValueError("Snapshot native start cannot authorize another intake source")
        graph = data.get("graph")
        if (
            not isinstance(graph, dict)
            or len(json.dumps(graph).encode()) > 1_000_000
            or contract.identity(contract.normalized_graph(graph, policy["allowed_paths"]))
            != ref["graph_digest"]
        ):
            raise ValueError("Namespace start differs from its accepted graph")
    elif ref["intake"]["source"] != "jira" or data.get("key") not in {
        ref["intake"]["key"],
        ref["intake"]["issue_id"],
    }:
        raise ValueError("Namespace Jira start differs from its canonical intake")


def _atomic(path, data):
    descriptor, temporary = tempfile.mkstemp(prefix=".context-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class ContextCache:
    def __init__(self, directory, policy):
        self.directory, self.policy = Path(directory), policy_checked(policy)

    def path(self, ref):
        ref_checked(ref, self.policy)
        path = self.directory / ref["origin"]["root_id"]
        if self.directory.is_symlink() or path.is_symlink():
            raise ValueError("Context cache path is not a private state directory")
        return path

    def load(self, ref):
        path = self.path(ref)
        binding, content = path / "binding.json", path / "context.z"
        if binding.is_symlink() or content.is_symlink():
            raise ValueError("Context cache files must be regular owned files")
        if not binding.exists():
            return None
        if json.loads(binding.read_text()) != ref:
            raise ValueError("A canonical epic cannot replace its frozen context")
        return decoded_context(content.read_bytes(), ref, self.policy)

    def budget(self, incoming):
        paths = [p for p in self.directory.rglob("*") if p.is_file()]
        if (
            sum(p.stat().st_size for p in paths) + (len(paths) + 4) * 4096 + incoming + 65_536
            > STATE_LIMIT
        ):
            raise ValueError("Active context cache budget exhausted; no owner was deleted")

    def parts(self, ref):
        path = self.path(ref)
        upload = path / "upload.json"
        if upload.is_symlink():
            raise ValueError("Context upload must be an owned state file")
        if not upload.exists():
            return {}
        if json.loads(upload.read_text()) != ref:
            raise ValueError("Pending context belongs to another immutable graph")
        result = {}
        for n in range((ref["packed_size"] + PART - 1) // PART):
            part = path / ("part-" + str(n))
            if part.is_symlink():
                raise ValueError("Context part must be an owned state file")
            if part.exists():
                data = part.read_bytes()
                if len(data) != min(PART, ref["packed_size"] - n * PART):
                    raise ValueError("Cached context part length differs")
                result[str(n)] = sha(data)
        return result

    def handle(self, proof, key, authorize, *, now=time.time):
        body = verified_request(proof, self.policy, key)
        ref, operation, payload = body["ref"], body["operation"], body["payload"]
        if operation not in {"context-observe", "context-part", "context-finish"}:
            raise ValueError("Unknown context transfer operation")
        if body["purpose"] != ("observe" if operation == "context-observe" else "context-write"):
            raise ValueError("Context authority cannot be promoted to another purpose")
        if operation in {"context-observe", "context-finish"} and payload is not None:
            raise ValueError("Context observation/finish takes no caller-selected payload")
        complete = self.load(ref) is not None
        if operation == "context-observe":
            return receipt(body, key, complete=complete, parts={} if complete else self.parts(ref))
        current_authority(body, now=now)
        authorize(body)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = self.directory / "context.lock"
        if lock_path.is_symlink():
            raise ValueError("Context lock must be an owned state file")
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._write(body, key, authorize, now=now)

    def _write(self, body, key, authorize, *, now):
        ref, operation, payload = body["ref"], body["operation"], body["payload"]
        complete = self.load(ref) is not None
        current_authority(body, now=now)
        authorize(body)
        path = self.path(ref)
        if operation == "context-part":
            if not isinstance(payload, dict) or set(payload) != {"index", "data"}:
                raise ValueError("Context part needs exactly its index and bytes")
            index = payload["index"]
            parts = (ref["packed_size"] + PART - 1) // PART
            if (
                type(index) is not int
                or not 0 <= index < parts
                or not isinstance(payload["data"], str)
                or len(payload["data"]) > PART * 4 // 3 + 4
            ):
                raise ValueError("Context part index or wire length differs")
            data = base64.b64decode(payload["data"], validate=True)
            if len(data) != min(PART, ref["packed_size"] - index * PART):
                raise ValueError("Context part has the wrong byte length")
            if complete:
                sealed = (path / "context.z").read_bytes()[index * PART : (index + 1) * PART]
                if sealed != data:
                    raise ValueError("Sealed context part cannot change after acknowledgement")
                return receipt(body, key, complete=True)
            upload, part = path / "upload.json", path / ("part-" + str(index))
            if upload.is_symlink() or part.is_symlink():
                raise ValueError("Context upload files must be owned state files")
            if upload.exists() and json.loads(upload.read_text()) != ref:
                raise ValueError("Pending context belongs to another immutable graph")
            if part.exists():
                if part.read_bytes() != data:
                    raise ValueError("Context part cannot change after acknowledgement")
                return receipt(body, key, complete=False, parts={str(index): sha(data)})
            self.budget(len(data))
            current_authority(body, now=now)
            authorize(body)
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not upload.exists():
                _atomic(upload, contract.encoded(ref))
            _atomic(part, data)
            return receipt(body, key, complete=False, parts={str(index): sha(data)})
        if complete:
            return receipt(body, key, complete=True)
        upload = path / "upload.json"
        if not upload.exists() or json.loads(upload.read_text()) != ref:
            raise ValueError("Context transfer is incomplete or belongs to another graph")
        packed = b"".join(
            (path / ("part-" + str(n))).read_bytes()
            for n in range((ref["packed_size"] + PART - 1) // PART)
        )
        decoded_context(packed, ref, self.policy)
        self.budget(len(packed))
        current_authority(body, now=now)
        authorize(body)
        _atomic(path / "context.z", packed)
        _atomic(path / "binding.json", contract.encoded(ref))
        for part in path.glob("part-*"):
            part.unlink()
        upload.unlink()
        return receipt(body, key, complete=True)

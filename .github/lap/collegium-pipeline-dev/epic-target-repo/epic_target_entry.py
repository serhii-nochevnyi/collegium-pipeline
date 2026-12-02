"""Separately packaged typed target helper; no ordinary GitHub write endpoint."""

import fcntl
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import epic_target_broker as backend
import native_github_broker as native

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import target_authority as authority
from collegium_pipeline import target_probe as probe_close
from collegium_pipeline import target_revision as target
from collegium_pipeline.transport import JsonHttp, RemoteError


def reserve(directory, core):
    path = directory / "action.json"
    if path.is_symlink():
        raise ValueError("Target reservation must be an owned state file")
    if path.exists():
        if json.loads(path.read_text()) != core:
            raise ValueError("A target revision cannot replace its original reserved intent")
        return
    fd, temporary = tempfile.mkstemp(prefix=".target-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(contract.encoded(core))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def handle(
    policy,
    request,
    directory,
    key,
    http,
    *,
    read=None,
    remote=None,
    now=time.time,
    probe_policy=None,
):
    target.policy_checked(policy)
    prefix = "/repos/" + policy["repository"] + "/epic-target"
    if not isinstance(request, dict) or set(request) != {"method", "path", "payload"}:
        raise ValueError("Target helper requires one exact typed request")
    if request["path"] in {prefix + "/probe-close", prefix + "/probe-close/observe"}:
        return handle_probe_close(
            policy, probe_policy, request, directory, key, http, read=read, now=now
        )
    observing = request["method"] == "GET" and request["path"] == prefix + "/observe"
    if not observing and (request["method"] != "TARGET_REVISION" or request["path"] != prefix):
        raise ValueError("Target helper exposes only target revision and original readback")
    payload = request["payload"]
    if not isinstance(payload, dict) or set(payload) != {"proof", "settlement", "children"}:
        raise ValueError("Target helper needs its complete immutable witness")
    proof = target.verified(payload["proof"], policy, key)
    body, core = proof["body"], proof["body"]["core"]
    if body["purpose"] != ("observe" if observing else "write"):
        raise ValueError("Target observation cannot be promoted to a write")
    authority.settlement_checked(payload["settlement"], core, policy)
    read = read or (lambda path: native.http_request("GET", path)[1])

    def authorize(frame, scope):
        authority.authorize(frame, scope, payload["settlement"], http)

    def apply():
        return backend.apply(
            proof,
            policy,
            key,
            read,
            children=payload["children"],
            authorize=authorize,
            now=now,
            remote=remote,
            authorize_final=lambda frame, scope: authority.owner_checked(frame, scope, http),
        )

    if observing:
        result = apply()
        return 200, {"observed": result is not None, **(result or {})}
    authority.owner_checked(body, policy, http)
    if not body["issued_at"] - 30 <= now() <= body["expires_at"]:
        raise native.PreEffectRefused("Target authority expired before reservation")
    directory = Path(directory)
    if directory.is_symlink():
        raise ValueError("Target reservation must have an owned state directory")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = directory / "writer.lock"
    if lock.is_symlink():
        raise ValueError("Target writer lock must be an owned state file")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            reserve(directory, core)
            return 200, apply()
        except (ValueError, subprocess.CalledProcessError) as exc:
            # The backend wraps every push/post-push error as unknown. These
            # exceptions reached no Git publication boundary, not a retry waiver.
            raise native.PreEffectRefused("Target pre-effect policy refused") from exc


def handle_probe_close(policy, probe_policy, request, directory, key, http, *, read, now):
    prefix = "/repos/" + policy["repository"] + "/epic-target/probe-close"
    observing = request["method"] == "GET" and request["path"] == prefix + "/observe"
    if not observing and (request["method"] != "PROBE_CLOSE" or request["path"] != prefix):
        raise ValueError("Only typed exact-probe closure and original observation are allowed")
    payload = request["payload"]
    if not isinstance(payload, dict) or set(payload) != {"proof"}:
        raise ValueError("Probe closure needs its complete signed original proof")
    frame = probe_close.verified(payload["proof"], probe_policy, policy, key)
    if frame["purpose"] != ("observe" if observing else "write"):
        raise ValueError("Probe observation cannot authorize a close write")
    reader = read or (lambda path: native.http_request("GET", path)[1])

    def apply():
        return probe_close.apply(
            payload["proof"], probe_policy, policy, key, http, reader, native.http_request, now=now
        )

    if observing:
        result = apply()
        return 200, {"observed": result is not None, **(result or {})}
    owner = {
        "core": frame["core"]["target_core"],
        "purpose": "write",
        "native_identity": frame["native_identity"],
    }
    authority.owner_checked(owner, policy, http, allow_resume=True)
    if not frame["issued_at"] - 30 <= now() <= frame["expires_at"]:
        raise native.PreEffectRefused("Probe close authority expired before reservation")
    directory = Path(directory)
    if directory.is_symlink():
        raise ValueError("Probe close requires its owned state directory")
    directory = directory / "probe-close"
    if directory.is_symlink():
        raise ValueError("Probe close requires its owned state directory")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = directory / "writer.lock"
    if lock.is_symlink():
        raise ValueError("Probe close lock must be an owned state file")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            reserve(directory, frame["core"])
            return 200, apply()
        except ValueError as exc:
            raise native.PreEffectRefused("Probe close pre-effect policy refused") from exc


def main():
    request = {}
    try:
        policy = json.loads(Path("target_scope.json").read_text())
        request = native.decode_request(json.loads(Path("/job/event.json").read_text())["data"])
        key = os.environ.get("PIPELINE_CONTROL_KEY", "")
        http = JsonHttp(policy["server"], {"X-Api-Key": key}, timeout=30)
        status, body = handle(
            policy,
            request,
            Path(os.environ.get("ARANARIUM_STATE_DIR", "/state")) / "epic-target",
            key,
            http,
            probe_policy=(
                json.loads(Path("target_probe_scope.json").read_text())
                if Path("target_probe_scope.json").is_file()
                else None
            ),
        )
    except native.PreEffectRefused:
        status, body = 400, {"code": "broker_pre_effect_refused", "effect_not_started": True}
    except ValueError:
        status, body = 400, {"code": "broker_scope_refused"}
    except (
        OSError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
        RemoteError,
        backend.TargetOutcomeUnknown,
        probe_close.CloseOutcomeUnknown,
    ):
        status, body = 500, {"code": "broker_operation_unresolved"}
    print(
        native.MARKER
        + json.dumps({"request_digest": native.identity(request), "status": status, "body": body})
    )


if __name__ == "__main__":
    main()

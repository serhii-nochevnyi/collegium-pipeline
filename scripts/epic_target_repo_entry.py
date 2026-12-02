"""Typed repository helper: one canonical target revision and original-probe close."""

import fcntl
import json
import os
import subprocess
import time
from pathlib import Path

import epic_target_broker as backend
import epic_target_entry as literal_entry
import native_github_broker as native

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import target_repo, target_repo_authority, target_repo_probe
from collegium_pipeline.transport import JsonHttp, RemoteError


def handle(
    policy,
    request,
    directory,
    key,
    http,
    identity,
    *,
    read=None,
    write=None,
    remote=None,
    now=time.time,
):
    target_repo.policy_checked(policy)
    if not isinstance(request, dict) or set(request) != {"method", "path", "payload"}:
        raise ValueError("Repository target helper requires one typed request")
    prefix = "/repos/" + policy["namespace"]["repository"] + "/epic-target-repo"
    routes = {
        ("TARGET_REPO_REVISION", prefix): ("target", False),
        ("GET", prefix + "/observe"): ("target", True),
        ("TARGET_REPO_PROBE_CLOSE", prefix + "/probe-close"): ("probe-close", False),
        ("GET", prefix + "/probe-close/observe"): ("probe-close", True),
    }
    selected = routes.get((request["method"], request["path"]))
    if selected is None:
        raise ValueError("Repository target helper has no generic repository write route")
    operation, observing = selected
    wire = request["payload"]
    owner, literal, probe = target_repo_authority.checked(wire, policy, key)
    if owner["operation"] != operation or owner["purpose"] != ("observe" if observing else "write"):
        raise ValueError("Repository target route cannot change its exact operation or purpose")
    inner = wire["request"]

    def gate():
        target_repo_authority.helper_checked(
            wire, policy, key, http, identity, request, native.decode_request
        )
        target_repo_authority.authorize(wire, policy, key, http)

    reader = read or (lambda path: native.http_request("GET", path)[1])
    writer = write or native.http_request

    def apply():
        if operation == "target":
            return backend.apply(
                inner["proof"],
                literal,
                key,
                reader,
                children=inner["children"],
                authorize=lambda frame, scope: gate(),
                authorize_final=lambda frame, scope: gate(),
                now=now,
                remote=remote,
            )
        return target_repo_probe.apply(
            inner["proof"],
            probe,
            literal,
            key,
            http,
            reader,
            writer,
            owner_check=gate,
            now=now,
        )

    # First authenticate this exact executing helper and request. Only then can
    # an initial owner/settlement denial prove that no repository effect began.
    target_repo_authority.helper_checked(
        wire, policy, key, http, identity, request, native.decode_request
    )
    try:
        target_repo_authority.authorize(wire, policy, key, http)
    except ValueError as exc:
        if observing:
            raise
        raise native.PreEffectRefused("Repository target pre-effect owner refused") from exc
    if observing:
        result = apply()
        return 200, {"observed": result is not None, **(result or {})}
    if not owner["issued_at"] - 30 <= now() <= owner["expires_at"]:
        raise native.PreEffectRefused("Repository target authority expired before reservation")
    base = Path(directory)
    if base.is_symlink():
        raise ValueError("Repository target state must be an owned directory")
    root = base / literal["root_id"]
    if root.is_symlink():
        raise ValueError("Repository target root state must be owned")
    state = root / operation
    if state.is_symlink():
        raise ValueError("Repository target reservation must be owned")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = state / "writer.lock"
    if lock.is_symlink():
        raise ValueError("Repository target writer lock must be owned")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            literal_entry.reserve(
                state,
                {
                    "capability_digest": contract.identity(wire["capability"]),
                    "core": inner["proof"]["body"]["core"],
                },
            )
            return 200, apply()
        except (ValueError, subprocess.CalledProcessError) as exc:
            # Effect adapters wrap push/PATCH and post-effect failures as unknown.
            raise native.PreEffectRefused("Repository target pre-effect policy refused") from exc


def main():
    request = {}
    try:
        policy = json.loads(Path("target_repo_scope.json").read_text())
        request = native.decode_request(json.loads(Path("/job/event.json").read_text())["data"])
        key = os.environ.get("PIPELINE_CONTROL_KEY", "")
        http = JsonHttp(policy["namespace"]["server"], {"X-Api-Key": key}, timeout=30)
        identity = {
            "automation_id": os.environ.get("LAP_AUTOMATION_ID"),
            "run_id": os.environ.get("LAP_RUN_ID"),
            "attempt_id": os.environ.get("LAP_ATTEMPT_ID"),
        }
        status, body = handle(
            policy,
            request,
            Path(os.environ.get("ARANARIUM_STATE_DIR", "/state")) / "epic-target-repo",
            key,
            http,
            identity,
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
        target_repo_probe.CloseOutcomeUnknown,
    ):
        status, body = 500, {"code": "broker_operation_unresolved"}
    print(
        native.MARKER
        + json.dumps({"request_digest": native.identity(request), "status": status, "body": body})
    )


if __name__ == "__main__":
    main()

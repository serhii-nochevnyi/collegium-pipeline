"""Authenticated current-native restore after an exited child or executor-lost retry."""

import hmac
import json
from pathlib import Path

from .domain import PolicyError
from .recovery import mac


def current_attempt(row, identity, *, recovery=False):
    attempts = row.get("attempts") or []
    if len(attempts) not in ({1, 2} if recovery else {1}):
        return False
    latest = attempts[-1]
    if (
        latest.get("id") != identity["attempt_id"]
        or latest.get("status") != "running"
        or latest.get("n", 1) != len(attempts)
    ):
        return False
    return len(attempts) == 1 or (
        attempts[0].get("n") == 1
        and attempts[0].get("status") == "failed"
        and attempts[0].get("reason") == "executor_lost"
    )


def prepare(event, state, config, environ, http, hooks, *, profiles=None):
    identity = hooks["cloud_identity"](environ)
    witness = environ.get("PIPELINE_AUTOMATIC_RECOVERY")
    current, _ = http.request(
        "GET", "/api/automations/" + identity["automation_id"] + "/runs/" + identity["run_id"]
    )
    native_retry = len(current.get("attempts") or []) == 2
    if not witness and not native_retry:
        return False
    if not current_attempt(current, identity, recovery=True):
        raise PolicyError("Automatic recovery has no verified running attempt")
    if witness:
        path = state / "automatic-restart.json"
        if Path(witness).resolve() != path.resolve():
            raise PolicyError("Automatic restart witness leaves its state directory")
        value = json.loads(path.read_text())
        signature = value.pop("mac", "")
        if (
            not hmac.compare_digest(mac(value, environ["PIPELINE_CONTROL_KEY"]), str(signature))
            or any(value.get(k) != identity[k] for k in identity)
            or value.get("generation") not in {1, 2, 3}
            or value.get("exit_code") not in {75, -9, -15, 137, 143}
        ):
            raise PolicyError("Automatic restart witness is invalid")
    from .decision_handoff import person_run

    person_run(http, identity, event, recoverable=True)
    result = hooks["reconcile_controller"](
        config,
        state,
        http,
        environ["PIPELINE_CONTROL_KEY"],
        profiles=profiles,
        current_identity=identity,
    )
    print(
        "COLLEGIUM_AUTOMATIC_RECOVERY="
        + json.dumps(
            {
                "run_id": identity["run_id"],
                "attempt_id": identity["attempt_id"],
                "checkpoint": result.get("checkpoint"),
                "external_mutations": result.get("external_mutations", 0),
            }
        ),
        flush=True,
    )
    return True


def temporary_failure(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if type(exc).__name__ == "RemoteError":
            return bool(
                getattr(exc, "unknown_outcome", False)
                or getattr(exc, "status", 0) == 0
                or getattr(exc, "status", 0) >= 500
            )
        exc = exc.__cause__
    return False

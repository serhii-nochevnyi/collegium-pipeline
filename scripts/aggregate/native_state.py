"""DEV committed-state metadata. No archive or paid-effect authority is granted."""

import re

from .ledger import Denied
from .origin import DEV, binding_digest


def identity(value, prefix):
    return isinstance(value, str) and re.fullmatch(prefix + r"_[a-f0-9]{32}", value)


def item_identity(value):
    # Native sortable_id("itm"): now_ms minimum width13 + sequence width6,
    # then underscore +12 random hex digits. It is not a UUID-style identifier.
    return isinstance(value, str) and re.fullmatch(r"itm_[0-9]{19,25}_[a-f0-9]{12}", value)


def owner_checked(http, binding):
    if (
        getattr(http, "origin", None) != DEV
        or not isinstance(binding, dict)
        or set(binding) != {"project_id", "automation_id", "approved_digest"}
        or not identity(binding["project_id"], "prj")
        or not identity(binding["automation_id"], "aut")
        or not isinstance(binding["approved_digest"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", binding["approved_digest"])
    ):
        raise Denied("native_state_binding_differ")
    path = "/api/automations/" + binding["automation_id"]
    row, _ = http.request("GET", path)
    code, _ = http.request("GET", path + "/code")
    if (
        row.get("id") != binding["automation_id"]
        or row.get("project_id") != binding["project_id"]
        or row.get("status") != "paused"
        or (row.get("target") or {}).get("kind") != "script"
        or type((code.get("current") or {}).get("version")) is not int
        or binding_digest(row, code) != binding["approved_digest"]
    ):
        raise Denied("native_state_owner_or_code_differ")
    return path, code["current"]


def current_version(http, path):
    value, _ = http.request("GET", path + "/state/versions")
    rows = value.get("versions")
    if not isinstance(rows, list) or "current" not in value:
        raise Denied("native_state_versions_differ")
    if not rows and value.get("current") is None:
        return None
    if (
        not rows
        or any(
            not isinstance(r, dict)
            or type(r.get("version")) is not int
            or r["version"] < 1
            or type(r.get("committed_at")) is not int
            or r["committed_at"] <= 0
            or not identity(r.get("written_by_attempt"), "att")
            or type(r.get("is_current")) is not bool
            for r in rows
        )
        or len({r["version"] for r in rows}) != len(rows)
    ):
        raise Denied("native_state_versions_differ")
    current = [r for r in rows if r["is_current"]]
    if (
        len(current) != 1
        or current[0]["version"] != max(r["version"] for r in rows)
        or value.get("current") != current[0]["version"]
    ):
        raise Denied("native_state_rollback_or_current_differ")
    return current[0]


def committed(http, binding, *, allow_advance=False):
    """Resolve one current native producer with bounded GETs; no archive/grant."""
    if type(allow_advance) is not bool:
        raise Denied("native_state_observation_mode_differ")
    path, code = owner_checked(http, binding)
    state = current_version(http, path)
    if state is None:
        _, after_code = owner_checked(http, binding)
        after = current_version(http, path)
        if code != after_code or after is not None:
            raise Denied("native_state_moved_during_observation")
        return {"state": "no_committed_history", "native_grant": False}
    history, _ = http.request("GET", path + "/runs?limit=32")
    candidates = history.get("runs")
    if not isinstance(candidates, list) or len(candidates) > 32:
        raise Denied("native_state_history_differ")
    found = None
    for candidate in candidates:
        run_id = candidate.get("id") if isinstance(candidate, dict) else None
        if not identity(run_id, "run"):
            raise Denied("native_state_history_differ")
        detail, _ = http.request("GET", path + "/runs/" + run_id)
        attempts = detail.get("attempts") or []
        if any(a.get("id") == state["written_by_attempt"] for a in attempts):
            if (
                detail.get("id") != run_id
                or detail.get("automation_id") != binding["automation_id"]
                or detail.get("status") != "succeeded"
                or detail.get("code_ref") != "v" + str(code["version"])
                or not attempts
                or attempts[-1].get("id") != state["written_by_attempt"]
                or attempts[-1].get("status") != "succeeded"
                or not attempts[-1].get("ended_at")
            ):
                raise Denied("native_state_producer_not_successful_current_code")
            found = run_id
            break
    if found is None:
        raise Denied("native_state_producer_unresolved")
    _, after_code = owner_checked(http, binding)
    after = current_version(http, path)
    if (
        code != after_code
        or after is None
        or (not allow_advance and state != after)
        or (allow_advance and after["version"] < state["version"])
        or (allow_advance and after["version"] == state["version"] and state != after)
    ):
        raise Denied("native_state_moved_during_observation")
    return {
        "state": "committed_metadata",
        "owner": dict(binding),
        "version": state["version"],
        "producer_run": found,
        "producer_attempt": state["written_by_attempt"],
        "committed_at": state["committed_at"],
        "code_ref": "v" + str(code["version"]),
        "native_grant": False,
    }

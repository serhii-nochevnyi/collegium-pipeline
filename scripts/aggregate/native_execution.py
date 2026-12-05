"""Authority executor/base checks before mutation; never issues grants."""

import json
import re

from . import bindings, custody, native_state, origin, state_file
from .ledger import Denied, digest, encoded

COMMAND = "python3 aggregate/entry.py"
SETTINGS = "aggregate/settings.json"
UPGRADE = "aggregate/upgrade.json"
UPGRADE_FIELDS = frozenset(
    {
        "schema_version",
        "server",
        "binding",
        "policy_digest",
        "native",
        "archive_sha256",
        "part_sha256",
        "snapshot_digest",
        "obligations",
        "native_grant",
        "executable_migration",
    }
)


def current(http, config, writer, event):
    writer = json.loads(encoded(custody.context_checked(writer)))
    if (
        getattr(http, "origin", None) != origin.DEV
        or not isinstance(config, dict)
        or set(config) != {"project_id", "policy", "sources"}
        or writer["project_id"] != config["project_id"]
        or not isinstance(config["sources"], list)
    ):
        raise Denied("authority_executor_configuration_differ")
    path = "/api/automations/" + writer["automation_id"]
    row, _ = http.request("GET", path)
    code, _ = http.request("GET", path + "/code")
    native, _ = http.request("GET", path + "/runs/" + writer["run_id"])
    target, revision = row.get("target") or {}, code.get("current") or {}
    attempts, item = native.get("attempts") or [], native.get("item") or {}
    if (
        row.get("id") != writer["automation_id"]
        or row.get("project_id") != writer["project_id"]
        or row.get("status") != "paused"
        or row.get("running_run_id") != writer["run_id"]
        or target.get("kind") != "script"
        or target.get("command") != COMMAND
        or target.get("secrets") != ["project/PIPELINE_CONTROL_KEY"]
        or any(target.get(k) for k in ("repositories", "mcp_servers", "variables"))
        or type(revision.get("version")) is not int
        or json.loads((revision.get("files") or {}).get(SETTINGS, "null")) != config
        or native.get("id") != writer["run_id"]
        or native.get("automation_id") != writer["automation_id"]
        or native.get("status") != "running"
        or native.get("code_ref") != "v" + str(revision["version"])
        or len(attempts) not in {1, 2}
        or attempts[-1].get("id") != writer["attempt_id"]
        or attempts[-1].get("status") != "running"
        or attempts[-1].get("n") != len(attempts)
        or "state_base_version" not in attempts[-1]
        or len(attempts) == 2
        and (attempts[0].get("status") != "failed" or attempts[0].get("reason") != "executor_lost")
        or item.get("source") != "manual"
        or item.get("event", {}).get("type") != "lap.automation.manual"
        or item.get("event", {}).get("data") != event
    ):
        raise Denied("authority_native_executor_is_not_current")
    base = attempts[-1]["state_base_version"]
    if base is not None and (type(base) is not int or base < 1):
        raise Denied("authority_native_base_version_differ")
    return {
        "writer": writer,
        "binding": {
            "project_id": writer["project_id"],
            "automation_id": writer["automation_id"],
            "approved_digest": origin.binding_digest(row, code),
        },
        "base_version": base,
        "code_ref": native["code_ref"],
        "native_grant": False,
    }


def loaded_base(http, execution, previous, policy, key):
    """Authenticate the actual native base; a cache file alone cannot initialize."""
    writer = execution["writer"]
    owner = {k: writer[k] for k in ("project_id", "automation_id")}
    metadata = native_state.committed(http, execution["binding"])
    if metadata["state"] == "no_committed_history":
        _, current_code = native_state.owner_checked(http, execution["binding"])
        if UPGRADE in current_code["files"]:
            raise Denied("authority_upgrade_cannot_bootstrap_missing_history")
        if previous is not None or execution["base_version"] is not None:
            raise Denied("authority_native_empty_base_differ")
        return metadata
    if previous is None or metadata["version"] != execution["base_version"]:
        raise Denied("authority_native_loaded_base_is_not_current")
    loaded = state_file.decode(previous, policy, owner, key)
    expected = dict(owner, run_id=metadata["producer_run"], attempt_id=metadata["producer_attempt"])
    if loaded["header"]["context"] != expected:
        raise Denied("authority_loaded_file_producer_differ")
    return {**metadata, "file_sha256": state_file.sha(previous)}


def unchanged(before, after):
    if before != after:
        raise Denied("authority_executor_changed_before_state_write")


def upgrade_base(http, execution, previous, policy, key, plan):
    """One reviewed captured predecessor, not arbitrary historical-code trust."""
    writer, owner = execution["writer"], execution["binding"]
    fields = set(UPGRADE_FIELDS)
    if isinstance(plan, dict) and plan.get("schema_version") == "aggregate-upgrade-capture/v2":
        fields.add("receipt_producers")
    if not isinstance(plan, dict) or set(plan) != fields:
        raise Denied("authority_upgrade_plan_schema_differ")
    prior_binding = bindings.checked(plan["binding"], policy, writer["project_id"])
    if (
        plan.get("schema_version")
        not in ("aggregate-upgrade-capture/v1", "aggregate-upgrade-capture/v2")
        or plan.get("server") != origin.DEV
        or plan.get("policy_digest") != digest(policy)
        or plan.get("native_grant") is not False
        or plan.get("executable_migration") is not False
        or any(prior_binding["authority"][k] != owner[k] for k in ("project_id", "automation_id"))
        or prior_binding["authority"]["approved_digest"] == owner["approved_digest"]
    ):
        raise Denied("authority_upgrade_scope_differ")
    path = "/api/automations/" + writer["automation_id"]
    _, code = native_state.owner_checked(http, owner)
    if json.loads(code["files"].get(UPGRADE, "null")) != plan:
        raise Denied("authority_upgrade_plan_not_in_reviewed_code")
    expected = plan["native"]
    if (
        not isinstance(expected, dict)
        or expected.get("state") != "committed_metadata"
        or expected.get("owner") != prior_binding["authority"]
        or expected.get("native_grant") is not False
        or not isinstance(expected.get("code_ref"), str)
        or not re.fullmatch(r"v[1-9][0-9]*", expected["code_ref"])
        or int(expected["code_ref"][1:]) >= int(execution["code_ref"][1:])
        or type(expected.get("version")) is not int
        or expected["version"] < 1
        or not native_state.identity(expected.get("producer_run"), "run")
        or not native_state.identity(expected.get("producer_attempt"), "att")
        or type(expected.get("committed_at")) is not int
        or expected["committed_at"] <= 0
    ):
        raise Denied("authority_upgrade_predecessor_differ")
    state = native_state.current_version(http, path)
    if state is None or state["version"] < expected["version"]:
        raise Denied("authority_upgrade_base_missing_or_rolled_back")
    if state["version"] > expected["version"]:
        return {**loaded_base(http, execution, previous, policy, key), "upgrade": "current_code"}
    if (
        state["version"] != execution["base_version"]
        or state["written_by_attempt"] != expected["producer_attempt"]
        or state["committed_at"] != expected["committed_at"]
        or previous is None
        or state_file.sha(previous) != plan["archive_sha256"]
    ):
        raise Denied("authority_upgrade_captured_base_differ")
    original, _ = http.request("GET", path + "/runs/" + expected["producer_run"])
    attempts = original.get("attempts") or []
    if (
        original.get("id") != expected["producer_run"]
        or original.get("automation_id") != writer["automation_id"]
        or original.get("code_ref") != expected["code_ref"]
        or original.get("status") != "succeeded"
        or not attempts
        or attempts[-1].get("id") != expected["producer_attempt"]
        or attempts[-1].get("status") != "succeeded"
        or not attempts[-1].get("ended_at")
    ):
        raise Denied("authority_upgrade_original_producer_differ")
    loaded = state_file.decode(
        previous, policy, {k: writer[k] for k in ("project_id", "automation_id")}, key
    )
    producer = dict(
        prior_binding["authority"],
        run_id=expected["producer_run"],
        attempt_id=expected["producer_attempt"],
    )
    del producer["approved_digest"]
    _, parts = state_file._frame(previous)
    if plan["schema_version"] == "aggregate-upgrade-capture/v2":
        from . import native_reply

        producers = native_reply.response_producers(
            http, path, json.loads(parts["responses"]), expected["code_ref"]
        )
        if producers != plan["receipt_producers"]:
            raise Denied("authority_upgrade_response_lineage_differ")
    if (
        loaded["header"]["context"] != producer
        or {k: state_file.sha(raw) for k, raw in parts.items()} != plan["part_sha256"]
        or digest(json.loads(loaded["checkpoint"])["body"]["snapshot"]) != plan["snapshot_digest"]
        or native_state.current_version(http, path) != state
    ):
        raise Denied("authority_upgrade_custody_differ")
    return {**expected, "file_sha256": state_file.sha(previous), "upgrade": "captured_predecessor"}

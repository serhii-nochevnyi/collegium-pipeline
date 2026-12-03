"""Current authority executor and native loaded-base checks; never issues grants.

The runtime supplies the fixed native state folder. The command entry must check
these before/after source authorization and prior to preparing a state mutation.
Consumers separately pin the authority's complete reviewed binding.
"""

import json

from . import custody, native_state, origin, state_file
from .ledger import Denied, encoded

COMMAND = "python3 aggregate/entry.py"
SETTINGS = "aggregate/settings.json"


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

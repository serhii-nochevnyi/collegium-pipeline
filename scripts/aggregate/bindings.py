"""Explicit project-variable trust anchor, pinned before a controller uses it.

The variable is owned/configured outside script code, not supplied by a task.
This breaks embedded source/authority hash cycles without ignoring code files.
No native grant or external action is authorized by reading or pinning it.
"""

import json
import re

from .ledger import Denied, digest, encoded, root_id
from .native_state import identity
from .origin import DEV

VARIABLE = "PIPELINE_AGGREGATE_BINDING"


def checked(binding, policy, authority_project):
    if (
        not identity(authority_project, "prj")
        or not isinstance(binding, dict)
        or set(binding) != {"schema_version", "server", "authority", "epoch", "policy_digest"}
        or binding["schema_version"] != "aggregate-authority-binding/v1"
        or binding["server"] != DEV
        or binding["epoch"] != policy["epoch"]
        or not root_id(binding["epoch"])
        or binding["policy_digest"] != digest(policy)
        or not isinstance(binding["authority"], dict)
        or set(binding["authority"]) != {"project_id", "automation_id", "approved_digest"}
    ):
        raise Denied("aggregate_binding_scope_differ")
    owner = binding["authority"]
    if (
        owner["project_id"] != authority_project
        or not identity(owner["automation_id"], "aut")
        or not isinstance(owner["approved_digest"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", owner["approved_digest"])
    ):
        raise Denied("aggregate_binding_authority_differ")
    return json.loads(encoded(binding))


def from_environment(environ, policy, authority_project):
    value = environ.get(VARIABLE)
    if not isinstance(value, str) or not 0 < len(value.encode()) <= 4096:
        raise Denied("aggregate_binding_missing_or_oversized")
    try:
        binding = json.loads(value)
    except (ValueError, UnicodeError) as error:
        raise Denied("aggregate_binding_invalid_json") from error
    return checked(binding, policy, authority_project)


def pin(journal, root, binding, policy, authority_project, native_identity):
    """One fixed trust anchor per canonical journal; changes need migration."""
    binding = checked(binding, policy, authority_project)
    if (
        not isinstance(native_identity, dict)
        or set(native_identity) != {"automation_id", "run_id", "attempt_id"}
        or any(
            not identity(native_identity[k], prefix)
            for k, prefix in (("automation_id", "aut"), ("run_id", "run"), ("attempt_id", "att"))
        )
        or native_identity["automation_id"] == binding["authority"]["automation_id"]
    ):
        raise Denied("aggregate_binding_native_caller_differ")
    if not callable(journal.before_effect):
        raise Denied("aggregate_binding_requires_write_ahead")
    if not root_id(root) or journal.connection.in_transaction:
        raise Denied("aggregate_binding_pin_requires_idle_canonical_root")
    with journal.transaction():
        purposes = [
            e["data"].get("purpose") for e in journal.events(root) if e["kind"] == "admitted"
        ]
        if len(purposes) != 1 or purposes[0] not in {"delivery", "epic", "investigation"}:
            raise Denied("aggregate_binding_root_not_admitted")
        journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS aggregate_client_binding "
            "(id INTEGER PRIMARY KEY CHECK(id=1),document TEXT NOT NULL)"
        )
        row = journal.connection.execute(
            "SELECT document FROM aggregate_client_binding WHERE id=1"
        ).fetchone()
        duplicate = row is not None
        if duplicate:
            if row[0] != encoded(binding).decode():
                raise Denied("aggregate_binding_change_requires_migration")
        else:
            journal.connection.execute(
                "INSERT INTO aggregate_client_binding VALUES(1,?)", (encoded(binding).decode(),)
            )
            journal._event(root, "aggregate_binding_pinned", {"binding": binding})
    checkpoint = durable_tick(journal, root, native_identity)
    return {
        "binding_digest": digest(binding),
        "duplicate": duplicate,
        "checkpoint": checkpoint,
        "native_grant": False,
    }


def durable_tick(journal, root, native_identity):
    """Use the existing native WriteAhead, never a private SDK persistence loop."""
    if journal.connection.in_transaction:
        raise Denied("aggregate_binding_pin_requires_idle_canonical_root")
    if not callable(journal.before_effect):
        raise Denied("aggregate_binding_requires_write_ahead")
    # Every caller waits for the existing native write-ahead checkpoint before
    # proceeding. This is not a new independent persistence or execution loop.
    operation = {"kind": "tick", "run_id": root}
    journal.durable_checkpoint = None
    journal.checkpoint(operation)
    marker = getattr(journal, "durable_checkpoint", None)
    if (
        not isinstance(marker, dict)
        or marker.get("operation") != operation
        or marker.get("identity") != native_identity
        or not isinstance(marker.get("checkpoint"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", marker["checkpoint"])
    ):
        raise Denied("aggregate_binding_has_no_fresh_durable_checkpoint")
    return marker["checkpoint"]


def preflight(config, environ, http, *, require_write_retirement=False):
    """GET-only registration/capability snapshot, never a native grant."""
    from . import native_execution, native_state, origin
    from .controller import SOURCE_VARIABLE, settings_checked

    settings = settings_checked(config)
    binding = from_environment(environ, settings["policy"], settings["authority_project"])
    raw = environ.get(SOURCE_VARIABLE)
    if not isinstance(raw, str) or not 0 < len(raw.encode()) <= 4096:
        raise Denied("aggregate_native_source_pin_missing")
    pin = json.loads(raw)
    if (
        not isinstance(pin, dict)
        or set(pin)
        != {"schema_version", "project_id", "automation_id", "approved_digest", "policy_digest"}
        or pin["schema_version"] != "aggregate-source-pin/v1"
        or pin["project_id"] != config["project_id"]
        or pin["automation_id"] != config["recovery_store"]["owner"]
        or pin["policy_digest"] != digest(settings["policy"])
    ):
        raise Denied("aggregate_native_source_pin_differ")
    source_owner = {k: pin[k] for k in ("project_id", "automation_id", "approved_digest")}
    _, source_code = native_state.owner_checked(http, source_owner)
    path, authority_code = native_state.owner_checked(http, binding["authority"])
    authority_row, _ = http.request("GET", path)
    target = authority_row.get("target") or {}
    if (
        origin.binding_digest(authority_row, {"current": authority_code})
        != binding["authority"]["approved_digest"]
        or target.get("command") != native_execution.COMMAND
        or target.get("secrets") != ["project/PIPELINE_CONTROL_KEY"]
        or any(target.get(k) for k in ("repositories", "mcp_servers", "variables"))
    ):
        raise Denied("aggregate_authority_executor_scope_differ")
    authority = json.loads(authority_code["files"].get(native_execution.SETTINGS, "null"))
    if (
        not isinstance(authority, dict)
        or set(authority) != {"project_id", "policy", "sources"}
        or authority["project_id"] != binding["authority"]["project_id"]
        or digest(authority["policy"]) != digest(settings["policy"])
    ):
        raise Denied("aggregate_authority_settings_differ")
    source = origin.registered(authority["sources"], source_owner)
    if source["approved_digest"] != pin["approved_digest"]:
        raise Denied("aggregate_registered_source_pin_differ")
    if (
        source["recovery_store"] != config["recovery_store"]
        or type(source["repositories"].get(config["repository"])) is not int
        or source["repositories"][config["repository"]] != config["repository_id"]
    ):
        raise Denied("aggregate_registered_source_profile_differ")
    integration = (config.get("epic_delivery") or {}).get("child_merges") == "signed_integration"
    retirement = integration or require_write_retirement
    if retirement and source.get("write_abandonment_guard") is None:
        raise Denied("aggregate_write_retirement_guard_missing")
    return {
        "ready": True,
        "scope": "aggregate_source_registration",
        "key_visibility_verified": False,
        "native_grant": False,
        "agent_started": False,
        "source": source_owner,
        "source_code_version": source_code["version"],
        "authority": binding["authority"],
        "authority_code_version": authority_code["version"],
        "policy_digest": binding["policy_digest"],
        "repository": config["repository"],
        "write_retirement_required": retirement,
        "write_retirement_registered": source.get("write_abandonment_guard") is not None,
        "job_retirement_registered": source.get("job_abandonment_guard") is not None,
        "cost_mode": settings["policy"]["unknown_cost"],
        "usd_limit_enforced": False,
    }

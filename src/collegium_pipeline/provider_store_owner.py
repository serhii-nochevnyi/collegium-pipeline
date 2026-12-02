"""Actual DEV native identity checks for the dedicated provider-store helper."""

import json
import re

from .domain import PolicyError
from .provider_events import owner_target
from .provider_ingress import authenticate


def identity_checked(identity):
    if (
        not isinstance(identity, dict)
        or set(identity) != {"automation_id", "run_id", "attempt_id"}
        or any(
            not isinstance(identity[k], str)
            or not re.fullmatch(prefix + r"_[0-9a-f]{32}", identity[k])
            for k, prefix in [("automation_id", "aut"), ("run_id", "run"), ("attempt_id", "att")]
        )
    ):
        raise PolicyError("Provider store needs an exact native identity")


def current(policy, identity, http, prefix):
    identity_checked(identity)
    if getattr(http, "origin", None) != policy["server"]:
        raise PolicyError("Provider store native origin differs from DEV")
    path = "/api/automations/" + identity["automation_id"]
    row, _ = http.request("GET", path)
    code, _ = http.request("GET", path + "/code")
    run, _ = http.request("GET", path + "/runs/" + identity["run_id"])
    attempts, item = run.get("attempts") or [], run.get("item") or {}
    target = row.get("target") or {}
    if prefix == "provider-events":
        owner_target(policy, row)
    revision = code.get("current") or {}
    if (
        row.get("id") != identity["automation_id"]
        or row.get("project_id") != policy["project_id"]
        or row.get("status") not in {"paused", "active"}
        or row.get("running_run_id") != identity["run_id"]
        or target.get("kind") != "script"
        or target.get("command") != "python3 " + prefix + "/entry.py"
        or target.get("secrets") != ["project/PIPELINE_CONTROL_KEY"]
        or run.get("id") != identity["run_id"]
        or run.get("automation_id") != identity["automation_id"]
        or run.get("status") != "running"
        or type(revision.get("version")) is not int
        or run.get("code_ref") != "v" + str(revision["version"])
        or not attempts
        or len(attempts) > 2
        or attempts[-1].get("id") != identity["attempt_id"]
        or attempts[-1].get("status") != "running"
        or len(attempts) == 2
        and (attempts[0].get("status") != "failed" or attempts[0].get("reason") != "executor_lost")
        or json.loads((revision.get("files") or {}).get(prefix + "/policy.json", "null")) != policy
    ):
        raise PolicyError("Provider store native executor differs from its fixed scope")
    return row, item


def owner_checked(policy, identity, http, key):
    if identity.get("automation_id") != policy["owner"]:
        raise PolicyError("Provider checkpoint cannot change another owner ledger")
    row, item = current(policy, identity, http, "provider-events")
    repositories = row["target"].get("repositories") or []
    if not any(
        r.get("type") == "github_repository"
        and r.get("connection") == policy["connection_id"]
        and r.get("url") == "https://github.com/" + policy["repository"]
        for r in repositories
    ):
        raise PolicyError("Provider checkpoint owner lost its admitted repository")
    event = item.get("event") or {}
    data = event.get("data") or {}
    if item.get("source") == "github":
        authenticate(policy, identity, data, http, key)
        return
    if data.get("schema_version") == "provider-event-service/v1":
        authenticate(policy, identity, data, http, key, service=True)
        return
    # Processing already persisted hints is an explicit manual operation. It
    # never authenticates new native GitHub ingress or adds task authority.
    path = "/api/automations/" + identity["automation_id"] + "/runs/" + identity["run_id"]
    run, _ = http.request("GET", path)
    actor = run.get("started_by") or {}
    if (
        item.get("source") != "manual"
        or event.get("type") != "lap.automation.manual"
        or actor.get("kind") != "person"
        or not isinstance(actor.get("id"), str)
        or not re.fullmatch(r"usr_[0-9a-f]{32}", actor["id"])
        or data != {"action": "provider-events", "operation": "process"}
    ):
        raise PolicyError("Stored provider hints need their explicit current manual processor")


def helper_checked(policy, identity, proof, http):
    row, item = current(policy, identity, http, "provider-store")
    if (
        row["status"] != "paused"
        or any(row["target"].get(k) for k in ("repositories", "mcp_servers", "variables"))
        or item.get("source") != "manual"
        or item.get("event", {}).get("type") != "lap.automation.manual"
        or item.get("event", {}).get("data") != proof
    ):
        raise PolicyError("Provider store request belongs to another executing helper")


def control_checked(policy, identity, data, http):
    """Only a real person-started processor/status command may use stored hints."""
    if identity.get("automation_id") != policy["owner"]:
        raise PolicyError("Provider control belongs to another native owner")
    _, item = current(policy, identity, http, "provider-events")
    run, _ = http.request(
        "GET", "/api/automations/" + identity["automation_id"] + "/runs/" + identity["run_id"]
    )
    actor, event = run.get("started_by") or {}, item.get("event") or {}
    if (
        item.get("source") != "manual"
        or event.get("type") != "lap.automation.manual"
        or event.get("data") != data
        or actor.get("kind") != "person"
        or not isinstance(actor.get("id"), str)
        or not re.fullmatch(r"usr_[0-9a-f]{32}", actor["id"])
        or data
        not in (
            {"action": "provider-events", "operation": "process"},
            {"action": "provider-events", "operation": "status"},
        )
    ):
        raise PolicyError("Provider control requires its actual explicit manual operation")

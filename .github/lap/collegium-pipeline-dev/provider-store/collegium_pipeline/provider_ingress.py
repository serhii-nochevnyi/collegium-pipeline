"""Authenticate stored native origin before signing read-only provider hints.

No trigger is installed or enabled here. Native GitHub ingress and explicitly
selected person-started service input have separate receipt provenance.
"""

import re

from . import epic_integration_contract as contract
from .domain import PolicyError, digest
from .provider_events import checked, policy_checked


def authenticate(policy, identity, supplied_data, http, key, *, service=False):
    policy_checked(policy)
    if (
        getattr(http, "origin", None) != policy["server"]
        or not isinstance(identity, dict)
        or set(identity) != {"automation_id", "run_id", "attempt_id"}
        or identity.get("automation_id") != policy["owner"]
        or any(
            not isinstance(identity[k], str)
            or not re.fullmatch(prefix + r"_[0-9a-f]{32}", identity[k])
            for k, prefix in [("automation_id", "aut"), ("run_id", "run"), ("attempt_id", "att")]
        )
        or not isinstance(supplied_data, dict)
        or len(contract.encoded(supplied_data)) > 256 * 1024
    ):
        raise PolicyError("Provider ingress requires its bounded current native identity")
    path = "/api/automations/" + policy["owner"]
    owner, _ = http.request("GET", path)
    from .provider_events import owner_target

    owner_target(policy, owner)
    run, _ = http.request("GET", path + "/runs/" + identity["run_id"])
    item = run.get("item") or {}
    event = item.get("event") or {}
    attempts = run.get("attempts") or []
    repositories = (owner.get("target") or {}).get("repositories") or []
    if (
        owner.get("id") != policy["owner"]
        or owner.get("project_id") != policy["project_id"]
        or owner.get("running_run_id") != identity["run_id"]
        or run.get("id") != identity["run_id"]
        or run.get("automation_id") != policy["owner"]
        or run.get("status") != "running"
        or not attempts
        or attempts[-1].get("id") != identity["attempt_id"]
        or attempts[-1].get("status") != "running"
        or not isinstance(item.get("id"), str)
        or not 1 <= len(item["id"]) <= 200
        or event.get("specversion") != "1.0"
        or event.get("source") != path
        or event.get("datacontenttype") != "application/json"
        or item.get("automation_id") != policy["owner"]
        or item.get("event_id") != event.get("id")
        or event.get("data") != supplied_data
        or not any(
            r.get("type") == "github_repository"
            and r.get("connection") == policy["connection_id"]
            and r.get("url") == "https://github.com/" + policy["repository"]
            for r in repositories
        )
    ):
        raise PolicyError("Provider ingress differs from its stored executing run or repository")
    if service:
        actor = run.get("started_by") or {}
        if (
            owner.get("status") != "paused"
            or item.get("source") != "manual"
            or event.get("type") != "lap.automation.manual"
            or actor.get("kind") != "person"
            or not isinstance(actor.get("id"), str)
            or not re.fullmatch(r"usr_[0-9a-f]{32}", actor["id"])
            or set(supplied_data) != {"schema_version", "delivery_id", "data"}
            or supplied_data["schema_version"] != "provider-event-service/v1"
        ):
            raise PolicyError("Service hints require an explicit paused person-started operation")
        data = supplied_data["data"]
        delivery_id = supplied_data["delivery_id"]
        provenance = "manual-service"
    else:
        if item.get("source") != "github" or event.get("type") != "lap.automation.github":
            raise PolicyError("Only a stored GitHub source item authenticates native ingress")
        data, delivery_id, provenance = supplied_data, event.get("id"), "native-github"
        trigger_id = data.get("trigger_id")
        if (
            not isinstance(trigger_id, str)
            or item.get("trigger_id") != trigger_id
            or not any(
                t.get("id") == trigger_id and t.get("kind") == "github"
                for t in owner.get("triggers", [])
            )
        ):
            raise PolicyError("Native GitHub hint does not name its actual owner trigger")
    if not isinstance(data, dict) or data.get("repository") != {
        "id": policy["repository_id"],
        "full_name": policy["repository"],
    }:
        raise PolicyError("Provider hint belongs to another admitted repository")
    references = normalize(data)
    proof = contract.signed(
        {
            "schema_version": "provider-hint/v1",
            "policy_digest": digest(policy),
            "provider": "github",
            "provenance": provenance,
            "delivery_id": delivery_id,
            "event": data.get("event"),
            "action": data.get("action"),
            "references": references,
            # One provider delivery can match several native triggers. Routing
            # metadata must not turn its identical content into a conflict; the
            # full event remains authenticated in native_origin.event_digest.
            "payload_digest": digest({k: v for k, v in data.items() if k != "trigger_id"}),
            "native_origin": {**identity, "item_id": item["id"], "event_digest": digest(event)},
        },
        key,
    )
    checked(proof, policy, key)
    return proof


def normalize(data):
    """Keep only exact refetch references, never webhook conclusions or task text."""
    if data.get("payload_omitted") is True:
        if "payload" in data or not isinstance(data.get("references"), dict):
            raise PolicyError("Omitted provider payload requires native references")
        return {
            k: v
            for k, v in data["references"].items()
            if k in {"pull_request", "head_sha"} and v is not None
        }
    payload = data.get("payload")
    if not isinstance(payload, dict) or "references" in data:
        raise PolicyError("Provider hint requires an unambiguous stored payload")
    references = {}
    for name in ("pull_request", "workflow_run", "check_suite"):
        value = payload.get(name)
        if not isinstance(value, dict):
            continue
        number = value.get("number" if name == "pull_request" else "id")
        if number is not None:
            references[name] = number
        sha = (
            (value.get("head") or {}).get("sha")
            if name == "pull_request"
            else value.get("head_sha")
        )
        if sha is not None:
            references["head_sha"] = sha
    return references

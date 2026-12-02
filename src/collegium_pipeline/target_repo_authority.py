"""Actual ordinary native owner for a repository target capability.

Owner verification alone grants no Git operation. The effect adapter must use
authorize() and recheck it at the final effect boundary, in addition to the
existing target Git/probe content, ref, expiry and receipt checks.
"""

import copy
import hmac
import re

from . import epic_integration_contract as contract
from . import target_authority, target_probe, target_repo, target_revision


def event_checked(event, context, namespace_policy):
    common = {"action": "epic", "profile": "epic-template"}
    if not isinstance(event, dict) or any(event.get(k) != v for k, v in common.items()):
        raise ValueError("Target owner requires its actual template delivery event")
    operation = event.get("operation")
    if operation == "resume":
        if event != {**common, "operation": "resume", "run_id": context["origin"]["root_id"]}:
            raise ValueError("Target resume belongs to another original root")
    elif operation == "start":
        if (
            set(event) != {*common, "operation", "graph"}
            or context["intake"] != {"source": "snapshot"}
            or not isinstance(event["graph"], dict)
            or len(contract.encoded(event["graph"])) > 1_000_000
        ):
            raise ValueError("Target start differs from its original snapshot admission")
        graph = contract.normalized_graph(event["graph"], namespace_policy["allowed_paths"])
        if (
            contract.identity(graph) != context["graph_digest"]
            or {node["key"] for node in graph["tickets"]} != set(context["children"])
            or sorted({p for node in graph["tickets"] for p in node["paths"]})
            != context["allowed_paths"]
        ):
            raise ValueError("Target start differs from its original graph or path projection")
    elif operation == "start-jira":
        intake = context["intake"]
        if (
            set(event) != {*common, "operation", "key"}
            or intake["source"] != "jira"
            or event["key"] not in {intake["key"], intake["issue_id"]}
        ):
            raise ValueError("Target Jira start differs from its canonical original intake")
    else:
        raise ValueError("This native operation cannot acquire target-write authority")
    return event


def inner_checked(request, operation, target_policy, probe_policy, key):
    if operation == "target":
        if not isinstance(request, dict) or set(request) != {"proof", "children", "settlement"}:
            raise ValueError("Repository target RPC has unexpected fields")
        return target_revision.verified(request["proof"], target_policy, key)["body"]
    if operation == "probe-close":
        if not isinstance(request, dict) or set(request) != {"proof"}:
            raise ValueError("Repository probe-close RPC has unexpected fields")
        return target_probe.verified(request["proof"], probe_policy, target_policy, key)
    raise ValueError("Repository capability grants only typed target and original-probe operations")


def request(capability, inner, operation, event, policy, key):
    cap = target_repo.checked(capability, policy, key)
    literal, probe = target_repo.literal_policies(capability, policy, key)
    frame = inner_checked(inner, operation, literal, probe, key)
    event_checked(event, cap["context"], policy["namespace"])
    body = {
        "schema_version": "epic-target-repo-owner/v1",
        "capability_digest": contract.identity(capability),
        "request_digest": contract.identity(inner),
        "operation": operation,
        "event_digest": contract.identity(event),
        **{k: frame[k] for k in ("purpose", "native_identity", "issued_at", "expires_at")},
    }
    return {
        "capability": copy.deepcopy(capability),
        "request": copy.deepcopy(inner),
        "authorization": contract.signed(body, key),
    }


def checked(wire, policy, key):
    if not isinstance(wire, dict) or set(wire) != {"capability", "request", "authorization"}:
        raise ValueError("Repository target requires its exact signed outer owner")
    target_repo.checked(wire["capability"], policy, key)
    auth = wire["authorization"]
    if (
        not isinstance(auth, dict)
        or set(auth) != {"body", "mac"}
        or not isinstance(auth["body"], dict)
        or not isinstance(auth["mac"], str)
        or not hmac.compare_digest(auth["mac"], contract.signed(auth["body"], key)["mac"])
    ):
        raise ValueError("Repository target owner signature differs")
    body = auth["body"]
    if (
        set(body)
        != {
            "schema_version",
            "capability_digest",
            "request_digest",
            "operation",
            "event_digest",
            "purpose",
            "native_identity",
            "issued_at",
            "expires_at",
        }
        or body["schema_version"] != "epic-target-repo-owner/v1"
        or body["capability_digest"] != contract.identity(wire["capability"])
        or body["request_digest"] != contract.identity(wire["request"])
    ):
        raise ValueError("Repository target owner changed its exact request or admission")
    contract.sha(body["event_digest"], 64)
    literal, probe = target_repo.literal_policies(wire["capability"], policy, key)
    frame = inner_checked(wire["request"], body["operation"], literal, probe, key)
    if any(body[k] != frame[k] for k in ("purpose", "native_identity", "issued_at", "expires_at")):
        raise ValueError("Repository owner cannot renew or replace its inner target authority")
    return body, literal, probe


def owner_checked(wire, policy, key, http):
    body, literal, _ = checked(wire, policy, key)
    identity = body["native_identity"]
    path = "/api/automations/" + literal["owner"]
    owner, _ = http.request("GET", path)
    run, _ = http.request("GET", path + "/runs/" + identity["run_id"])
    attempts, item = run.get("attempts") or [], run.get("item") or {}
    actor = run.get("started_by") or {}
    if (
        owner.get("id") != literal["owner"]
        or owner.get("project_id") != literal["project_id"]
        or owner.get("status") != "paused"
        or run.get("id") != identity["run_id"]
        or run.get("automation_id") != literal["owner"]
        or actor.get("kind") != "person"
        or not isinstance(actor.get("id"), str)
        or not re.fullmatch(r"usr_[a-f0-9]{32}", actor["id"])
        or item.get("source") != "manual"
        or item.get("event", {}).get("type") != "lap.automation.manual"
        or contract.identity(item["event"].get("data")) != body["event_digest"]
        or not 1 <= len(attempts) <= 2
        or any(a.get("n") != n for n, a in enumerate(attempts, 1))
        or len(attempts) == 2
        and (attempts[0].get("status") != "failed" or attempts[0].get("reason") != "executor_lost")
    ):
        raise ValueError("Repository target lacks its original actual person-started operation")
    cap = wire["capability"]["body"]
    event_checked(item["event"]["data"], cap["context"], policy["namespace"])
    matching = [a for a in attempts if a.get("id") == identity["attempt_id"]]
    if len(matching) != 1:
        raise ValueError("Repository target belongs to another native attempt")
    if body["purpose"] == "write" and (
        owner.get("running_run_id") != identity["run_id"]
        or run.get("status") != "running"
        or attempts[-1] != matching[0]
        or matching[0].get("status") != "running"
    ):
        raise ValueError("Repository target write requires its current exclusive owner")
    if body["purpose"] == "observe" and matching[0].get("status") not in {
        "running",
        "succeeded",
        "failed",
        "cancelled",
    }:
        raise ValueError("Repository target observation requires its original known attempt")
    return literal


def authorize(wire, policy, key, http):
    """Owner plus settled-writer barrier; backend still owns exact CAS/PATCH fencing."""
    literal = owner_checked(wire, policy, key, http)
    body, _, _ = checked(wire, policy, key)
    if body["operation"] == "target":
        inner = wire["request"]
        core = inner["proof"]["body"]["core"]
        target_authority.settlement_checked(inner["settlement"], core, literal)
        if body["purpose"] == "write":
            target_authority.helpers_idle(literal, http)
            target_authority.workers_checked(inner["settlement"], literal, http)
            owner_checked(wire, policy, key, http)
    return literal


def helper_checked(wire, policy, key, http, identity, raw_request, decode):
    """The signed grant names this actual executing immutable helper, not a peer."""
    cap = target_repo.checked(wire["capability"], policy, key)
    binding = cap["grant"]["helper_binding"]
    if not isinstance(identity, dict) or set(identity) != {"automation_id", "run_id", "attempt_id"}:
        raise ValueError("Repository target helper requires its trusted native identity")
    for field, prefix in (("automation_id", "aut"), ("run_id", "run"), ("attempt_id", "att")):
        if not isinstance(identity[field], str) or not re.fullmatch(
            prefix + r"_[a-f0-9]{32}", identity[field]
        ):
            raise ValueError("Repository target helper identity is not canonical")
    if identity["automation_id"] != binding["automation_id"]:
        raise ValueError("Target grant belongs to another executing helper")
    path = "/api/automations/" + identity["automation_id"]
    row, _ = http.request("GET", path)
    code, _ = http.request("GET", path + "/code")
    run, _ = http.request("GET", path + "/runs/" + identity["run_id"])
    if (
        row.get("id") != identity["automation_id"]
        or row.get("project_id") != policy["namespace"]["project_id"]
        or row.get("status") != "paused"
        or row.get("running_run_id") != identity["run_id"]
        or contract.identity(
            {
                "project_id": row.get("project_id"),
                "target": row.get("target"),
                "status": row.get("status"),
                "triggers": row.get("triggers"),
                "files": code.get("current", {}).get("files"),
            }
        )
        != binding["approved_digest"]
        or run.get("id") != identity["run_id"]
        or run.get("automation_id") != identity["automation_id"]
        or run.get("status") != "running"
        or type(code.get("current", {}).get("version")) is not int
        or run.get("code_ref") != "v" + str(code["current"]["version"])
    ):
        raise ValueError("Executing target helper differs from the original frozen grant")
    attempts, item = run.get("attempts") or [], run.get("item") or {}
    if (
        not attempts
        or attempts[-1].get("id") != identity["attempt_id"]
        or attempts[-1].get("status") != "running"
        or item.get("source") != "manual"
        or item.get("event", {}).get("type") != "lap.automation.manual"
        or decode(item["event"].get("data")) != raw_request
    ):
        raise ValueError("Target RPC does not belong to this current helper attempt")

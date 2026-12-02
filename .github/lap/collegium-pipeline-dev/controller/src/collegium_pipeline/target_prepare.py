"""Read the canonical settled journal into one explicit target revision witness."""

import json

from . import epic_integration_contract as contract
from . import target_authority as authority
from . import target_revision as target
from .broker import broker_unstarted
from .config import config_digest
from .domain import PolicyError
from .epic_templates import config_origin_checked, validate_membership
from .shutdown import requested
from .transport import RemoteError


def prepare(engine, root, policy, *, intent_timestamp):
    target.policy_checked(policy)
    config, journal = engine.config, engine.journal
    origin = config_origin_checked(config)
    members = validate_membership(journal, config)
    doc = engine.load(root)
    binding = doc["epic_publication"]
    if (
        root != policy["root_id"]
        or origin["root_id"] != root
        or origin["template_digest"] != policy["origin_digest"]
        or config_digest(config) != policy["config_digest"]
        or any(
            config[k] != policy[k] for k in ("server", "project_id", "repository", "repository_id")
        )
        or config["recovery_store"]["owner"] != policy["owner"]
        or doc["graph_digest"] != policy["graph_digest"]
        or {k: n["run_id"] for k, n in doc["nodes"].items()} != policy["children"]
        or binding["target_head"] != policy["admission_target"]
        or binding["integration_branch"] != policy["integration_branch"]
        or binding["target_branch"] != policy["final_branch"]
        or contract.identity(binding["bootstrap"]["action"]) != policy["bootstrap_digest"]
        or any(requested(journal, m) for m in members)
        or doc.get("target_revision")
        or doc.get("final_pr")
        or doc.get("native_head") != doc.get("integration_head")
        or policy["original_helpers"]
        != sorted(
            {
                config["epic_delivery"][k]["automation_id"]
                for k in ("native_broker", "integration_broker", "final_broker")
            }
        )
        or policy["allowed_paths"]
        != sorted({p for n in doc["graph"]["tickets"] for p in n["paths"]})
    ):
        raise PolicyError("Target revision does not match the settled canonical admission")
    if policy["original_helper_pins"] != {
        config["epic_delivery"][k]["automation_id"]: config["epic_delivery"][k]["approved_digest"]
        for k in ("native_broker", "integration_broker", "final_broker")
    }:
        raise PolicyError("Target revision cannot replace its original helper authority pins")
    try:
        authority.helpers_idle(policy, engine.http)
    except ValueError as exc:
        raise PolicyError(str(exc)) from exc
    children = []
    for key, node in sorted(doc["nodes"].items()):
        merge = node.get("native_merge") or {}
        accepted = node.get("merged") or {}
        if (
            node["state"] != "merged"
            or not accepted
            or merge.get("ref") != policy["integration_branch"]
        ):
            raise PolicyError("Target revision requires every accepted original child merge")
        children.append(
            {
                "key": key,
                "commit": contract.sha(merge["sha"]),
                "head": contract.sha(accepted["head"]),
            }
        )
    if doc["integration_head"] not in {child["commit"] for child in children}:
        raise PolicyError("Target revision source is not an accepted original child merge")
    sessions = []
    remote_helpers = set()
    for member in sorted(members):
        row, events = journal.get(member), journal.events(member)
        if row["pending_intent"]:
            raise PolicyError("Target revision has unresolved original worker dispatch")
        done = {e["data"]["key"] for e in events if e["kind"] == "broker_done"}
        rpc_intents = {e["data"]["key"] for e in events if e["kind"] == "broker_rpc_intent"}
        rpc_started = {e["data"]["key"] for e in events if e["kind"] == "broker_rpc_started"}
        rpc_refused = {
            e["data"]["key"]
            for e in events
            if e["kind"] == "broker_rpc_refused" and e["data"].get("remote_run_created") is False
        }
        if rpc_intents - rpc_started - rpc_refused:
            raise PolicyError("Target revision has an uncertain original helper submission")
        remote_helpers.update(
            e["data"]["remote_run"]
            for e in events
            if e["kind"] == "broker_rpc_started" and e["data"].get("mutation") is True
        )
        for event in events:
            if event["kind"] != "broker_intent":
                continue
            data = event["data"]
            if member == root and data["operation"] in {"branch", "pr"}:
                raise PolicyError("Target revision cannot replace final publication intent")
            if data["key"] not in done and not broker_unstarted(
                journal, member, data["key"], data["identity"]
            ):
                raise PolicyError("Target revision has unresolved original repository effects")
        requests = [e["data"]["request"] for e in events if e["kind"] == "dispatch_request"]
        launches = [e["data"] for e in events if e["kind"] == "launched"]
        if events[0]["data"].get("purpose") == "delivery_worker":
            if (
                row["state"] not in {"worker_completed", "failed"}
                or len(requests) != 1
                or len(launches) != 1
            ):
                raise PolicyError("Target revision needs the complete settled worker history")
            launch, worker = launches[0], requests[0]["binding"]
            if worker["project_id"] != policy["project_id"]:
                raise PolicyError("Target revision worker belongs to another project")
            sessions.append(
                {
                    "session_id": launch["session_id"],
                    "turn_id": launch["turn_id"],
                    "agent_id": worker["agent_id"],
                }
            )
    helper_runs = []
    if len(remote_helpers) > 4000:
        raise PolicyError("Target revision original helper evidence exceeds its bound")
    for run_id in sorted(remote_helpers):
        found = None
        for helper in policy["original_helpers"]:
            try:
                run, _ = engine.http.request(
                    "GET", "/api/automations/" + helper + "/runs/" + run_id
                )
            except RemoteError as exc:
                if exc.status == 404:
                    continue
                raise
            if (
                run.get("id") != run_id
                or run.get("automation_id") != helper
                or run.get("status") not in {"succeeded", "failed", "cancelled"}
                or run.get("ended_at") is None
            ):
                raise PolicyError("Target revision has an active or unverified original helper")
            found = {"run_id": run_id, "automation_id": helper}
            break
        if found is None:
            raise PolicyError("Target revision cannot locate an original scoped helper run")
        helper_runs.append(found)
    settlement = {
        "schema_version": "epic-target-settlement/v1",
        **{
            k: policy[k]
            for k in (
                "root_id",
                "graph_digest",
                "config_digest",
                "origin_digest",
                "bootstrap_digest",
            )
        },
        "source_head": doc["integration_head"],
        "target_head": binding["target_head"],
        "state": doc["state"],
        "paused": doc["paused"],
        "hold": doc["finalization_hold"],
        "children": policy["children"],
        "sessions": sorted(sessions, key=lambda s: (s["session_id"], s["turn_id"])),
        "active_jobs": [],
        "pending_effects": [],
        "final_pr": None,
        "helper_runs": helper_runs,
        "helpers_idle": policy["original_helpers"],
    }
    core = {
        "schema_version": target.DOMAIN,
        "policy_digest": contract.identity(policy),
        "expected_head": contract.sha(doc["integration_head"]),
        "target_head": contract.sha(doc["finalization_hold"]["observed_target"]),
        "hold_digest": contract.identity(doc["finalization_hold"]),
        "child_receipts_digest": contract.identity(children),
        "settlement_digest": contract.identity(settlement),
        "sequence": 1,
        "previous": None,
        "intent_timestamp": intent_timestamp,
    }
    target.core_checked(core, policy)
    authority.settlement_checked(settlement, core, policy)
    # Snapshot equality is explicit; this function never mutates admission,
    # current quality, counters, capacity, refs or the original target binding.
    return json.loads(json.dumps({"core": core, "children": children, "settlement": settlement}))

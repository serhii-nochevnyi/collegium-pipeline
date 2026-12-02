"""Server-verified owner and settled-worker boundary for one target revision."""

import re

from . import epic_integration_contract as contract


def event(core, policy):
    return {
        "action": "epic",
        "operation": "refresh-final-target",
        "profile": "epic-template",
        "run_id": policy["root_id"],
        "hold_digest": core["hold_digest"],
        "source_head": core["expected_head"],
        "target_head": core["target_head"],
    }


def settlement_checked(value, core, policy):
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "schema_version",
            "root_id",
            "graph_digest",
            "config_digest",
            "origin_digest",
            "bootstrap_digest",
            "source_head",
            "target_head",
            "state",
            "paused",
            "hold",
            "children",
            "sessions",
            "active_jobs",
            "pending_effects",
            "final_pr",
            "helper_runs",
            "helpers_idle",
        }
        or value["schema_version"] != "epic-target-settlement/v1"
        or contract.identity(value) != core["settlement_digest"]
        or any(
            value[k] != policy[k]
            for k in (
                "root_id",
                "graph_digest",
                "config_digest",
                "origin_digest",
                "bootstrap_digest",
            )
        )
        or value["source_head"] != core["expected_head"]
        or value["target_head"] != policy["admission_target"]
        or value["state"] != "waiting_final_target_refresh"
        or value["paused"] is not True
        or value["active_jobs"] != []
        or value["pending_effects"] != []
        or value["final_pr"] is not None
        or value["children"] != policy["children"]
        or value["helpers_idle"] != policy["original_helpers"]
    ):
        raise ValueError("Target revision requires its exact settled original graph")
    if (
        value["hold"]
        != {
            "schema_version": "epic-finalization-hold/v1",
            "code": "final_target_changed",
            "expected_target": policy["admission_target"],
            "observed_target": core["target_head"],
            "source_head": core["expected_head"],
            "required_action": "review_target_revision",
        }
        or contract.identity(value["hold"]) != core["hold_digest"]
    ):
        raise ValueError("Target revision differs from the exact approved hold")
    sessions = value["sessions"]
    if not isinstance(sessions, list) or not 1 <= len(sessions) <= 2000:
        raise ValueError("Target revision requires the complete bounded worker sessions")
    seen = set()
    for row in sessions:
        if not isinstance(row, dict) or set(row) != {"session_id", "turn_id", "agent_id"}:
            raise ValueError("Settled worker session evidence changed")
        for field, prefix in (("session_id", "ses"), ("turn_id", "run"), ("agent_id", "agent")):
            if not isinstance(row[field], str) or not re.fullmatch(
                prefix + r"_[a-f0-9]{32}", row[field]
            ):
                raise ValueError("Settled worker evidence needs canonical provider identities")
        identity = (row["session_id"], row["turn_id"])
        if identity in seen:
            raise ValueError("Settled worker evidence repeats a session/turn")
        seen.add(identity)
    if sessions != sorted(sessions, key=lambda s: (s["session_id"], s["turn_id"])):
        raise ValueError("Settled worker evidence must have canonical ordering")
    helpers = value["helper_runs"]
    if not isinstance(helpers, list) or len(helpers) > 4000:
        raise ValueError("Target revision requires bounded original helper runs")
    for row in helpers:
        if (
            not isinstance(row, dict)
            or set(row) != {"automation_id", "run_id"}
            or row["automation_id"] not in policy["original_helpers"]
            or not isinstance(row["run_id"], str)
            or not re.fullmatch(r"run_[a-f0-9]{32}", row["run_id"])
        ):
            raise ValueError("Target revision helper evidence leaves its original scope")
    if helpers != sorted(helpers, key=lambda h: h["run_id"]) or len(
        {h["run_id"] for h in helpers}
    ) != len(helpers):
        raise ValueError("Target revision requires unique canonical helper evidence")
    return value


def owner_checked(body, policy, http, *, allow_resume=False):
    """Writes require the current owner; readback may use the original ended owner."""
    identity, core = body["native_identity"], body["core"]
    prefix = "/api/automations/" + policy["owner"]
    owner, _ = http.request("GET", prefix)
    run, _ = http.request("GET", prefix + "/runs/" + identity["run_id"])
    attempts = run.get("attempts") or []
    item = run.get("item") or {}
    actor = run.get("started_by") or {}
    if (
        owner.get("project_id") != policy["project_id"]
        or owner.get("status") != "paused"
        or owner.get("id") != policy["owner"]
        or run.get("id") != identity["run_id"]
        or run.get("automation_id") != policy["owner"]
        or actor.get("kind") != "person"
        or not isinstance(actor.get("id"), str)
        or not re.fullmatch(r"usr_[a-f0-9]{32}", actor["id"])
        or item.get("source") != "manual"
        or item.get("event", {}).get("type") != "lap.automation.manual"
        or item["event"].get("data")
        not in (
            [
                event(core, policy),
                {
                    "action": "epic",
                    "operation": "resume",
                    "profile": "epic-template",
                    "run_id": policy["root_id"],
                },
            ]
            if allow_resume
            else [event(core, policy)]
        )
        or not 1 <= len(attempts) <= 2
        or attempts[0].get("n") != 1
        or len(attempts) == 2
        and (attempts[0].get("status") != "failed" or attempts[0].get("reason") != "executor_lost")
        or any(a.get("n") != n for n, a in enumerate(attempts, 1))
    ):
        raise ValueError("Target revision lacks its original person-started native operation")
    matching = [a for a in attempts if a.get("id") == identity["attempt_id"]]
    if len(matching) != 1:
        raise ValueError("Target revision belongs to another native attempt")
    if body["purpose"] == "write" and (
        owner.get("running_run_id") != identity["run_id"]
        or run.get("status") != "running"
        or attempts[-1] != matching[0]
        or matching[0].get("status") != "running"
    ):
        raise ValueError("Target write requires its current exclusive native owner")
    if body["purpose"] == "observe" and matching[0].get("status") not in {
        "running",
        "succeeded",
        "failed",
        "cancelled",
    }:
        raise ValueError("Target observation lacks its original authenticated attempt")


def workers_checked(value, policy, http):
    for helper in value["helper_runs"]:
        prefix = "/api/automations/" + helper["automation_id"] + "/runs/" + helper["run_id"]
        run, _ = http.request("GET", prefix)
        if (
            run.get("id") != helper["run_id"]
            or run.get("automation_id") != helper["automation_id"]
            or run.get("status") not in {"succeeded", "failed", "cancelled"}
            or run.get("ended_at") is None
        ):
            raise ValueError("Target revision has an active or unverified original helper run")
    for row in value["sessions"]:
        sid, tid = row["session_id"], row["turn_id"]
        session, _ = http.request("GET", "/session/" + sid)
        turn, _ = http.request("GET", "/session/" + sid + "/turns/" + tid)
        current, _ = http.request("GET", "/v1/sessions/" + sid)
        if (
            session.get("id") != sid
            or session.get("project_id") != policy["project_id"]
            or session.get("agent_id") != row["agent_id"]
            or turn.get("id") != tid
            or turn.get("session_id") != sid
            or turn.get("status") not in {"completed", "failed", "cancelled"}
            or not turn.get("finished_at")
            or current.get("status") not in {"idle", "error", "terminated"}
        ):
            raise ValueError("Target revision has active or unverified original worker sessions")


def helpers_idle(policy, http):
    """Settle pre-RPC checkpoints without mistaking missing handles for no effect.

    All original effects must already be reconciled or positively unstarted.
    No old helper may currently execute, and its exact original code/ownership
    remains pinned. The current refresh operation cannot authorize namespace
    writes queued under those old owner gates. Final-helper root intents are
    separately prohibited by the canonical preparer.
    """
    for helper in policy["original_helpers"]:
        prefix = "/api/automations/" + helper
        row, _ = http.request("GET", prefix)
        code, _ = http.request("GET", prefix + "/code")
        if (
            row.get("id") != helper
            or row.get("project_id") != policy["project_id"]
            or row.get("status") != "paused"
            or "running_run_id" not in row
            or row["running_run_id"] is not None
            or contract.identity(
                {
                    "project_id": row["project_id"],
                    "target": row["target"],
                    "status": row["status"],
                    "triggers": row["triggers"],
                    "files": code["current"]["files"],
                }
            )
            != policy["original_helper_pins"][helper]
        ):
            raise ValueError("Target revision requires all original pinned helpers to be idle")


def authorize(body, policy, settlement, http):
    settlement_checked(settlement, body["core"], policy)
    owner_checked(body, policy, http)
    if body["purpose"] == "write":
        helpers_idle(policy, http)
        workers_checked(settlement, policy, http)
        owner_checked(body, policy, http)  # Worker reads cannot lend a stale owner authority.

"""Yield only settled stopped epic compute; retain original ownership and admissions."""

import json
import re

from .automatic_recovery import current_attempt
from .credentials import DEV_SERVER
from .domain import PolicyError, digest
from .transport import RemoteError

STOPPED = {"blocked_children", "blocked", "failed", "cancelled", "drained"}
NATIVE_TERMINAL = {"succeeded", "failed", "cancelled"}


def current_owner(engine, root, native_run):
    identity = engine.native_identity
    owner = engine.config.get("recovery_store", {}).get("owner")
    if (
        engine.config.get("server") != DEV_SERVER
        or getattr(engine.http, "origin", None) != DEV_SERVER
        or not isinstance(identity, dict)
        or set(identity) != {"automation_id", "run_id", "attempt_id"}
        or identity.get("automation_id") != owner
        or identity.get("run_id") != native_run
        or any(
            not isinstance(identity[k], str)
            or not re.fullmatch(prefix + r"_[0-9a-f]{32}", identity[k])
            for k, prefix in [("automation_id", "aut"), ("run_id", "run"), ("attempt_id", "att")]
        )
    ):
        raise PolicyError("Claim reconciliation requires its actual DEV native owner")
    path = "/api/automations/" + owner
    row, _ = engine.http.request("GET", path)
    run, _ = engine.http.request("GET", path + "/runs/" + native_run)
    actor, item = run.get("started_by") or {}, run.get("item") or {}
    event = item.get("event") or {}
    data = event.get("data") or {}
    if (
        row.get("id") != owner
        or row.get("project_id") != engine.config["project_id"]
        or row.get("status") != "paused"
        or row.get("running_run_id") != native_run
        or run.get("id") != native_run
        or run.get("automation_id") != owner
        or run.get("status") != "running"
        or not current_attempt(run, identity, recovery=True)
        or actor.get("kind") != "person"
        or not isinstance(actor.get("id"), str)
        or not re.fullmatch(r"usr_[0-9a-f]{32}", actor["id"])
        or item.get("source") != "manual"
        or event.get("type") != "lap.automation.manual"
    ):
        raise PolicyError("Current native owner changed before claim reconciliation")
    if data.get("action") != "epic" or data.get("operation") not in {
        "start",
        "start-jira",
        "resume",
    }:
        return None  # Existing refresh drives retain their own authenticated authority.
    if (
        data["operation"] == "resume"
        and data.get("run_id") != root
        or not any(
            e["kind"] == "epic_start" and e["data"].get("native_run") == native_run
            for e in engine.journal.events(root)
        )
    ):
        raise PolicyError("Claim cleanup belongs to another original epic start")
    return path


def reconcile(engine, root, native_run):
    # Local/offline engines do not acquire authority to inspect platform peers.
    if getattr(engine, "native_identity", None) is None:
        return []
    journal, capacity = engine.journal, engine.capacity
    candidates = {}
    for row in journal.connection.execute(
        "SELECT run_id,document FROM ticket_claims WHERE state='active'"
    ).fetchall():
        claim = json.loads(row["document"])
        epic = claim.get("epic")
        if (
            epic
            and epic != root
            and claim["project"] == engine.config.get("project_id")
            and claim["repository"] == engine.config["repository"]
        ):
            candidates.setdefault(epic, []).append(row["run_id"])
    if not candidates:
        return []
    path = current_owner(engine, root, native_run)
    if path is None:
        return []
    parked = []
    for epic, claims in candidates.items():
        row = journal.connection.execute(
            "SELECT document FROM epics WHERE run_id=?", (epic,)
        ).fetchone()
        if not row:
            continue
        original = json.loads(row[0])
        members = {epic, *[n["run_id"] for n in original["nodes"].values()]}
        if (
            original["state"] not in STOPPED
            or not set(claims) <= members
            or journal.get(epic)["repository"] != engine.config["repository"]
            or any(capacity.unresolved(member) for member in members)
        ):
            continue
        starts = list(
            dict.fromkeys(
                e["data"].get("native_run")
                for e in journal.events(epic)
                if e["kind"] == "epic_start"
            )
        )
        if (
            not starts
            or len(starts) > 16
            or any(
                not isinstance(run, str)
                or not re.fullmatch(r"run_[0-9a-f]{32}", run)
                or run == native_run
                for run in starts
            )
        ):
            continue
        observations = []
        try:
            for run in starts:
                value, _ = engine.http.request("GET", path + "/runs/" + run)
                if (
                    value.get("id") != run
                    or value.get("automation_id") != engine.native_identity["automation_id"]
                    or value.get("status") not in NATIVE_TERMINAL
                ):
                    break
                observations.append({"run_id": run, "status": value["status"]})
        except RemoteError:
            continue  # Unknown peer cannot grant capacity. Other independent work may proceed.
        if len(observations) != len(starts):
            continue
        if current_owner(engine, root, native_run) != path:
            continue
        with journal.transaction():
            latest = journal.connection.execute(
                "SELECT document FROM epics WHERE run_id=?", (epic,)
            ).fetchone()
            if (
                not latest
                or latest[0] != row[0]
                or any(capacity.unresolved(member) for member in members)
            ):
                continue
            for child in claims:
                claim = capacity.get(child)
                if capacity.park(child, epic):
                    witness = {
                        "epic": epic,
                        "claim_digest": digest(json.loads(claim["document"])),
                        "native_runs": observations,
                        "parked_by": dict(engine.native_identity),
                    }
                    journal.record(child, "capacity_parked", witness)
                    parked.append(child)
        if parked:
            journal.checkpoint({"kind": "tick", "run_id": root})
    return parked

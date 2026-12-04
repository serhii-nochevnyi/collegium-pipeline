"""Checkpointed Jira transitions. Recovery observes; it never resends a write."""

import json
import re

from .adapters import jira_snapshot
from .domain import PolicyError, Task, digest
from .jira_epics import result_object
from .jira_projection import identifier, policy_checked, preview


def write_policy_checked(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "enabled", "issue_ids"}
        or value["schema_version"] != "jira-projection-write/v1"
        or type(value["enabled"]) is not bool
        or not isinstance(value["issue_ids"], list)
        or len(value["issue_ids"]) > 100
        or not all(identifier(x) for x in value["issue_ids"])
    ):
        raise PolicyError("Configure a bounded Jira projection write policy")
    return value


def issue_read(connection, cloud, issue_id, *, acceptance=False):
    fields = ["project", "status", "updated"]
    if acceptance:
        fields += ["summary", "description", "issuetype"]
    value = result_object(
        connection.call(
            "getJiraIssue",
            cloudId=cloud,
            issueIdOrKey=issue_id,
            fields=fields,
            expand="transitions.fields",
            view="full",
            responseContentFormat="html",
        )
    )
    nodes = value.get("issues", {}).get("nodes") if isinstance(value.get("issues"), dict) else None
    if nodes is not None:
        if not isinstance(nodes, list) or len(nodes) != 1:
            raise PolicyError("Projection read returned no unique Jira issue")
        value = nodes[0]
    if not isinstance(value, dict) or value.get("id") != issue_id:
        raise PolicyError("Projection issue identity differs")
    return value


def intents(journal, root):
    return [
        e["data"]["operation"]
        for e in journal.events(root)
        if e["kind"] == "jira_projection_intent"
    ]


def completed(journal, operation):
    return [
        e["data"]
        for e in journal.events(operation["run_id"])
        if e["kind"] == "jira_projection_done" and e["data"]["key"] == operation["key"]
    ]


def pending(journal, root=None):
    roots = (
        [root]
        if root
        else [
            r[0]
            for r in journal.connection.execute(
                "SELECT DISTINCT run_id FROM events WHERE kind='jira_projection_intent'"
            )
        ]
    )
    return [op for r in roots for op in intents(journal, r) if not completed(journal, op)]


def not_started(journal, operation):
    # The apply adapter records an attempt before checkpoint/transport, including
    # when used without a native hook. A durable intent alone cannot have sent.
    metered = [
        e["data"]
        for e in journal.events(operation["run_id"])
        if e["kind"] == "jira_projection_metered" and e["data"].get("operation") == operation
    ]
    if metered:
        if len(metered) != 1:
            raise PolicyError("Ambiguous metered Jira projection")
        key = "jira:projection:" + operation["key"]
        history = journal.events(operation["run_id"])
        if not any(e["kind"] == "broker_intent" and e["data"].get("key") == key for e in history):
            return True
        attempts = [
            e["data"]["operation"]
            for e in history
            if e["kind"] == "effect_attempt"
            and e["data"].get("operation", {}).get("kind") == "broker"
            and e["data"]["operation"].get("key") == key
        ]
        if len(attempts) != 1:
            return False
        semantic = attempts[0]
        return (
            semantic.get("run_id") == operation["run_id"]
            and semantic.get("operation") == "jira_projection_transition"
            and semantic.get("payload", {}).get("plan_digest") == digest(operation["plan"])
            and journal.effect_not_started(semantic)
        )
    attempted = any(
        e["kind"] == "effect_attempt" and e["data"]["operation"] == operation
        for e in journal.events(operation["run_id"])
    )
    return not attempted or journal.effect_not_started(operation)


def operation_checked(journal, operation):
    if not isinstance(operation, dict) or set(operation) != {"kind", "run_id", "key", "plan"}:
        raise PolicyError("Invalid Jira projection recovery operation")
    task = Task(**json.loads(journal.get(operation["run_id"])["task"]))
    plan = operation["plan"]
    if (
        operation["kind"] != "jira_projection"
        or task.source != "jira"
        or not isinstance(plan, dict)
        or plan.get("schema_version") != "jira-projection-preview/v1"
        or plan.get("writes") is not False
        or plan.get("status") != "ready"
        or plan.get("run_id") != operation["run_id"]
        or plan.get("repository") != task.repository
        or plan.get("acceptance_digest") != task.acceptance_digest
        or plan.get("issue", {}).get("id") != task.source_id
        or not identifier(plan.get("issue", {}).get("project_id"))
        or not identifier(plan.get("target_status_id"))
        or not identifier(plan.get("transition", {}).get("id"))
        or operation["key"] != digest({"root": operation["run_id"], "plan_digest": digest(plan)})
        or operation not in intents(journal, operation["run_id"])
    ):
        raise PolicyError("Jira projection recovery identity differs")
    return task, plan


def reconcile(journal, operation, connection=None, *, config=None, http=None):
    """Only GET metadata. An at-target observation does not attribute causality."""
    metered = [
        e
        for e in journal.events(operation["run_id"])
        if e["kind"] == "jira_projection_metered" and e["data"].get("operation") == operation
    ]
    if metered:
        from scripts.aggregate.jira_projection import reconcile as metered_reconcile

        if config is None:
            config = getattr(getattr(journal, "aggregate_native_controller", None), "config", None)
        return metered_reconcile(config, journal, operation, connection=connection, http=http)
    task, plan = operation_checked(journal, operation)
    if connection is None:
        from lap_mcp import connection as connect

        connection = connect("atlassian-rovo")
    issue = issue_read(connection, plan["cloud_id"], task.source_id)
    fields = issue.get("fields", {})
    if fields.get("project", {}).get("id") != plan["issue"]["project_id"]:
        raise PolicyError("Projection issue moved projects; no replacement write")
    observation = {
        "status_id": fields.get("status", {}).get("id"),
        "updated": fields.get("updated"),
    }
    done = completed(journal, operation)
    if (
        not identifier(observation["status_id"])
        or not isinstance(observation["updated"], str)
        or not observation["updated"]
    ):
        raise PolicyError("Projection readback has no current status/update metadata")
    value = {
        "kind": "jira_projection",
        "action_id": operation["key"],
        "plan_digest": digest(plan),
        "observed": observation,
        "reconciliation_writes": 0,
    }
    if observation["status_id"] != plan["target_status_id"]:
        return {
            **value,
            "status": "conflict" if done else "reconciling",
            "reason": "Target not observed; no automatic write retry",
        }
    if not done:
        journal.record(
            operation["run_id"],
            "jira_projection_done",
            {
                "key": operation["key"],
                "observed": observation,
                "attribution": "observed_target_not_causality",
            },
        )
    return {**value, "status": "already_projected" if done else "projected"}


def terminal_target(journal, run, config, http=None, github=None):
    """Verify the configured PR-only target from fresh GitHub observations."""
    from .config import config_digest

    if journal.get(run["run_id"])["config_digest"] != config_digest(config):
        raise PolicyError("Terminal projection configuration changed")
    if (
        run.get("state") != "ready_for_acceptance"
        or not run.get("pr")
        or run.get("delivery_target") != "reviewed_pr"
    ):
        raise PolicyError("Terminal Jira status requires an accepted configured delivery target")
    task = Task(**json.loads(journal.get(run["run_id"])["task"]))
    revision = {
        "head": run["head"],
        "base": run["base"],
        "acceptance_digest": task.acceptance_digest,
        "config_digest": journal.get(run["run_id"])["config_digest"],
    }
    quality = run.get("quality", {})
    for stage in ("validation", "review"):
        entry = quality.get(stage) or {}
        if (
            entry.get("verdict") != "pass"
            or entry.get("revision") != revision
            or not entry.get("session_id")
        ):
            raise PolicyError("Terminal projection lacks current-head independent quality evidence")
    doc = journal.connection.execute(
        "SELECT document FROM deliveries WHERE run_id=?", (run["run_id"],)
    ).fetchone()
    candidate = json.loads(doc[0]).get("candidate", {}) if doc else {}
    if (
        not candidate.get("session_id")
        or candidate["session_id"]
        in {
            quality["validation"]["session_id"],
            quality["review"]["session_id"],
        }
        or quality["validation"]["session_id"] == quality["review"]["session_id"]
    ):
        raise PolicyError("Terminal projection requires independent validation and review")
    if github is None:
        from .native_broker import NativeGithubApp

        github = NativeGithubApp(config, http, journal, run["run_id"])
    github.scope()
    pr, checks, statuses = github.pr_evidence(run["pr"]["number"])
    from .quality import verify_checks, verify_pr

    verify_pr(pr, repository_id=config["repository_id"], head=run["head"], base=run["base"])
    verify_checks(checks, statuses, head=run["head"], required=config["required_checks"])
    if (
        github.ref(config["base_branch"]) != run["base"]
        or pr["base"].get("ref") != config["base_branch"]
        or pr["head"].get("repo", {}).get("id") != config["repository_id"]
        or pr["head"].get("ref") != run["branch"]
        or f"<!-- collegium-run:{run['run_id']} -->" not in (pr.get("body") or "")
    ):
        raise PolicyError("Terminal projection PR ownership/base changed")
    return True


def prepare(
    journal, run, policy, write_policy, requested_digest, connection, *, verify_target=None
):
    """Fresh read-only validation shared by legacy and metered transition writers."""
    root = run["run_id"]
    task = Task(**json.loads(journal.get(root)["task"]))
    known = [op for op in intents(journal, root) if digest(op["plan"]) == requested_digest]
    permission = write_policy_checked(write_policy)
    if not permission["enabled"] or task.source_id not in permission["issue_ids"]:
        raise PolicyError("Jira projection writes are disabled for this issue")
    policy_checked(policy)
    if task.source != "jira" or task.repository != policy["repository"]:
        raise PolicyError("Jira projection task scope differs")
    other = [
        op
        for op in pending(journal)
        if op not in known
        and not not_started(journal, op)
        and op["plan"]["cloud_id"] == policy["cloud_id"]
        and op["plan"]["issue"]["id"] == task.source_id
    ]
    if other:
        raise PolicyError("Reconcile the existing Jira action before another projection")
    issue = issue_read(connection, policy["cloud_id"], task.source_id, acceptance=True)
    if jira_snapshot(issue, task.repository).acceptance_digest != task.acceptance_digest:
        raise PolicyError("Jira acceptance changed; replan before projection")
    plan = preview(task, run, policy, issue)
    if plan["status"] == "already_at_target" and digest(plan) == requested_digest:
        return plan
    if plan["status"] != "ready" or digest(plan) != requested_digest:
        raise PolicyError("Jira projection plan changed or is not ready")
    transition = next(t for t in issue["transitions"] if t.get("id") == plan["transition"]["id"])
    category = transition.get("to", {}).get("statusCategory", {}).get("key")
    if category not in {"new", "indeterminate", "done"}:
        raise PolicyError("Discover the target status category before applying projection")
    if category == "done":
        if verify_target is None or verify_target() is not True:
            raise PolicyError("Terminal Jira status needs fresh configured-target verification")
        current = issue_read(connection, policy["cloud_id"], task.source_id, acceptance=True)
        if (
            jira_snapshot(current, task.repository).acceptance_digest != task.acceptance_digest
            or digest(preview(task, run, policy, current)) != requested_digest
        ):
            raise PolicyError("Jira changed during delivery-target verification")
    return plan


def apply(journal, run, policy, write_policy, requested_digest, connection, *, verify_target=None):
    root = run["run_id"]
    if not isinstance(requested_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", requested_digest):
        raise PolicyError("Apply needs the exact projection preview digest")
    task = Task(**json.loads(journal.get(root)["task"]))
    aggregate = getattr(journal, "aggregate_native_controller", None)
    if aggregate is not None:
        from scripts.aggregate.jira_projection import apply as metered_apply

        return metered_apply(
            aggregate,
            run,
            policy,
            write_policy,
            requested_digest,
            connection,
            verify_target=verify_target,
        )
    known = [op for op in intents(journal, root) if digest(op["plan"]) == requested_digest]
    if known and not not_started(journal, known[-1]):
        return reconcile(journal, known[-1], connection)
    plan = prepare(
        journal,
        run,
        policy,
        write_policy,
        requested_digest,
        connection,
        verify_target=verify_target,
    )
    if plan["status"] == "already_at_target":
        return {
            "kind": "jira_projection",
            "status": "already_at_target",
            "plan_digest": requested_digest,
            "transition_dispatch_attempted": False,
        }
    operation = {
        "kind": "jira_projection",
        "run_id": root,
        "key": digest({"root": root, "plan_digest": requested_digest}),
        "plan": plan,
    }
    if known and operation != known[-1]:
        raise PolicyError("Unstarted projection identity changed")
    if not known:
        journal.record(root, "jira_projection_intent", {"operation": operation})
    journal.record(root, "effect_attempt", {"operation": operation})
    journal.checkpoint(operation)
    # No transport call can happen before the signed write-ahead snapshot above.
    try:
        result_object(
            connection.call(
                "executeWrite",
                cloudId=policy["cloud_id"],
                name="transitionJiraIssue",
                inputs={
                    "issueIdOrKey": task.source_id,
                    "transitionId": plan["transition"]["id"],
                    "historyMetadata": {
                        "type": "collegium-projection",
                        "extraData": {
                            "collegium_action": operation["key"],
                            "run_id": root,
                        },
                    },
                },
            )
        )
    except Exception:
        journal.record(root, "jira_projection_unknown", {"key": operation["key"]})
        raise
    return {**reconcile(journal, operation, connection), "transition_dispatch_attempted": True}

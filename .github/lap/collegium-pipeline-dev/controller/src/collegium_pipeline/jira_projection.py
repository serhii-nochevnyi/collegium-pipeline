"""Read-only Jira workflow projection plans. A preview never authorizes a write."""

import re
from uuid import UUID

from .domain import PolicyError, digest
from .jira_epics import result_object


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value) is not None


def policy_checked(policy):
    if not isinstance(policy, dict) or set(policy) != {
        "schema_version",
        "cloud_id",
        "repository",
        "projects",
    }:
        raise PolicyError("Configure an explicit Jira projection policy")
    try:
        cloud = str(UUID(policy["cloud_id"]))
    except (ValueError, TypeError, AttributeError) as exc:
        raise PolicyError("Projection requires a canonical Jira cloud ID") from exc
    if (
        policy["schema_version"] != "jira-projection/v1"
        or cloud != policy["cloud_id"]
        or not isinstance(policy["repository"], str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", policy["repository"])
        or not isinstance(policy["projects"], dict)
        or len(policy["projects"]) > 100
    ):
        raise PolicyError("Invalid Jira projection scope")
    for project, states in policy["projects"].items():
        if not identifier(project) or not isinstance(states, dict) or len(states) > 32:
            raise PolicyError("Projection needs immutable project IDs and bounded state mapping")
        for state, target in states.items():
            if (
                not isinstance(state, str)
                or not re.fullmatch(r"[a-z_]{1,64}", state)
                or not isinstance(target, dict)
                or set(target) != {"from_status_ids", "status_id", "transition_id"}
                or not identifier(target["status_id"])
                or not identifier(target["transition_id"])
                or not isinstance(target["from_status_ids"], list)
                or not 1 <= len(target["from_status_ids"]) <= 100
                or not all(identifier(x) for x in target["from_status_ids"])
            ):
                raise PolicyError("Projection mappings need explicit status and transition IDs")
    return policy


def preview(task, run, policy, issue):
    policy_checked(policy)
    if task.source != "jira" or task.repository != policy["repository"]:
        raise PolicyError("Projection task source/repository differs")
    if not isinstance(issue, dict) or issue.get("id") != task.source_id:
        raise PolicyError("Projection issue identity differs")
    fields = issue.get("fields", {})
    project = fields.get("project", {}).get("id")
    status = fields.get("status", {})
    current, updated = status.get("id"), fields.get("updated")
    if (
        not identifier(project)
        or not identifier(current)
        or not isinstance(updated, str)
        or not updated
        or not isinstance(issue.get("key"), str)
        or not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", issue["key"])
        or not isinstance(run.get("run_id"), str)
        or not run["run_id"]
        or not isinstance(run.get("state"), str)
    ):
        raise PolicyError("Projection needs a run identity and current Jira status/update metadata")
    plan = {
        "schema_version": "jira-projection-preview/v1",
        "writes": False,
        "run_id": run["run_id"],
        "state": run["state"],
        "head": run.get("head"),
        "policy_digest": digest(policy),
        "acceptance_digest": task.acceptance_digest,
        "cloud_id": policy["cloud_id"],
        "repository": task.repository,
        "issue": {"id": task.source_id, "key": issue["key"], "project_id": project},
        "expected": {"status_id": current, "updated": updated},
    }
    target = policy["projects"].get(project, {}).get(run["state"])
    if target is None:
        return {**plan, "status": "needs_mapping"}
    plan["target_status_id"] = target["status_id"]
    if current == target["status_id"]:
        return {
            **plan,
            "status": "already_at_target",
            "target_status_category": status.get("statusCategory", {}).get("key"),
        }
    if status.get("statusCategory", {}).get("key") == "done":
        return {**plan, "status": "blocked", "reason": "human_completion_conflict"}
    if current not in target["from_status_ids"]:
        return {**plan, "status": "blocked", "reason": "starting_status_not_allowed"}
    transitions = issue.get("transitions")
    if not isinstance(transitions, list):
        return {**plan, "status": "needs_transition_discovery"}
    matches = [
        x
        for x in transitions
        if isinstance(x, dict)
        and x.get("id") == target["transition_id"]
        and x.get("to", {}).get("id") == target["status_id"]
        and x.get("isAvailable", True) is True
    ]
    if len(matches) != 1:
        return {**plan, "status": "blocked", "reason": "transition_not_available"}
    transition = matches[0]
    category = transition.get("to", {}).get("statusCategory", {}).get("key")
    if category not in {"new", "indeterminate", "done"}:
        return {**plan, "status": "needs_transition_discovery"}
    plan["target_status_category"] = category
    screen = transition.get("fields")
    if (
        transition.get("hasScreen") is not False
        and not isinstance(screen, dict)
        or (isinstance(screen, dict) and any(x.get("required") for x in screen.values()))
    ):
        return {**plan, "status": "needs_transition_fields"}
    return {**plan, "status": "ready", "transition": {"id": target["transition_id"]}}


def read_preview(task, run, policy, connection):
    policy_checked(policy)
    if task.source != "jira" or task.repository != policy["repository"]:
        raise PolicyError("Projection task source/repository differs")
    issue = result_object(
        connection.call(
            "getJiraIssue",
            cloudId=policy["cloud_id"],
            issueIdOrKey=task.source_id,
            fields=["project", "status", "updated"],
            expand="transitions.fields",
            view="full",
            responseContentFormat="html",
        )
    )
    nodes = issue.get("issues", {}).get("nodes") if isinstance(issue.get("issues"), dict) else None
    if nodes is not None:
        if not isinstance(nodes, list) or len(nodes) != 1:
            raise PolicyError("Projection read returned no unique Jira issue")
        issue = nodes[0]
    return preview(task, run, policy, issue)

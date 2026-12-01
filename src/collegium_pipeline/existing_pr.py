"""Observe an explicitly pinned existing PR without replaying implementation."""

import json

from .ci import inspect_ci
from .config import config_digest
from .domain import PolicyError, Task, digest


def tree(github, head):
    commit = github.read("/git/commits/" + head)
    value = github.read("/git/trees/" + commit["tree"]["sha"] + "?recursive=1")
    if value.get("truncated"):
        raise PolicyError("Existing PR tree is incomplete")
    return {
        r["path"]: (r["sha"], r["mode"], r["type"]) for r in value["tree"] if r["type"] != "tree"
    }


def contains(github, tip, ancestor):
    pending, seen = [tip], set()
    while pending and len(seen) < 64:
        head = pending.pop()
        if head == ancestor:
            return True
        if head in seen:
            continue
        seen.add(head)
        pending.extend(p["sha"] for p in github.read("/git/commits/" + head)["parents"])
    return False


def observe(config, journal, github_factory, policy, ticket, *, adopt):
    binding = policy.get("existing_prs", {}).get(ticket)
    if (
        not binding
        or binding.get("repository") != config["repository"]
        or binding.get("mode") != "observe_external_merge"
        or binding.get("writes_allowed") is not False
    ):
        raise PolicyError("Existing PR is not explicitly admitted")
    task = Task(
        "jira",
        binding["jira_issue_id"],
        binding["repository"],
        ticket,
        json.dumps(binding, sort_keys=True),
    )
    if not adopt:
        row = journal.connection.execute(
            "SELECT id FROM runs WHERE repository=? AND source='jira' AND source_id=?",
            (task.repository, task.source_id),
        ).fetchone()
        if not row:
            raise PolicyError("Existing PR has not been adopted")
    run_id = journal.admit(task, config_digest(config), purpose="existing_pr_observation")
    events = journal.events(run_id)
    if events[0]["data"].get("purpose") != "existing_pr_observation":
        raise PolicyError("Cannot replace an implementation admission")
    old = [e["data"] for e in events if e["kind"] == "existing_pr_binding"]
    if old and old[-1]["digest"] != digest(binding):
        raise PolicyError("Existing PR binding changed")
    github = github_factory(run_id)
    pr, checks, statuses = github.pr_evidence(binding["number"])
    if (
        pr["state"] != "closed"
        or pr.get("merged") is not True
        or not pr.get("merged_at")
        or (
            pr.get("merge_commit_sha") is not None
            and pr["merge_commit_sha"] != binding["merge_commit"]
        )
        or pr["head"]["repo"]["id"] != config["repository_id"]
        or pr["base"]["repo"]["id"] != config["repository_id"]
        or pr["head"]["sha"] != binding["head"]
        or pr["head"]["ref"] != binding["branch"]
        or pr["base"]["ref"] != binding["base_branch"]
        or pr["base"]["sha"] != binding["merge_parent"]
    ):
        raise PolicyError("Existing PR identity or dependency changed")
    head = github.read("/git/commits/" + binding["head"])
    if [p["sha"] for p in head["parents"]] != [binding["implementation_base"]]:
        raise PolicyError("Existing PR is not the pinned single implementation commit")
    before, after = tree(github, binding["implementation_base"]), tree(github, binding["head"])
    changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
    if changed != sorted(binding["allowed_paths"]) or any(
        after.get(p, (None, None))[1] != "100644" for p in changed
    ):
        raise PolicyError("Existing implementation differs from its admitted paths")
    merged_before, merged_after = (
        tree(github, binding["merge_parent"]),
        tree(github, binding["merge_commit"]),
    )
    merged_changes = sorted(
        p
        for p in merged_before.keys() | merged_after.keys()
        if merged_before.get(p) != merged_after.get(p)
    )
    if merged_changes != changed or any(merged_after.get(p) != after.get(p) for p in changed):
        raise PolicyError("Merged implementation differs from the original PR")
    tip = github.read("/git/ref/heads/" + binding["base_branch"])["object"]["sha"]
    if not contains(github, tip, binding["merge_commit"]):
        raise PolicyError("Merged PR is not in the current integration branch")
    for dependency in binding["dependencies"]:
        dep, dep_checks, dep_statuses = github.pr_evidence(dependency["number"])
        if (
            dep["state"] != "closed"
            or dep.get("merged") is not True
            or not dep.get("merged_at")
            or dep["head"]["sha"] != dependency["head"]
            or (
                dep.get("merge_commit_sha") is not None
                and dep["merge_commit_sha"] != dependency["merge_commit"]
            )
        ):
            raise PolicyError("Pinned dependency PR changed")
        if not contains(github, binding["merge_commit"], dependency["merge_commit"]):
            raise PolicyError("Dependency merge is not in the adopted implementation history")
        if (
            inspect_ci(
                dep_checks,
                dep_statuses,
                head=dependency["head"],
                required=binding["required_checks"],
            )["state"]
            != "green"
        ):
            raise PolicyError("Pinned dependency checks are not green")
    current = github.read("/pulls/" + str(binding["number"]))
    if (current["head"]["sha"], current["base"]["sha"]) != (pr["head"]["sha"], pr["base"]["sha"]):
        raise PolicyError("Existing PR changed during observation")
    if not old:
        journal.record(run_id, "existing_pr_binding", {"digest": digest(binding), "ticket": ticket})
    ci = inspect_ci(checks, statuses, head=binding["head"], required=binding["required_checks"])
    result = {
        "run_id": run_id,
        "ticket": ticket,
        "state": "externally_merged_pr_observed",
        "ci": ci,
        "pr": {
            "number": binding["number"],
            "url": pr["html_url"],
            "head": binding["head"],
            "merge_commit": binding["merge_commit"],
        },
        "changed_paths": changed,
        "binding_digest": digest(binding),
        "workers_started": 0,
        "implementation_reexecuted": False,
        "new_pr_created": False,
        "merged": False,
        "write_authority": False,
        "external_merge_observed": True,
        "integration_head_observed": tip,
        "merged_implementation_verified": True,
    }
    journal.record(run_id, "existing_pr_observation", result)
    journal.checkpoint({"kind": "existing_pr_observation", "run_id": run_id})
    return result

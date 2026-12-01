"""One versioned owner replan for the QA compiler compatibility amendment."""

import json
from dataclasses import asdict
from urllib.parse import quote

from .capacity import Capacity
from .config import config_digest
from .domain import PolicyError, Task


def replan(driver, root, task, previous, policy, identity):
    journal, config = driver.journal, driver.config
    amendment = policy.get("replan") or {}
    row, doc = journal.get(root), driver._load(root)
    old_task = Task(**json.loads(row["task"]))
    target_digest = config_digest(config)
    done = [e for e in journal.events(root) if e["kind"] == "manual_profile_replan"]
    if row["config_digest"] == target_digest and old_task == task:
        if not done or done[-1]["data"]["new_task_digest"] != task.acceptance_digest:
            raise PolicyError("Replan has no matching owner transition receipt")
        return
    if (
        config["repository"] != "pdffiller/qa-pdffiller-tests"
        or task.acceptance_digest != policy["task_digest"]
        or task.source != "jira"
        or task.source_id != policy["jira_issue_id"]
        or row["config_digest"] != amendment.get("previous_config_digest")
        or row["config_digest"] != config_digest(previous)
        or old_task.acceptance_digest != amendment.get("previous_task_digest")
        or {k: v for k, v in asdict(old_task).items() if k != "requirements"}
        != {k: v for k, v in asdict(task).items() if k != "requirements"}
        or row["state"] != "planning"
        or row["pending_intent"]
        or not doc
        or doc["state"] not in {"failed", "blocked", "fixing", "reviewing"}
        or doc["head"] != amendment.get("previous_head")
        or not amendment.get("reason")
    ):
        raise PolicyError("Replan is limited to the exact failed QA pilot revision")
    mutable = {"allowed_paths", "native_broker", "max_worker_jobs"}
    if (
        {k: v for k, v in previous.items() if k not in mutable}
        != {k: v for k, v in config.items() if k not in mutable}
        or config["allowed_paths"] != previous["allowed_paths"] + ["tsconfig.json"]
        or policy["allowed_paths"] != config["allowed_paths"]
        or config["max_worker_jobs"] != 20
        or {k: v for k, v in config["native_broker"].items() if k != "approved_digest"}
        != {k: v for k, v in previous["native_broker"].items() if k != "approved_digest"}
    ):
        raise PolicyError("Replan cannot change authority beyond the one CI configuration path")
    from .shutdown import requested

    if requested(journal, root):
        raise PolicyError("An explicit shutdown request must be resolved separately")
    capacity = Capacity(journal, config)
    claim = capacity.get(root)
    if claim and (claim["epic"] or claim["state"] in {"dormant", "awaiting_merge"}):
        raise PolicyError("Replan needs quiescent single-ticket ownership")
    for child in journal.connection.execute(
        "SELECT id FROM runs WHERE source_id LIKE ?", (root + ":%",)
    ).fetchall():
        for event in journal.events(child[0]):
            if event["kind"] != "launched":
                continue
            launch = event["data"]
            turn = driver.workers.platform.observe(launch["session_id"], launch["turn_id"])
            session, _ = driver.workers.http.request(
                "GET", "/session/" + quote(launch["session_id"], safe="")
            )
            if (
                turn.get("status") not in {"completed", "failed", "cancelled"}
                or session.get("status") not in {"idle", "error", "terminated"}
                or session.get("project_id") != config["project_id"]
            ):
                raise PolicyError("An original worker is still active or uncertain")
    settled = driver.workers.drain(root)
    if settled["pending"] or capacity.unresolved(root):
        raise PolicyError("Settle all old workers and external actions before replanning")
    driver.github.scope()
    if (
        driver.github.ref(config["base_branch"]) != doc["base"]
        or driver.github.ref(doc["branch"]) != doc["head"]
    ):
        raise PolicyError("Repository revisions changed before the owner replan")
    if doc.get("pr"):
        pr = driver.github.read("/pulls/" + str(doc["pr"]["number"]))
        if (
            pr.get("state") != "open"
            or pr.get("draft") is not True
            or pr.get("merged") is not False
            or pr.get("node_id") != doc["pr"]["node_id"]
            or pr.get("head", {}).get("sha") != doc["head"]
            or pr.get("head", {}).get("ref") != doc["branch"]
            or pr.get("base", {}).get("sha") != doc["base"]
            or pr.get("base", {}).get("repo", {}).get("id") != config["repository_id"]
        ):
            raise PolicyError("Replan cannot replace or mutate a different PR")
    driver.account_usage(root, doc)
    previous_artifact = driver.artifacts.put(
        {
            "task": asdict(old_task),
            "delivery": doc,
            "claim": claim,
            "config_digest": row["config_digest"],
        }
    )
    receipt = {
        "previous_artifact": previous_artifact,
        "previous_config_digest": row["config_digest"],
        "new_config_digest": target_digest,
        "previous_task_digest": old_task.acceptance_digest,
        "new_task_digest": task.acceptance_digest,
        "native_run": identity["run_id"],
        "reason": amendment["reason"],
        "added_path": "tsconfig.json",
        "preserved_head": doc["head"],
        "preserved_pr": doc.get("pr"),
    }
    with journal.transaction():
        journal.connection.execute(
            "UPDATE runs SET task=?,config_digest=?,version=version+1 WHERE id=?",
            (json.dumps(asdict(task), sort_keys=True), target_digest, root),
        )
        journal.connection.execute("DELETE FROM ticket_claims WHERE run_id=?", (root,))
        journal._event(root, "manual_profile_replan", receipt)
        journal._event(
            root,
            "manual_delivery_deadline",
            {
                "deadline": driver.clock() + config.get("max_delivery_seconds", 3600),
                "native_run": identity["run_id"],
                "reason": amendment["reason"],
                "original_started_at": doc["started_at"],
            },
        )
        doc.update(
            state="planning",
            cycle=doc["cycle"] + 1,
            repairs=0,
            same_cause=0,
            failure_fingerprint=None,
            plan_attempt=0,
            plan=None,
            candidate=None,
            validation=None,
            review=None,
            feedback={"owner_replan": receipt},
            reason=None,
            ci_started_at=None,
            delivered=False,
        )
        driver._save(root, doc)


def previous_config(config, policy):
    """The full old digest guards every field of this minimal before-image."""
    amendment = policy.get("replan")
    if not amendment:
        return None
    old = json.loads(json.dumps(config))
    old["allowed_paths"] = config["allowed_paths"][:-1]
    old["max_worker_jobs"] = 14
    old["native_broker"]["approved_digest"] = amendment["previous_broker_digest"]
    if config_digest(old) != amendment["previous_config_digest"]:
        raise PolicyError("CI amendment changes more than its approved before-image")
    return old

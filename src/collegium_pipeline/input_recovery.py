"""One owner continuation of the proven empty QA input-transport failure."""

import json

from .capacity import Capacity
from .config import config_digest
from .delivery_workers import parse_result
from .domain import PolicyError, Task


def recover(driver, root, policy, identity):
    j, c = driver.journal, driver.config
    pin = policy.get("input_recovery") or {}
    doc = driver._load(root)
    row = j.get(root)
    if any(e["kind"] == "manual_input_recovery" for e in j.events(root)):
        return
    if (
        c["repository"] != "pdffiller/qa-pdffiller-tests"
        or row["config_digest"] != config_digest(c)
        or Task(**json.loads(row["task"])).acceptance_digest != policy["task_digest"]
        or not doc
        or doc["state"] not in {"implementing", "failed"}
        or doc.get("candidate")
        or doc.get("pr")
        or doc["head"] != policy["replan"]["previous_head"]
        or not doc.get("plan")
        or doc["plan"]["verdict"] != "pass"
        or not pin.get("session_id")
    ):
        raise PolicyError("Input recovery is limited to the exact empty QA implementation")
    native, _ = driver.workers.http.request(
        "GET", "/api/automations/" + c["recovery_store"]["owner"] + "/runs/" + pin["native_run"]
    )
    if native["status"] != "failed":
        raise PolicyError("Original native attempt is still active")
    found = []
    for child in j.connection.execute(
        "SELECT id FROM runs WHERE source_id LIKE ?", (root + ":%",)
    ).fetchall():
        launches = [e["data"] for e in j.events(child[0]) if e["kind"] == "launched"]
        for launch in launches:
            if launch["session_id"] == pin["session_id"]:
                found.append((child[0], launch))
    if len(found) != 1:
        raise PolicyError("Original input-transport launch is not unique")
    job, launch = found[0]
    observed = driver.workers.platform.observations(launch["session_id"], launch["turn_id"])
    if (
        observed["turn"]["status"] != "completed"
        or observed["session"]["status"] != "idle"
        or observed["session"]["project_id"] != c["project_id"]
    ):
        raise PolicyError("Original input worker is not definitively quiescent")
    events = observed["events"]
    stop = next(n for n, e in enumerate(events) if e.get("type") == "session.status_idle")
    original = {**observed, "events": events[: stop + 1]}
    failed = parse_result(observed["turn"]["answer"])
    uses = [e for e in original["events"] if e.get("type") == "agent.tool_use"]
    if (
        failed["job_key"] != pin["job_key"]
        or failed["stage"] != "implementing"
        or failed["verdict"] != "fail"
        or failed["payload"] != {}
        or len(uses) != 1
        or "COLLEGIUM_RUNTIME_PROBE" not in uses[0].get("input", {}).get("command", "")
    ):
        raise PolicyError("Input recovery cannot discard a checkout or candidate")
    child = j.get(job)
    if child["pending_intent"]:
        driver.workers._reject_checkout(
            root,
            job,
            child,
            original,
            {"reason": "Pinned original worker refused the oversized bootstrap before checkout"},
        )
    if not any(
        e["kind"] == "rejected_usage" and e["data"]["child"] == pin["diagnostic_turn"]
        for e in j.events(root)
    ):
        diagnostic = [e for e in events[stop + 1 :] if e.get("type") == "session.status_idle"]
        if len(diagnostic) != 1:
            raise PolicyError("Input diagnostic usage is incomplete")
        usage = driver.workers._worker_usage({"events": diagnostic})
        if not usage["usage_verified"]:
            raise PolicyError("Input diagnostic usage is unverifiable")
        j.record(
            root,
            "rejected_usage",
            {"child": pin["diagnostic_turn"], "tokens": usage["observed_tokens"]},
        )
    settled = driver.workers.drain(root)
    if settled["pending"] or Capacity(j, c).unresolved(root):
        raise PolicyError("Original external actions must be settled")
    driver.github.scope()
    if (
        driver.github.ref(c["base_branch"]) != doc["base"]
        or driver.github.ref(doc["branch"]) != doc["head"]
    ):
        raise PolicyError("Repository moved before input recovery")
    driver.account_usage(root, doc)
    before = driver.artifacts.put(doc)
    with j.transaction():
        j._event(
            root,
            "manual_input_recovery",
            {
                "previous_artifact": before,
                "native_run": identity["run_id"],
                "failed_worker": launch,
                "preserved_head": doc["head"],
                "reason": "Verified input failure before checkout; no candidate was produced",
            },
        )
        j._event(
            root,
            "manual_delivery_deadline",
            {
                "deadline": driver.clock() + 3600,
                "native_run": identity["run_id"],
                "reason": "Bounded input-transport maintenance",
            },
        )
        doc.update(
            state="implementing",
            plan_attempt=doc["plan_attempt"] + 1,
            protocol_failures=0,
            reason=None,
            feedback=failed,
        )
        driver._save(root, doc)


def resume_validation(driver, root, policy, identity):
    """One owner retry of the confirmed outer-tool timeout; no quality acceptance."""
    j, c = driver.journal, driver.config
    pin = policy.get("validation_timeout_recovery") or {}
    doc = driver._load(root)
    if not pin or any(e["kind"] == "manual_validation_timeout_retry" for e in j.events(root)):
        return
    if doc["state"] == "validating":
        current = j.connection.execute(
            "SELECT id,pending_intent FROM runs WHERE source_id=?",
            (root + f":{doc['cycle']}:validating:{doc['plan_attempt']}",),
        ).fetchone()
        if (
            current
            and current["pending_intent"]
            and any(e["kind"] == "launched" for e in j.events(current["id"]))
        ):
            # Reconciliation recovered the already-started successor. Normal
            # NativeJobs proof checks decide its result; never discard/relaunch it.
            return
    if (
        c["repository"] != "pdffiller/qa-pdffiller-tests"
        or j.get(root)["config_digest"] != config_digest(c)
        or Task(**json.loads(j.get(root)["task"])).acceptance_digest != policy["task_digest"]
        or doc["state"] not in {"validating", "failed"}
        or (
            doc["state"] == "failed"
            and doc.get("reason") != "Checkout protocol retry limit exhausted"
        )
        or doc["head"] != pin["head"]
        or not doc.get("candidate")
        or doc.get("pr")
    ):
        raise PolicyError("Validation timeout retry differs from the pinned failed revision")
    native, _ = driver.workers.http.request(
        "GET", "/api/automations/" + c["recovery_store"]["owner"] + "/runs/" + pin["native_run"]
    )
    if native["status"] not in {"failed", "cancelled"}:
        raise PolicyError("Original validation controller is still active")
    launches = []
    for child in j.connection.execute(
        "SELECT id FROM runs WHERE source_id=?", (root + ":" + pin["job_key"],)
    ).fetchall():
        launches.extend(e["data"] for e in j.events(child[0]) if e["kind"] == "launched")
    if len(launches) != 1 or launches[0]["session_id"] != pin["session_id"]:
        raise PolicyError("Timed-out validation launch is ambiguous")
    launch = launches[0]
    observed = driver.workers.platform.observations(launch["session_id"], launch["turn_id"])
    failed = parse_result(observed["turn"]["answer"])
    if (
        observed["session"]["status"] != "idle"
        or observed["turn"]["status"] != "completed"
        or failed["job_key"] != pin["job_key"]
        or failed["stage"] != "validating"
        or failed["verdict"] != "fail"
        or not any(
            "143" in str(e.get("content", ""))
            for e in observed["events"]
            if e.get("type") == "agent.tool_result"
        )
    ):
        raise PolicyError("No definitive failed outer-tool timeout was observed")
    from .shutdown import requested

    if (
        requested(j, root)
        or driver.workers.drain(root)["pending"]
        or Capacity(j, c).unresolved(root)
    ):
        raise PolicyError("Settle previous work before validation retry")
    driver.github.scope()
    if (
        driver.github.ref(c["base_branch"]) != doc["base"]
        or driver.github.ref(doc["branch"]) != doc["head"]
    ):
        raise PolicyError("Repository moved before validation retry")
    driver.account_usage(root, doc)
    with j.transaction():
        j._event(
            root,
            "manual_validation_timeout_retry",
            {
                "failed_launch": launch,
                "native_run": identity["run_id"],
                "preserved_head": doc["head"],
                "outer_timeout_ms": 600000,
            },
        )
        j._event(
            root,
            "manual_delivery_deadline",
            {
                "deadline": driver.clock() + 3600,
                "native_run": identity["run_id"],
                "reason": "Bounded outer-tool timeout maintenance",
            },
        )
        doc.update(
            state="validating",
            protocol_failures=0,
            plan_attempt=doc["plan_attempt"] + 1,
            validation=None,
            review=None,
            reason=None,
        )
        driver._save(root, doc)

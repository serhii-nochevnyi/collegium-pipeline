"""Owner-supplied untrusted patch recovery, gated by remote precommit evidence."""

import json

from .broker import changes_checked
from .candidate_artifacts import decode_candidate
from .delivery_workers import validation_commands
from .domain import PolicyError, digest
from .platform import confirmed_pending_launch


def failed_frame(observed, launch, project, *, statuses=("failed", "cancelled")):
    """Select the failed launch, even when its sandbox later exported files."""
    session, turn, events = observed["session"], observed["turn"], observed["events"]
    if (
        session.get("id") != launch["session_id"]
        or session.get("project_id") != project
        or session.get("status") not in {"idle", "error", "terminated"}
        or turn.get("id") != launch["turn_id"]
        or turn.get("session_id") != launch["session_id"]
        or turn.get("status") not in statuses
    ):
        raise PolicyError("Recovery requires the definitively closed pinned turn")
    trace = turn.get("trace_id")
    starts = [
        i
        for i, e in enumerate(events)
        if trace
        and e.get("type") == "user.message"
        and e.get("traceparent", "").startswith("00-" + trace + "-")
    ]
    if len(starts) != 1:
        raise PolicyError("Failed turn trace is ambiguous")
    start = starts[0]
    running = next(
        (e for e in events[start + 1 :] if e.get("type") == "session.status_running"), {}
    )
    execution = running.get("execution_id")
    end = next(
        (
            i
            for i in range(start + 1, len(events))
            if execution
            and events[i].get("type") == "session.status_idle"
            and events[i].get("execution_id") == execution
        ),
        None,
    )
    if end is None or any(e.get("type") == "user.message" for e in events[start + 1 : end + 1]):
        raise PolicyError("Failed turn end is missing or interleaved")
    return {**observed, "events": events[start : end + 1]}, execution


def check_receipt(http, policy, config, envelope, base, remote_run):
    checker = policy["candidate_checker"]
    path = "/api/automations/" + checker["automation_id"]
    row, _ = http.request("GET", path)
    code, _ = http.request("GET", path + "/code")
    native, _ = http.request("GET", path + "/runs/" + remote_run)
    if (
        row.get("status") != "paused"
        or row.get("project_id") != config["project_id"]
        or row.get("target", {}).get("command") != "python3 registry-check/entry.py"
        or row.get("target", {}).get("secrets") != ["project/NPM_TOKEN"]
        or any(row.get("target", {}).get(k) for k in ("mcp_servers", "variables"))
        or row.get("target", {}).get("repositories")
        != [
            {
                "type": "github_repository",
                "connection": config["github_connection_id"],
                "url": "https://github.com/" + config["repository"],
                "access": "read",
            }
        ]
        or digest(code["current"]["files"]) != checker["files_digest"]
        or native.get("code_ref") != "v" + str(code["current"]["version"])
        or native.get("status") != "succeeded"
        or native.get("started_by", {}).get("kind") != "person"
        or native.get("automation_id") != checker["automation_id"]
    ):
        raise PolicyError("Precommit checker ownership, code or terminal status differs")
    marker = "COLLEGIUM_QA_CANDIDATE="
    matches = [
        line[len(marker) :]
        for line in (native.get("output_tail") or "").splitlines()
        if line.startswith(marker)
    ]
    if len(matches) != 1:
        raise PolicyError("Precommit receipt is missing or ambiguous")
    value = json.loads(matches[0])
    if (
        value.get("candidate_sha256") != envelope["sha256"]
        or value.get("base") != base
        or value.get("passed") is not True
        or value.get("files_unchanged") is not True
        or value.get("protected_files_unchanged") is not True
        or [r.get("argv") for r in value.get("results", [])] != validation_commands(config)
        or not all(
            type(r.get("exit_code")) is int and r["exit_code"] == 0 for r in value["results"]
        )
    ):
        raise PolicyError("Precommit receipt does not prove this candidate and full command scope")
    return {
        "automation_id": checker["automation_id"],
        "native_run": remote_run,
        "code_ref": native["code_ref"],
        "result": value,
    }


def recover(driver, root, event, policy, identity):
    journal, config = driver.journal, driver.config
    doc = driver._load(root)
    envelope = event["candidate"]
    sha = envelope["sha256"]
    files = decode_candidate(envelope)
    if set(files) != set(config["allowed_paths"]):
        raise PolicyError("Recovery differs from exact admitted paths")
    changes_checked(files, config["allowed_paths"])
    if doc.get("recovered_candidate_sha"):
        if doc["recovered_candidate_sha"] != sha:
            raise PolicyError("A different recovery candidate is already admitted")
        return
    if (
        doc.get("pr")
        or doc.get("candidate")
        or doc["head"] != doc["base"]
        or doc["state"] != "fixing"
    ):
        raise PolicyError("Recovery is limited to an unpublished failed producer")
    receipt = check_receipt(
        driver.workers.http, policy, config, envelope, doc["base"], event["check_run"]
    )
    jobs = journal.connection.execute(
        "SELECT id FROM runs WHERE source_id=?",
        (root + f":{doc['cycle']}:fixing:{doc['plan_attempt']}",),
    ).fetchall()
    if len(jobs) != 1:
        raise PolicyError("Original producer job is ambiguous")
    job = jobs[0][0]
    child = journal.get(job)
    launches = [e["data"] for e in journal.events(job) if e["kind"] == "launched"]
    if len(launches) != 1:
        raise PolicyError("Original producer launch is ambiguous")
    launch = launches[0]
    observed = driver.workers.platform.observations(launch["session_id"], launch["turn_id"])
    frame, execution = failed_frame(observed, launch, config["project_id"])
    usage = driver.workers._worker_usage(frame)
    if not usage["usage_verified"]:
        raise PolicyError("Failed producer usage is unverified")
    if child["pending_intent"]:
        if confirmed_pending_launch(journal, job) != launch:
            raise PolicyError("Pending producer identity differs")
        driver.workers._reject_checkout(
            root,
            job,
            child,
            frame,
            {
                "reason": "Producer failed at native deadline; owner recovered untrusted files",
                "execution_id": execution,
            },
        )
    elif not any(e["kind"] == "checkout_rejected" for e in journal.events(job)):
        raise PolicyError("Original producer has not been settled")
    # Account sandbox export turns separately; never substitute their usage for
    # the original producer and never accept their aborted output as a verdict.
    for idle in observed["events"]:
        if idle.get("type") != "session.status_idle" or idle.get("execution_id") == execution:
            continue
        key = job + ":export:" + str(idle.get("execution_id"))
        extra = driver.workers._worker_usage({"events": [idle]})
        if not extra["usage_verified"]:
            raise PolicyError("Candidate export usage is unverified")
        if not any(
            e["kind"] == "rejected_usage" and e["data"].get("child") == key
            for e in journal.events(root)
        ):
            journal.record(
                root, "rejected_usage", {"child": key, "tokens": extra["observed_tokens"]}
            )
    driver.account_usage(root, doc)
    if doc["tokens"] >= event["max_total_tokens"]:
        raise PolicyError("Recovery allowance is exhausted")
    provenance = {
        "candidate_sha256": sha,
        "producer_session": launch["session_id"],
        "producer_turn": launch["turn_id"],
        "producer_status": observed["turn"]["status"],
        "precommit": receipt,
        "native_run": identity["run_id"],
    }
    artifact = driver.artifacts.put(provenance)
    with journal.transaction():
        journal._event(
            root,
            "manual_delivery_deadline",
            {
                "deadline": driver.clock() + config.get("max_delivery_seconds", 3600),
                "reason": "Owner-authorized continuation after registry maintenance",
                "native_run": identity["run_id"],
                "original_started_at": doc["started_at"],
            },
        )
        journal._event(
            root, "owner_candidate_recovered", {"sha256": sha, "provenance_digest": artifact}
        )
        doc.update(
            candidate={
                "session_id": launch["session_id"],
                "payload": {"changes": files},
                "producer_status": "failed_unaccepted",
                "schema_version": "owner-candidate/v1",
                "precommit": {
                    **{k: receipt[k] for k in ("automation_id", "native_run", "code_ref")},
                    "candidate_sha256": sha,
                    "base": doc["base"],
                    "results": [
                        {k: row[k] for k in ("argv", "exit_code", "log_sha256")}
                        for row in receipt["result"]["results"]
                    ],
                    "passed": True,
                },
                "provenance_digest": artifact,
            },
            validation=None,
            review=None,
            state="publishing",
            recovered_candidate_sha=sha,
            plan_attempt=doc["plan_attempt"] + 1,
        )
        driver._save(root, doc)


def recover_checked(driver, root, policy, identity):
    """Owner imports checked bytes without accepting a rejected producer verdict."""
    from .candidate_transfer import resolve
    from .capacity import Capacity
    from .config import config_digest
    from .domain import Task
    from .shutdown import requested

    j, c = driver.journal, driver.config
    doc, row = driver._load(root), j.get(root)
    pin = policy.get("checked_export_recovery") or {}
    if doc.get("checked_export_recovered"):
        if doc["checked_export_recovered"] != pin.get("candidate_sha256"):
            raise PolicyError("A different checked export was already admitted")
        return
    if (
        c["repository"] != "pdffiller/qa-pdffiller-tests"
        or row["config_digest"] != config_digest(c)
        or Task(**json.loads(row["task"])).acceptance_digest != policy["task_digest"]
        or doc.get("candidate")
        or doc.get("pr")
        or requested(j, root)
        or doc["head"] != policy["replan"]["previous_head"]
        or not doc.get("plan")
        or doc["plan"]["verdict"] != "pass"
    ):
        raise PolicyError("Checked recovery is limited to the exact unpublished QA revision")
    native, _ = driver.workers.http.request(
        "GET", "/api/automations/" + c["recovery_store"]["owner"] + "/runs/" + pin["native_run"]
    )
    if native["status"] != "failed":
        raise PolicyError("The original controller is still active")
    found = []
    for child in j.connection.execute(
        "SELECT id FROM runs WHERE source_id LIKE ?", (root + ":%",)
    ).fetchall():
        for e in j.events(child[0]):
            if e["kind"] != "launched":
                continue
            launch = e["data"]
            session, _ = driver.workers.http.request("GET", "/session/" + launch["session_id"])
            turn = driver.workers.platform.observe(launch["session_id"], launch["turn_id"])
            if session.get("status") not in {"idle", "error", "terminated"} or turn.get(
                "status"
            ) not in {"completed", "failed", "cancelled"}:
                raise PolicyError("A previous worker is still active or uncertain")
            if launch["session_id"] == pin["session_id"]:
                found.append((child[0], launch))
    if len(found) != 1:
        raise PolicyError("Checked producer identity is ambiguous")
    job, launch = found[0]
    if not any(e["kind"] == "checkout_rejected" for e in j.events(job)):
        raise PolicyError("The original producer has not been rejected and charged")
    packets = [e["data"]["packet_digest"] for e in j.events(job) if e["kind"] == "job_started"]
    if len(packets) != 1:
        raise PolicyError("Original producer packet is ambiguous")
    packet = driver.artifacts.get(packets[0])
    if packet["job_key"] != pin["job_key"] or packet["revision"]["head"] != doc["head"]:
        raise PolicyError("Checked export belongs to a different producer revision")
    exported = driver.workers.platform.observations(pin["session_id"], pin["export_turn"])
    frame, execution = failed_frame(
        exported,
        {"session_id": pin["session_id"], "turn_id": pin["export_turn"]},
        c["project_id"],
        statuses=("completed",),
    )
    ref = {"manifest": packet["candidate_export"]["manifest"], "sha256": pin["candidate_sha256"]}
    if json.loads(exported["turn"]["answer"]) != {"schema_version": "checked-export/v1", **ref}:
        raise PolicyError("Export turn did not return the exact pinned reference")
    files, proof = resolve(frame, packet["candidate_export"], ref, validation_commands(c))
    changes_checked(files, c["allowed_paths"])
    usage = driver.workers._worker_usage(frame)
    if not usage["usage_verified"]:
        raise PolicyError("Export usage is unverified")
    key = job + ":checked-export:" + execution
    if not any(
        e["kind"] == "rejected_usage" and e["data"].get("child") == key for e in j.events(root)
    ):
        j.record(root, "rejected_usage", {"child": key, "tokens": usage["observed_tokens"]})
    settled = driver.workers.drain(root)
    if settled["pending"] or Capacity(j, c).unresolved(root):
        raise PolicyError("Previous external actions must be settled")
    driver.github.scope()
    if (
        driver.github.ref(c["base_branch"]) != doc["base"]
        or driver.github.ref(doc["branch"]) != doc["head"]
    ):
        raise PolicyError("Repository moved before checked recovery")
    driver.account_usage(root, doc)
    provenance = driver.artifacts.put(
        {"packet": packet, "proof": proof, "export_observation": frame}
    )
    with j.transaction():
        j._event(
            root,
            "checked_export_recovered",
            {
                "sha256": ref["sha256"],
                "provenance_digest": provenance,
                "native_run": identity["run_id"],
            },
        )
        j._event(
            root,
            "manual_delivery_deadline",
            {
                "deadline": driver.clock() + 3600,
                "native_run": identity["run_id"],
                "reason": "Bounded checked-export continuation",
            },
        )
        doc.update(
            candidate={
                "schema_version": "owner-candidate/v2",
                "session_id": launch["session_id"],
                "producer_status": "rejected_transport",
                "payload": {"changes": files},
                "precommit": proof,
                "provenance_digest": provenance,
            },
            validation=None,
            review=None,
            state="publishing",
            cycle=doc["cycle"] + 1,
            checked_export_recovered=ref["sha256"],
            protocol_failures=0,
            reason=None,
        )
        driver._save(root, doc)

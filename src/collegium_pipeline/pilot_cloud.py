import json
from pathlib import Path

from .artifacts import Artifacts
from .config import config_digest, load_config
from .credentials import DEV_SERVER
from .decision_handoff import person_run
from .delivery import Delivery, serial_lock
from .domain import PolicyError, Task
from .native_broker import NativeGithubApp
from .recovery import (
    Checkpoints,
    ExternalRecoveryRequired,
    WriteAhead,
    intended_execution,
    reconcile_existing,
    recovery_owner,
    recovery_profiles,
)
from .store import Journal
from .ticket_cloud import status
from .transport import JsonHttp


def check_task(task, policy, config):
    if (
        task.source != "jira"
        or task.source_id != policy["jira_issue_id"]
        or task.repository != config["repository"]
        or task.acceptance_digest != policy["task_digest"]
    ):
        raise PolicyError("Pilot admits only the exact owner-selected Jira snapshot")


def run(event, root, environ, hooks, http=None):
    config = load_config(root / "settings.json")
    if "aggregate_admission" in config:
        raise PolicyError("Aggregate pilot boundaries are not integrated")
    policy = json.loads((root / "policy.json").read_text())
    operation = event.get("operation")
    expected = {"action", "operation", "task" if operation in {"prepare", "start"} else "run_id"}
    if operation in {"adopt-pr", "adopted-status"}:
        expected = {"action", "operation", "ticket"}
    if operation in {
        "resume",
        "recover-candidate",
        "replan",
        "recover-input",
        "recover-checked-export",
    }:
        expected.add("max_total_tokens")
    if operation == "replan":
        expected.add("task")
    if operation == "recover-candidate":
        expected.update({"candidate", "check_run"})
    if (
        event.get("action") != "mcp-pilot"
        or operation
        not in {
            "prepare",
            "start",
            "resume",
            "recover-candidate",
            "replan",
            "recover-input",
            "recover-checked-export",
            "status",
            "tick",
            "cancel",
            "drain",
            "adopt-pr",
            "adopted-status",
        }
        or set(event) != expected
        or (
            operation in {"recover-candidate", "replan", "recover-input", "recover-checked-export"}
            and config["repository"] != "pdffiller/qa-pdffiller-tests"
        )
        or config["server"] != DEV_SERVER
        or config["repository"] not in {"pdffiller/pdffiller-mcp", "pdffiller/qa-pdffiller-tests"}
        or config["repository"] != policy.get("repository", "pdffiller/pdffiller-mcp")
        or config["allowed_paths"] != policy["allowed_paths"]
        or config["execution_enabled"]
        or config["broker_enabled"]
    ):
        raise PolicyError("Unknown or unscoped manual pilot action")
    identity = hooks["cloud_identity"](environ)
    recovery_owner(config, identity)
    http = http or JsonHttp(config["server"], {"X-Api-Key": environ["PIPELINE_CONTROL_KEY"]})
    person_run(http, identity, event, recoverable=operation == "start")
    automation, _ = http.request("GET", "/api/automations/" + identity["automation_id"])
    if automation["status"] != "paused":
        raise PolicyError("Pilot automation must remain paused")
    state = Path(environ.get("ARANARIUM_STATE_DIR", "/state")) / "mcp-pilot"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    scoped = intended_execution(config)
    previous = None
    if policy.get("replan"):
        from .pilot_replan import previous_config

        previous = previous_config(scoped, policy)
    profiles = recovery_profiles(scoped, previous) if previous else None
    if operation == "start":
        from .automatic_recovery import prepare

        prepare(event, state, scoped, environ, http, hooks)
    try:
        fence, receipt = hooks["cloud_fence"](
            event, state, environ, http, recoverable=operation == "start"
        )
    except ExternalRecoveryRequired:
        hooks["reconcile_controller"](
            scoped,
            state,
            http,
            environ["PIPELINE_CONTROL_KEY"],
            profiles=profiles,
            current_identity=identity,
        )
        fence, receipt = hooks["cloud_fence"](
            event, state, environ, http, recoverable=operation == "start"
        )
    try:
        with serial_lock(state / "journal.sqlite3"):
            journal = Journal(state / "journal.sqlite3")
            try:
                journal.before_effect = WriteAhead(
                    scoped,
                    journal,
                    state / "artifacts",
                    Checkpoints(scoped, http, environ["PIPELINE_CONTROL_KEY"]),
                    identity,
                    profiles=profiles,
                ).save
                if operation in {"adopt-pr", "adopted-status"}:
                    if not policy.get("existing_prs"):
                        raise PolicyError("No existing PR observation is installed")
                    from .existing_pr import observe

                    result = observe(
                        scoped,
                        journal,
                        lambda run_id: NativeGithubApp(scoped, http, journal, run_id),
                        policy,
                        event["ticket"],
                        adopt=operation == "adopt-pr",
                    )
                    print("COLLEGIUM_MCP_PILOT_RESULT=" + json.dumps(result), flush=True)
                    return 0
                if operation in {"prepare", "start"}:
                    task = Task(**event["task"])
                    check_task(task, policy, scoped)
                    run_id = journal.admit(task, config_digest(scoped))
                    budget = policy.get("initial_token_budget")
                    if operation == "start" and budget is not None:
                        if type(budget) is not int or not config[
                            "max_total_tokens"
                        ] <= budget <= policy.get(
                            "resume_budget_limit", config["max_total_tokens"]
                        ):
                            raise PolicyError(
                                "Initial token allowance exceeds the scoped owner policy"
                            )
                        if not any(
                            e["kind"] == "manual_token_budget" for e in journal.events(run_id)
                        ):
                            journal.record(
                                run_id,
                                "manual_token_budget",
                                {
                                    "max_total_tokens": budget,
                                    "native_run": identity["run_id"],
                                    "reason": "Versioned owner-selected initial pilot budget",
                                },
                            )
                elif operation == "replan":
                    run_id = event["run_id"]
                    task = Task(**event["task"])
                    check_task(task, policy, scoped)
                else:
                    run_id = event["run_id"]
                    task = Task(**json.loads(journal.get(run_id)["task"]))
                    check_task(task, policy, scoped)
                    status(journal, run_id, scoped)
                if operation in {
                    "resume",
                    "recover-candidate",
                    "replan",
                    "recover-input",
                    "recover-checked-export",
                }:
                    budget = event["max_total_tokens"]
                    if type(budget) is not int or not config[
                        "max_total_tokens"
                    ] < budget <= policy.get("resume_budget_limit", config["max_total_tokens"]):
                        raise PolicyError("Resume token allowance exceeds the scoped owner policy")
                    journal.record(
                        run_id,
                        "manual_token_budget",
                        {
                            "max_total_tokens": budget,
                            "native_run": identity["run_id"],
                            "reason": "Owner-authorized continuation of the same pilot admission",
                        },
                    )
                if operation in {
                    "tick",
                    "start",
                    "resume",
                    "recover-candidate",
                    "replan",
                    "recover-input",
                    "recover-checked-export",
                }:
                    driver = Delivery(
                        scoped,
                        journal,
                        NativeGithubApp(scoped, http, journal, run_id),
                        http,
                        state / "artifacts",
                    )
                    if operation == "replan":
                        from .pilot_replan import replan

                        replan(driver, run_id, task, previous, policy, identity)
                    if operation == "recover-input":
                        from .input_recovery import recover as recover_input

                        recover_input(driver, run_id, policy, identity)
                    if operation == "recover-checked-export":
                        from .candidate_recovery import recover_checked

                        recover_checked(driver, run_id, policy, identity)
                    reconcile_existing(
                        scoped,
                        journal,
                        http,
                        driver.github,
                        profiles=profiles,
                        control_key=environ["PIPELINE_CONTROL_KEY"],
                        artifacts=state / "artifacts",
                    )
                    if operation == "resume":
                        driver.retry_external_checks(run_id)
                        if policy.get("validation_timeout_recovery"):
                            from .input_recovery import resume_validation

                            resume_validation(driver, run_id, policy, identity)
                        driver.retry_failed_execution(run_id)
                    if operation == "recover-candidate":
                        from .candidate_recovery import recover

                        recover(driver, run_id, event, policy, identity)
                    if operation in {
                        "start",
                        "resume",
                        "recover-candidate",
                        "replan",
                        "recover-input",
                        "recover-checked-export",
                    }:
                        from .control_plane import channel
                        from .manual_delivery import drive

                        drive(
                            driver,
                            journal,
                            run_id,
                            control=channel(
                                root / "control-plane.json",
                                scoped,
                                http,
                                environ["PIPELINE_CONTROL_KEY"],
                                identity,
                            ),
                        )
                    else:
                        driver.step(run_id)
                elif operation in {"cancel", "drain"}:
                    from .shutdown import run as shutdown

                    shutdown(journal, scoped, http, state / "artifacts", run_id, operation)
                journal.checkpoint({"kind": "tick", "run_id": run_id})
                result = status(journal, run_id, scoped)
                workers = []
                for row in journal.connection.execute(
                    "SELECT id FROM runs WHERE source_id LIKE ?", (run_id + ":%",)
                ).fetchall():
                    events = journal.events(row[0])
                    launches = [e["data"] for e in events if e["kind"] == "launched"]
                    completed = [e["data"] for e in events if e["kind"] == "worker_completed"]
                    value = (
                        Artifacts(state / "artifacts").get(completed[-1]["artifact_digest"])
                        if completed
                        else {}
                    )
                    workers.extend(
                        {
                            "job": row[0],
                            **launch,
                            "stage": value.get("stage"),
                            "accepted": bool(completed),
                            "observed_tokens": value.get("observed_tokens"),
                        }
                        for launch in launches
                    )
                result.update(
                    ticket=policy["ticket"],
                    workers=workers,
                    merged=False,
                    default_branch_publication_verified=False,
                )
                print("COLLEGIUM_MCP_PILOT_RESULT=" + json.dumps(result), flush=True)
                if operation in {
                    "start",
                    "resume",
                    "recover-candidate",
                    "replan",
                    "recover-input",
                    "recover-checked-export",
                } and result["state"] in {
                    "blocked",
                    "failed",
                }:
                    return 2
            finally:
                journal.close()
    finally:
        hooks["save_receipt"](fence, receipt)
    return 0

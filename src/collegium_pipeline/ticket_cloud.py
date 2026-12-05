import json

from .config import config_digest
from .delivery import serial_lock
from .domain import PolicyError
from .epics import task_checked
from .jira_epics import read_ticket
from .recovery import (
    Checkpoints,
    ExternalRecoveryRequired,
    WriteAhead,
    intended_execution,
    recovery_owner,
)
from .store import Journal


def paused(journal, root):
    from .shutdown import requested

    if requested(journal, root):
        return True
    controls = [e for e in journal.events(root) if e["kind"] == "manual_pause"]
    return controls[-1]["data"]["paused"] if controls else False


def resource_frontier(journal, root):
    return journal.connection.execute(
        "SELECT COALESCE(MAX(sequence),0) FROM events WHERE run_id=? AND kind IN "
        "('aggregate_admission_step','aggregate_admission_generation','aggregate_command_intent')",
        (root,),
    ).fetchone()[0]


def resource_status(journal, root):
    resources = [
        json.loads(row[0])
        for row in journal.connection.execute(
            "SELECT data FROM events WHERE run_id=? AND kind='resource_settlement' "
            "ORDER BY sequence DESC LIMIT 1",
            (root,),
        )
    ]
    frontier = resource_frontier(journal, root)
    registered = journal.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_roots'"
    ).fetchone()
    registered = (
        registered
        and journal.connection.execute(
            "SELECT 1 FROM aggregate_admission_roots WHERE root=?", (root,)
        ).fetchone()
    )
    if (frontier or registered) and (
        not resources or resources[-1].get("through_sequence") != frontier
    ):
        return {"state": "held", "reason": "accounting_frontier_changed", "root_closed": False}
    from .shutdown import requested

    if (
        registered
        and requested(journal, root)
        and (
            not resources
            or (
                resources[-1]["state"] == "ready"
                and not resources[-1].get("root_closed")
                and not resources[-1].get("unreserved")
            )
        )
    ):
        return {"state": "held", "reason": "shutdown_requires_root_close", "root_closed": False}
    return resources[-1] if resources else None


def flush_resources(workers, journal, root):
    flush = getattr(workers, "flush_resources", None)
    if not callable(flush):
        return {"state": "ready", "configured": False}
    result = flush(root)
    if result.get("configured") is False:
        return result
    record_resource_status(journal, root, result)
    return result


def record_resource_status(journal, root, result):
    state = {
        "state": result["state"],
        "reason": result.get("reason"),
        "root_closed": result.get("root_closed") is True,
        **({"unreserved": True} if result.get("unreserved") is True else {}),
        "through_sequence": resource_frontier(journal, root),
    }
    prior = [e["data"] for e in journal.events(root) if e["kind"] == "resource_settlement"]
    if not prior or prior[-1] != state:
        journal.record(root, "resource_settlement", state)
        journal.checkpoint({"kind": "tick", "run_id": root})
        if not getattr(journal, "readonly_projection", False):
            print(
                "COLLEGIUM_RESOURCE_PROGRESS=" + json.dumps({"run_id": root, **state}), flush=True
            )


def status(journal, root, config):
    run = journal.get(root)
    if run["config_digest"] != config_digest(config):
        raise PolicyError("Ticket configuration changed")
    if journal.events(root)[0]["data"].get("purpose", "delivery") != "delivery":
        raise PolicyError("Run is not a delivery ticket")
    table = journal.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='deliveries'"
    ).fetchone()
    row = (
        journal.connection.execute(
            "SELECT document FROM deliveries WHERE run_id=?", (root,)
        ).fetchone()
        if table
        else None
    )
    doc = json.loads(row[0]) if row else {}
    observations = [
        e["data"]
        for e in journal.events(root)
        if e["kind"] == "ci_observed" and e["data"]["head"] == doc.get("head")
    ]
    from .shutdown import snapshot

    control = snapshot(journal, root)
    resources = resource_status(journal, root)
    return {
        **({"resources": resources} if resources else {}),
        "shutdown": control,
        "run_id": root,
        "state": control["state"] if control else doc.get("state", "queued"),
        "paused": paused(journal, root),
        "source": run["source"],
        "source_id": run["source_id"],
        "admission_config_digest": run["config_digest"],
        **{k: doc.get(k) for k in ("head", "base", "branch", "pr", "reason")},
        "cycle": doc.get("cycle", 0),
        "tokens": doc.get("tokens", 0),
        "delivered": doc.get("delivered", False),
        "delivery_target": "reviewed_pr",
        "quality": {
            stage: {k: doc[stage].get(k) for k in ("verdict", "revision", "session_id")}
            if doc.get(stage)
            else None
            for stage in ("validation", "review")
        },
        "ci": observations[-1] if observations else None,
        "evidence_is_snapshot": True,
        "agent_started": bool(
            journal.connection.execute(
                "SELECT 1 FROM events e JOIN runs r ON e.run_id=r.id "
                "WHERE r.source_id LIKE ? AND e.kind='launched' LIMIT 1",
                (root + ":%",),
            ).fetchone()
        ),
        "automation_resumed": False,
    }


def dispatch(
    event,
    state,
    config,
    environ,
    http,
    hooks,
    *,
    profiles=None,
    jira_config=None,
    state_config_path=None,
    projection_policy=None,
    projection_write_policy=None,
):
    operation = event.get("operation")
    if "aggregate_admission" in config and operation not in {
        "projection-preview",
        "projection-apply",
        "projection-reconcile",
        "prepare",
        "import-jira",
        "start",
        "start-jira",
        "review-findings",
        "refresh-base",
        "status",
        "pause",
        "resume",
        "cancel",
        "drain",
        "preview-jira",
    }:
        raise PolicyError("Aggregate ticket action is not integrated")
    fields = {
        "prepare": {"action", "operation", "task"},
        "start": {"action", "operation", "task"},
        "review-findings": {
            "action",
            "operation",
            "run_id",
            "head",
            "check",
            "report",
            "accepted_ids",
        },
        "refresh-base": {"action", "operation", "run_id", "old_base", "head", "new_base"},
        "projection-apply": {"action", "operation", "run_id", "plan_digest"},
        "projection-reconcile": {"action", "operation", "run_id", "plan_digest"},
        "start-jira": {"action", "operation", "key"},
        "import-jira": {"action", "operation", "key"},
        "preview-jira": {"action", "operation", "key"},
        **{
            x: {"action", "operation", "run_id"}
            for x in ("status", "pause", "resume", "cancel", "drain", "projection-preview")
        },
    }
    if (
        event.get("action") != "ticket"
        or operation not in fields
        or set(event) != (fields[operation] | ({"profile"} if "profile" in event else set()))
        or (
            "profile" in event
            and event["profile"]
            not in {"working", "service-quality", "working-quality", "working-artifacts"}
        )
    ):
        raise PolicyError("Unknown ticket operation or event fields")
    if operation == "preview-jira":
        from .jira_epics import preview

        print("COLLEGIUM_TICKET_RESULT=" + json.dumps(preview(event["key"], jira_config)))
        return 0
    identity = hooks["cloud_identity"](environ)
    recovery_owner(config, identity)
    key = environ.get("PIPELINE_CONTROL_KEY")
    if not key or http is None:
        raise PolicyError("Ticket control requires the project Vault key")
    execution = intended_execution(config)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    driving = operation in {"start", "start-jira", "review-findings"}
    recoverable = driving or operation == "projection-apply"
    if recoverable:
        from .automatic_recovery import prepare

        prepare(event, state, execution, environ, http, hooks, profiles=profiles)
    fence = receipt = None
    try:
        try:
            fence, receipt = hooks["cloud_fence"](
                event, state, environ, http, recoverable=recoverable
            )
        except ExternalRecoveryRequired:
            hooks["reconcile_controller"](
                execution, state, http, key, profiles=profiles, current_identity=identity
            )
            fence, receipt = hooks["cloud_fence"](
                event, state, environ, http, recoverable=recoverable
            )
        with serial_lock(state / "journal.sqlite3"):
            journal = Journal(state / "journal.sqlite3")
            try:
                store = Checkpoints(execution, http, key)
                journal.before_effect = WriteAhead(
                    execution, journal, state / "artifacts", store, identity, profiles=profiles
                ).save
                if (
                    operation in {"projection-apply", "cancel", "drain"}
                    and "aggregate_admission" in execution
                ):
                    from scripts.aggregate.controller import prepare_cloud

                    prepare_cloud(
                        execution,
                        journal,
                        environ,
                        http,
                        identity,
                        operation,
                        key,
                        state / "artifacts",
                    )
                if operation in {"prepare", "import-jira", "start", "start-jira"}:
                    task = (
                        task_checked(event["task"])
                        if operation in {"prepare", "start"}
                        else read_ticket(event["key"], jira_config)
                    )
                    if task.repository != config["repository"] or task.source not in {
                        "text",
                        "jira",
                    }:
                        raise PolicyError("Ticket repository or source differs")
                    root = journal.admit(task, config_digest(execution))
                else:
                    root = event["run_id"]
                    status(journal, root, execution)
                    from .shutdown import requested
                    from .shutdown import run as shutdown

                    if operation == "resume" and requested(journal, root):
                        raise PolicyError(
                            "A cancelled/drained ticket cannot resume; admit new work explicitly"
                        )
                    if operation in {"cancel", "drain"}:
                        from .decision_handoff import person_run

                        person_run(http, identity, event)
                        from .shutdown import record_request

                        record_request(journal, root, operation, identity, event)
                        shutdown(
                            journal,
                            execution,
                            http,
                            state / "artifacts",
                            root,
                            operation,
                            profiles=profiles,
                        )
                        if "aggregate_admission" in execution:
                            from .artifacts import Artifacts
                            from .delivery_workers import NativeJobs

                            pool = NativeJobs(
                                execution, journal, http, Artifacts(state / "artifacts")
                            )
                            journal.aggregate_native_controller.initialize(pool)
                            flush_resources(pool, journal, root)
                    if operation in {"pause", "resume"}:
                        journal.record(root, "manual_pause", {"paused": operation == "pause"})
                if driving or operation == "refresh-base":
                    from .control_plane import channel
                    from .credentials import DEV_SERVER
                    from .decision_handoff import person_run
                    from .delivery import Delivery
                    from .manual_delivery import drive
                    from .native_broker import NativeGithubApp
                    from .recovery import reconcile_existing

                    person_run(http, identity, event, recoverable=True)
                    automation, _ = http.request(
                        "GET", "/api/automations/" + identity["automation_id"]
                    )
                    if config["server"] != DEV_SERVER or automation["status"] != "paused":
                        raise PolicyError("Manual start requires its paused DEV automation")
                    github = NativeGithubApp(execution, http, journal, root)
                    aggregate = None
                    if "aggregate_admission" in execution:
                        from scripts.aggregate.controller import prepare_cloud

                        aggregate = prepare_cloud(
                            execution,
                            journal,
                            environ,
                            http,
                            identity,
                            operation,
                            key,
                            state / "artifacts",
                        )
                    reconcile_existing(
                        execution,
                        journal,
                        http,
                        github,
                        profiles=profiles,
                        control_key=key,
                        artifacts=state / "artifacts",
                    )
                    driver = Delivery(execution, journal, github, http, state / "artifacts")
                    if aggregate is not None:
                        aggregate.initialize(driver.workers)
                    if operation == "refresh-base":
                        from .base_refresh import refresh

                        refresh(
                            driver,
                            root,
                            {k: event[k] for k in ("old_base", "head", "new_base")},
                            identity,
                        )
                    elif operation == "review-findings":
                        from .external_review import accept

                        accept(
                            driver,
                            root,
                            head=event["head"],
                            check=event["check"],
                            report=event["report"],
                            accepted_ids=event["accepted_ids"],
                        )
                    if driving:
                        drive(
                            driver,
                            journal,
                            root,
                            profiles=profiles,
                            control=channel(state_config_path, execution, http, key, identity)
                            if state_config_path
                            else None,
                        )
                if operation not in {
                    "status",
                    "projection-preview",
                    "projection-apply",
                    "projection-reconcile",
                }:
                    journal.checkpoint({"kind": "tick", "run_id": root})
                result = status(journal, root, execution)
                if operation == "projection-preview":
                    from .jira_projection import read_preview

                    task = task_checked(json.loads(journal.get(root)["task"]))
                    if task.source != "jira":
                        projection = {"status": "not_applicable", "writes": False}
                    elif projection_policy is None:
                        projection = {"status": "needs_configuration", "writes": False}
                    else:
                        mapped_cloud = (jira_config or config).get("epic", {}).get("jira") or {}
                        if projection_policy.get("cloud_id") != mapped_cloud.get("cloud_id"):
                            raise PolicyError(
                                "Projection cloud differs from the Jira intake mapping"
                            )
                        from lap_mcp import connection

                        projection = read_preview(
                            task, result, projection_policy, connection("atlassian-rovo")
                        )
                    if projection.get("schema_version") == "jira-projection-preview/v1":
                        from .domain import digest

                        projection["plan_digest"] = digest(projection)
                    result["jira_projection"] = projection
                if operation in {"projection-apply", "projection-reconcile"}:
                    from .decision_handoff import person_run
                    from .domain import digest
                    from .jira_projection_apply import apply, intents, reconcile, terminal_target

                    person_run(http, identity, event, recoverable=operation == "projection-apply")
                    automation, _ = http.request(
                        "GET", "/api/automations/" + identity["automation_id"]
                    )
                    from .credentials import DEV_SERVER

                    if (
                        config["server"] != DEV_SERVER
                        or automation["status"] != "paused"
                        or automation.get("project_id") != config["project_id"]
                    ):
                        raise PolicyError("Projection control requires its paused DEV automation")
                    from lap_mcp import connection

                    connector = connection("atlassian-rovo")
                    if operation == "projection-reconcile":
                        actions = [
                            op
                            for op in intents(journal, root)
                            if digest(op["plan"]) == event["plan_digest"]
                        ]
                        if len(actions) != 1:
                            raise PolicyError("Reconcile needs one recorded Jira projection action")
                        result["jira_projection"] = reconcile(
                            journal, actions[0], connector, config=execution, http=http
                        )
                    else:
                        mapped_cloud = (jira_config or config).get("epic", {}).get("jira") or {}
                        if not projection_policy or projection_policy.get(
                            "cloud_id"
                        ) != mapped_cloud.get("cloud_id"):
                            raise PolicyError(
                                "Configure projection against its original Jira intake cloud"
                            )
                        from .domain import AdmissionHeld

                        try:
                            result["jira_projection"] = apply(
                                journal,
                                result,
                                projection_policy,
                                projection_write_policy,
                                event["plan_digest"],
                                connector,
                                verify_target=lambda: terminal_target(
                                    journal, result, execution, http
                                ),
                            )
                        except AdmissionHeld as exc:
                            result["jira_projection"] = {
                                "kind": "jira_projection",
                                "status": "held",
                                "reason": str(exc),
                                "plan_digest": event["plan_digest"],
                            }
                    if operation == "projection-apply":
                        journal.checkpoint({"kind": "tick", "run_id": root})
                print("COLLEGIUM_TICKET_RESULT=" + json.dumps(result))
                if result.get("jira_projection", {}).get("status") == "held" or (
                    operation in {"cancel", "drain"}
                    and (
                        result["state"] in {"cancelling", "draining"}
                        or (result.get("resources") or {}).get("state") in {"held", "denied"}
                    )
                ):
                    return 2
                if driving and result["state"] in {
                    "blocked",
                    "failed",
                }:
                    return 2
            finally:
                journal.close()
    finally:
        if receipt is not None:
            hooks["save_receipt"](fence, receipt)
        else:
            path = (
                state
                / "no-dispatch"
                / (identity["run_id"] + "-" + identity["attempt_id"] + ".json")
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            hooks["save_receipt"](path, identity)
    return 0

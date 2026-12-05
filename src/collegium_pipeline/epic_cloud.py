import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

from .config import config_digest
from .delivery import serial_lock
from .domain import PolicyError
from .epics import Epics, graph_checked
from .jira_epics import read_graph
from .native_broker import NativeGithubApp
from .recovery import (
    Checkpoints,
    ExternalRecoveryRequired,
    WriteAhead,
    intended_execution,
    reconcile_existing,
    recovery_owner,
)
from .store import Journal

AGGREGATE_OPERATIONS = {
    "preflight",
    "export-preview",
    "export-jira",
    "prepare",
    "start",
    "import-jira",
    "start-jira",
    "status",
    "pause",
    "resume",
    "cancel",
    "drain",
    "tick",
}


def summary(result):
    value = {
        k: v
        for k, v in result.items()
        if k not in {"graph", "validation", "review", "target_revision"}
    } | {"dependencies": {n["key"]: n["depends_on"] for n in result["graph"]["tickets"]}}
    if "target_revision" in result:
        revision = result["target_revision"]["body"]
        value["target_revision"] = {
            "action_id": revision["action_id"],
            "head": revision["result"]["sha"],
            "base": result["base"],
            "previous_head": revision["previous"]["integration_head"],
            "admission_target": revision["admission"]["target_head"],
        }
    return value


def completion_exit_code(result, *, driving):
    return (
        2
        if driving
        and (
            result["state"]
            in {
                "blocked",
                "failed",
                "blocked_children",
                "waiting_final_target_refresh",
                "cancelling",
                "draining",
            }
            or (result.get("resources") or {}).get("state") in {"held", "denied"}
        )
        else 0
    )


def read_status(state, config, root):
    path = state / "journal.sqlite3"
    row = None
    resources = None
    if path.is_file():
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='epics'").fetchone():
                row = db.execute(
                    "SELECT epics.document FROM epics JOIN runs ON runs.id=epics.run_id "
                    "WHERE runs.id=? AND runs.config_digest=?",
                    (root, config_digest(config)),
                ).fetchone()
                if row is not None:
                    from .epic_drive import resource_summary

                    resources = resource_summary(
                        SimpleNamespace(connection=db), root, json.loads(row[0])
                    )
    if row is None:
        raise PolicyError("Epic missing or its configuration changed")
    return {"run_id": root, **json.loads(row[0]), **({"resources": resources} if resources else {})}


def launch_evidence(journal, after):
    confirmed = []
    uncertain = {}
    rows = journal.connection.execute(
        "SELECT sequence, run_id, kind, data FROM events WHERE sequence>? "
        "AND kind IN ('effect_attempt', 'effect_not_started', 'session_created', 'launched') "
        "ORDER BY sequence",
        (after,),
    )
    for sequence, run_id, kind, raw in rows:
        data = json.loads(raw)
        if kind in {"effect_attempt", "effect_not_started"}:
            operation = data["operation"]
            effect = operation["kind"]
            if effect not in {"session_create", "prompt"}:
                continue
            key = (run_id, operation["intent"], effect)
            if kind == "effect_attempt":
                uncertain[key] = {
                    "run_id": run_id,
                    "intent": operation["intent"],
                    "effect": effect,
                    "sequence": sequence,
                }
            else:
                uncertain.pop(key, None)
        elif kind == "session_created":
            uncertain.pop((run_id, data["intent"], "session_create"), None)
        elif kind == "launched":
            confirmed.append({"run_id": run_id, "sequence": sequence, **data})
            uncertain.pop((run_id, data["intent"], "session_create"), None)
            uncertain.pop((run_id, data["intent"], "prompt"), None)
    return {
        "agent_started": bool(confirmed),
        "confirmed_launches": confirmed,
        "uncertain_launches": list(uncertain.values()),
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
    decision_owner=None,
    export_policy=None,
    final_policy=None,
    state_config_path=None,
    template_catalog=None,
    target_registry=None,
):
    if "aggregate_admission" in config and event.get("operation") not in AGGREGATE_OPERATIONS:
        raise PolicyError("Aggregate epic action is not integrated")
    guard = {}
    try:
        return _dispatch(
            event,
            state,
            config,
            environ,
            http,
            hooks,
            guard,
            profiles,
            decision_owner,
            export_policy,
            final_policy,
            state_config_path,
            template_catalog,
            target_registry,
        )
    finally:
        if not guard.get("fenced") and event.get("operation") not in {
            "status",
            "preflight",
            "preview-jira",
            "catalog-jira",
        }:
            try:
                identity = hooks["cloud_identity"](environ)
            except PolicyError:
                identity = None
            if identity:
                path = (
                    state
                    / "no-dispatch"
                    / (identity["run_id"] + "-" + identity["attempt_id"] + ".json")
                )
                path.parent.mkdir(parents=True, exist_ok=True)
                hooks["save_receipt"](path, identity)


def _dispatch(
    event,
    state,
    config,
    environ,
    http,
    hooks,
    guard,
    profiles,
    decision_owner=None,
    export_policy=None,
    final_policy=None,
    state_config_path=None,
    template_catalog=None,
    target_registry=None,
):
    operation = event.get("operation")
    templated = event.get("profile") == "epic-template"
    if templated:
        if template_catalog is None or profiles is None:
            raise PolicyError("Epic template is not installed with its trusted Registry")
        if operation not in {
            "preflight",
            "prepare",
            "start",
            "start-jira",
            "import-jira",
            "import-decision",
            "status",
            "tick",
            "pause",
            "resume",
            "cancel",
            "drain",
            "final-pr",
            "preview-final-target",
            "refresh-final-target",
        }:
            raise PolicyError("This template intake requires explicit canonical source wiring")
        config = template_catalog.preflight_profile()
    elif template_catalog is not None:
        raise PolicyError("Template routing cannot change a literal delivery profile")
    if operation in {"preview-final-target", "refresh-final-target"} and (
        not templated or target_registry is None
    ):
        raise PolicyError("Target refresh requires its separately installed template capability")
    fields = {
        "preflight": {"action", "operation"},
        "catalog-jira": {"action", "operation"},
        "prepare": {"action", "operation", "graph"},
        "start": {"action", "operation", "graph"},
        "start-jira": {"action", "operation", "key"},
        "import-jira": {"action", "operation", "key"},
        "reconcile-jira": {"action", "operation", "run_id", "profile", "plan_digest", "denied_run"},
        "final-pr": {"action", "operation", "run_id", "profile"},
        "export-preview": {"action", "operation", "run_id", "profile"},
        "export-jira": {"action", "operation", "run_id", "profile", "plan_digest"},
        "import-decision": {"action", "operation", "decision", "profile"},
        "preview-jira": {"action", "operation", "key"},
        "status": {"action", "operation", "run_id"},
        "tick": {"action", "operation", "run_id", "live"},
        "cancel": {"action", "operation", "run_id"},
        "drain": {"action", "operation", "run_id"},
        "pause": {"action", "operation", "run_id"},
        "resume": {"action", "operation", "run_id"},
        "preview-final-target": {"action", "operation", "run_id"},
        "refresh-final-target": {
            "action",
            "operation",
            "run_id",
            "hold_digest",
            "source_head",
            "target_head",
        },
    }
    if (
        operation not in fields
        or set(event) != (fields[operation] | ({"profile"} if "profile" in event else set()))
        or (
            "profile" in event
            and event["profile"]
            not in {"working", "epic-integration", "epic-execution", "epic-native", "epic-template"}
        )
    ):
        raise PolicyError("Unknown epic operation or event fields")
    driving = event.get("profile") in {
        "epic-execution",
        "epic-native",
        "epic-template",
    } and operation in {
        "start",
        "start-jira",
        "resume",
        "refresh-final-target",
    }
    if operation in {"start", "start-jira"} and not driving:
        raise PolicyError("Long epic start requires its installed execution profile")
    if driving:
        from .credentials import DEV_SERVER
        from .decision_handoff import person_run

        identity = hooks["cloud_identity"](environ)
        person_run(http, identity, event, recoverable=True)
        automation, _ = http.request("GET", "/api/automations/" + identity["automation_id"])
        if (
            config["server"] != DEV_SERVER
            or automation.get("status") != "paused"
            or automation.get("project_id") != config["project_id"]
            or not config.get("epic_execution")
        ):
            raise PolicyError("Manual epic start requires its paused DEV execution profile")
    if operation == "catalog-jira":
        from lap_mcp import connection

        from .jira_epics import result_object

        jira = config["epic"]["jira"]
        if not jira:
            raise PolicyError("Configure Jira mapping first")
        page = result_object(
            connection("atlassian-rovo").call(
                "searchJiraIssuesUsingJql",
                cloudId=jira["cloud_id"],
                jql=(
                    f"issuetype = {jira['epic_type_id']} "
                    "AND statusCategory = Done ORDER BY updated DESC"
                ),
                fields=["summary", "issuetype"],
                maxResults=3,
                view="full",
                responseContentFormat="html",
            )
        )
        print(
            "COLLEGIUM_EPIC_RESULT="
            + json.dumps({"read_only_catalog": page, "admitted": False, "agent_started": False})
        )
        return 0
    if operation == "preview-jira":
        from .jira_epics import preview

        print("COLLEGIUM_EPIC_RESULT=" + json.dumps(preview(event["key"], config, epic=True)))
        return 0
    if operation == "preflight":
        jira = config["epic"]["jira"]
        if jira is not None:
            from lap_mcp import connection

            from .jira_epics import result_object
            from .native_broker import ScriptTransport

            response = result_object(
                connection("atlassian-rovo").call(
                    "searchJiraIssuesUsingJql",
                    cloudId=jira["cloud_id"],
                    jql="issuetype = " + jira["epic_type_id"],
                    fields=["issuetype"],
                    maxResults=1,
                    view="full",
                    responseContentFormat="html",
                )
            )
            rows = response.get("issues")
            if isinstance(rows, dict):
                rows = rows.get("nodes")
            if (
                not isinstance(rows, list)
                or len(rows) > 1
                or not all(isinstance(row, dict) for row in rows)
            ):
                raise PolicyError("Configured Jira reader returned no bounded issue page")
            if http is None:
                raise PolicyError("Working broker preflight requires the controller Vault key")
            ScriptTransport(config, http, None, None).scope()
        route = {}
        if config.get("epic_delivery"):
            from .epic_profile import verify_scopes

            route = verify_scopes(config, http)
            if templated:
                route.update(
                    integration_branch="collegium-integration/{canonical root UUID}",
                    template_digest=template_catalog.current.digest,
                    reference_check="canonical root admission before worker dispatch",
                )
        if "aggregate_admission" in config:
            from scripts.aggregate.bindings import preflight

            route["aggregate_admission"] = preflight(config, environ, http)
        print(
            "COLLEGIUM_EPIC_PREFLIGHT="
            + json.dumps(
                {
                    "epic_scheduler_packaged": True,
                    "jira_connection_read_verified": jira is not None,
                    "jira_site_configured": config["epic"]["jira"] is not None,
                    "jira_mapping": jira,
                    "working_broker_scope_verified": jira is not None or bool(route),
                    "allowed_paths": config["allowed_paths"],
                    "strategy": config.get("epic_delivery", {}).get("strategy", "direct_to_base"),
                    "scheduling": config["scheduling"],
                    "execution_enabled": config["execution_enabled"],
                    "broker_enabled": config["broker_enabled"],
                    "agent_started": False,
                    "pilot_selected": False,
                    **route,
                }
            )
        )
        return 0
    if operation == "tick" and (
        event["live"] is not True or not config["execution_enabled"] or not config["broker_enabled"]
    ):
        raise PolicyError("Epic execution is disabled; explicit live and enabled policy required")
    # Pin intended execution independently of the emergency enable switches.
    # Only the tick gate above grants dispatch; paused preparation grants no writes.
    execution = intended_execution(config)
    # Read-only status does not dispatch, reconcile, or acquire capacity.
    if operation == "status":
        if templated:
            execution = template_catalog.read_profile(state, profiles, event["run_id"])
        print(
            "COLLEGIUM_EPIC_RESULT="
            + json.dumps(summary(read_status(state, execution, event["run_id"])))
        )
        return 0
    identity = hooks["cloud_identity"](environ)
    recovery_owner(config, identity)
    key = environ.get("PIPELINE_CONTROL_KEY")
    if not key or http is None:
        raise PolicyError("Epic persistence requires the controller Vault key")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    recovery_config = template_catalog.recovery_profile() if templated else execution
    if driving:
        from .automatic_recovery import prepare

        prepare(event, state, recovery_config, environ, http, hooks, profiles=profiles)
    try:
        receipt_path, receipt = hooks["cloud_fence"](
            event, state, environ, http, **({"recoverable": True} if driving else {})
        )
    except ExternalRecoveryRequired:
        hooks["reconcile_controller"](
            recovery_config, state, http, key, profiles=profiles, current_identity=identity
        )
        receipt_path, receipt = hooks["cloud_fence"](
            event, state, environ, http, **({"recoverable": True} if driving else {})
        )
    guard["fenced"] = True
    try:
        with serial_lock(state / "journal.sqlite3"):
            journal = Journal(state / "journal.sqlite3")
            after = None
            try:

                def factory(selected):
                    from .target_repo_registry import for_config

                    return Epics(
                        selected,
                        journal,
                        lambda root: NativeGithubApp(selected, http, journal, root),
                        http,
                        state / "artifacts",
                        final_policy=final_policy,
                        native_identity=identity,
                        control_key=key,
                        target_registry=for_config(selected, target_registry, event),
                    )

                admitted = None
                long_control = None
                if templated and operation in {"prepare", "start", "import-jira", "start-jira"}:
                    after = journal.connection.execute(
                        "SELECT COALESCE(MAX(sequence),0) FROM events"
                    ).fetchone()[0]
                    from .epic_templates import VALIDATION_ROOT

                    if operation in {"start-jira", "import-jira"}:
                        from .jira_epics import read_graph_binding

                        selected = template_catalog.jira_template(journal, profiles, event["key"])
                        supplied, intake = read_graph_binding(
                            event["key"], selected.profile(VALIDATION_ROOT)
                        )
                        template_catalog.jira_template(
                            journal, profiles, event["key"], intake=intake
                        )
                        verified, existing_profile = template_catalog.selected(
                            journal, profiles, graph=supplied
                        )
                        if existing_profile is not None and verified.digest != selected.digest:
                            raise PolicyError(
                                "Jira intake does not match the retained template mapping"
                            )
                    else:
                        selected, _ = template_catalog.selected(
                            journal, profiles, graph=event["graph"]
                        )
                        supplied = graph_checked(event["graph"], selected.profile(VALIDATION_ROOT))
                        from .epic_namespace import snapshot_task

                        if any(
                            not snapshot_task(task)
                            for task in [
                                supplied["epic"],
                                *[node["task"] for node in supplied["tickets"]],
                            ]
                        ):
                            raise PolicyError(
                                "Snapshot template tasks require text sources; "
                                "canonical Jira intake and decision intake are separate"
                            )
                        intake = {"source": "snapshot"}
                    engine, admitted = selected.admit(journal, supplied, factory, intake=intake)
                    execution = engine.config
                    config = selected.profile(admitted["run_id"])
                elif templated and operation == "import-decision":
                    if not decision_owner:
                        raise PolicyError(
                            "Template decision import needs its installed investigation owner"
                        )
                    from .template_decision import import_graph as import_template

                    after = journal.connection.execute(
                        "SELECT COALESCE(MAX(sequence),0) FROM events"
                    ).fetchone()[0]
                    engine, admitted = import_template(
                        template_catalog,
                        profiles,
                        journal,
                        factory,
                        event["decision"],
                        http,
                        identity,
                        event,
                        key,
                        decision_owner,
                    )
                    execution = engine.config
                    selected, _ = template_catalog.selected(
                        journal, profiles, root=admitted["run_id"]
                    )
                    config = selected.profile(admitted["run_id"])
                elif templated:
                    selected, execution = template_catalog.selected(
                        journal, profiles, root=event["run_id"]
                    )
                    config = selected.profile(event["run_id"])
                    engine = factory(execution)
                else:
                    engine = factory(execution)
                store = Checkpoints(execution, http, key)
                journal.before_effect = WriteAhead(
                    execution, journal, state / "artifacts", store, identity, profiles=profiles
                ).save
                if "aggregate_admission" in execution:
                    if operation not in AGGREGATE_OPERATIONS:
                        raise PolicyError("Aggregate epic action is not integrated")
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
                    engine.worker_initializer = aggregate.initialize
                if operation == "preview-final-target":
                    from .decision_handoff import person_run

                    person_run(http, identity, event)
                    result = target_registry.preview(engine, event["run_id"])
                    print("COLLEGIUM_EPIC_RESULT=" + json.dumps(result))
                    return 0
                if operation in {"cancel", "drain"}:
                    from .decision_handoff import person_run
                    from .shutdown import run as shutdown

                    person_run(http, identity, event)
                    root = event["run_id"]
                    from .shutdown import record_request

                    record_request(journal, root, operation, identity, event)
                    shutdown(
                        journal,
                        execution,
                        http,
                        state / "artifacts",
                        root,
                        operation,
                        engine=engine,
                        profiles=profiles,
                    )
                    if "aggregate_admission" in execution:
                        from .epic_drive import flush_resource_step

                        flush_resource_step(engine, root)
                    from .epic_drive import result as epic_result

                    result = epic_result(engine, root)
                    print("COLLEGIUM_EPIC_RESULT=" + json.dumps(summary(result)))
                    return completion_exit_code(result, driving=True)
                if operation == "final-pr":
                    from .decision_handoff import person_run
                    from .epic_final_pr import publish

                    policy = final_policy
                    if config.get("epic_delivery"):
                        from .epic_profile import publication_policy

                        policy = publication_policy(
                            execution,
                            event["run_id"],
                            engine.load(event["run_id"]),
                            journal=journal,
                            control_key=key,
                        )
                    if not policy or event.get("profile") not in {
                        "working",
                        "epic-integration",
                        "epic-native",
                        "epic-template",
                    }:
                        raise PolicyError("Final PR requires its installed working policy")
                    person_run(http, identity, event)
                    result = publish(engine, event["run_id"], policy)
                    journal.checkpoint({"kind": "tick", "run_id": event["run_id"]})
                    print("COLLEGIUM_EPIC_RESULT=" + json.dumps(summary(result)))
                    return (
                        2
                        if result["state"]
                        in {
                            "waiting_final_target_refresh",
                            "closing_integration_probe",
                            "waiting_integration_probe",
                        }
                        else 0
                    )
                if operation in {"export-preview", "export-jira", "reconcile-jira"}:
                    from .jira_export import dispatch

                    return dispatch(engine, event, export_policy, journal, http, identity)
                if operation == "import-decision" and templated:
                    result = admitted
                elif operation == "import-decision":
                    from .decision_handoff import import_graph

                    if event.get("profile") != "working" or not decision_owner:
                        raise PolicyError("Approved graph requires its installed working lane")
                    after = journal.connection.execute(
                        "SELECT COALESCE(MAX(sequence),0) FROM events"
                    ).fetchone()[0]
                    result = import_graph(
                        engine,
                        event["decision"],
                        config,
                        http,
                        identity,
                        event,
                        key,
                        decision_owner,
                    )
                elif operation in {"prepare", "import-jira", "start", "start-jira"}:
                    graph = (
                        admitted["graph"]
                        if admitted is not None
                        else (
                            event["graph"]
                            if operation in {"prepare", "start"}
                            else read_graph(event["key"], config)
                        )
                    )
                    after = journal.connection.execute(
                        "SELECT COALESCE(MAX(sequence),0) FROM events"
                    ).fetchone()[0]
                    result = admitted if admitted is not None else engine.admit(graph)
                elif operation == "refresh-final-target":
                    target_registry.authorize(engine, event["run_id"], event)
                    from .control_plane import channel
                    from .epic_drive import snapshot

                    if state_config_path is None:
                        raise PolicyError("Target refresh requires its independent control channel")
                    long_control = channel(state_config_path, execution, http, key, identity)
                    if long_control is None:
                        raise PolicyError("Target refresh requires its installed control binding")
                    long_control.scope()
                    long_control.snapshotter = lambda: snapshot(engine, event["run_id"])
                    mode = long_control.exchange(journal, event["run_id"])
                    if mode in {"cancel", "drain"}:
                        from .shutdown import run as shutdown

                        target_stop = {
                            "event": event,
                            "identity": identity,
                            "mode": mode,
                            "control": dict(long_control.binding),
                        }

                        after = journal.connection.execute(
                            "SELECT COALESCE(MAX(sequence),0) FROM events"
                        ).fetchone()[0]
                        shutdown(
                            journal,
                            execution,
                            http,
                            state / "artifacts",
                            event["run_id"],
                            mode,
                            engine=engine,
                            profiles=profiles,
                            target_stop=target_stop,
                        )
                        result = {"run_id": event["run_id"], **engine.load(event["run_id"])}
                    else:
                        scratch = NativeGithubApp(execution, http, journal, event["run_id"])
                        reconcile_existing(
                            execution,
                            journal,
                            http,
                            scratch,
                            profiles=profiles,
                            control_key=key,
                            artifacts=state / "artifacts",
                        )
                        after = journal.connection.execute(
                            "SELECT COALESCE(MAX(sequence),0) FROM events"
                        ).fetchone()[0]
                        result = target_registry.refresh(engine, event["run_id"], event)
                elif operation == "pause":
                    # An adopted journal can always stop new epic work. Unknown worker
                    # and broker effects stay recorded for recovery before execution resumes.
                    after = journal.connection.execute(
                        "SELECT COALESCE(MAX(sequence),0) FROM events"
                    ).fetchone()[0]
                    result = engine.pause(event["run_id"], True)
                else:
                    root = event["run_id"]
                    doc = engine.load(root)
                    if config["epic"]["jira"]:
                        source = doc["graph"]["epic"]
                        if source["source"] == "jira":
                            # Match the configured epic's immutable ID without trusting its text.
                            graph = read_graph(source["source_id"], config)
                            if graph != doc["graph"]:
                                raise PolicyError(
                                    "Jira acceptance/dependencies changed; pause and replan"
                                )
                    scratch = NativeGithubApp(execution, http, journal, root)
                    reconcile_existing(
                        execution,
                        journal,
                        http,
                        scratch,
                        profiles=profiles,
                        control_key=key,
                        artifacts=state / "artifacts",
                    )
                    after = journal.connection.execute(
                        "SELECT COALESCE(MAX(sequence),0) FROM events"
                    ).fetchone()[0]
                    journal.checkpoint({"kind": "tick", "run_id": root})
                    result = engine.step(root) if operation == "tick" else engine.pause(root, False)
                if templated and admitted is not None:
                    journal.checkpoint({"kind": "tick", "run_id": result["run_id"]})
                if driving:
                    from .control_plane import channel
                    from .epic_drive import drive

                    result = drive(
                        engine,
                        result["run_id"],
                        native_run=identity["run_id"],
                        profiles=profiles,
                        control=long_control
                        or (
                            channel(state_config_path, execution, http, key, identity)
                            if state_config_path
                            else None
                        ),
                    )
                # Admission/pauses are durable too, even though they dispatch nothing.
                journal.checkpoint({"kind": "tick", "run_id": result["run_id"]})
                print(
                    "COLLEGIUM_EPIC_RESULT="
                    + json.dumps(
                        {
                            **summary(result),
                            "admission_config_digest": config_digest(execution),
                            "authorization_config_digest": config_digest(config),
                            "controller_host": "Collegium installed bundle",
                            **launch_evidence(journal, after),
                        }
                    )
                )
                return completion_exit_code(result, driving=driving)
            except Exception as exc:
                if after is not None:
                    evidence = launch_evidence(journal, after)
                    if evidence["confirmed_launches"] or evidence["uncertain_launches"]:
                        print("COLLEGIUM_EPIC_LAUNCH=" + json.dumps(evidence))
                if driving:
                    from .automatic_recovery import temporary_failure

                    if temporary_failure(exc):
                        print(
                            "COLLEGIUM_AUTOMATIC_RETRY=retaining epic run and effects", flush=True
                        )
                        return 75
                raise
            finally:
                journal.close()
    finally:
        hooks["save_receipt"](receipt_path, receipt)

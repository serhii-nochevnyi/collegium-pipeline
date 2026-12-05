import json
import re
import time

from .config import config_digest
from .delivery import serial_lock
from .domain import PolicyError
from .investigation_sources import GitSources
from .investigation_workers import InvestigationJobs
from .investigations import Investigations
from .native_broker import NativeGithubApp
from .platform import agent_digest
from .recovery import (
    Checkpoints,
    ExternalRecoveryRequired,
    WriteAhead,
    intended_execution,
    reconcile_existing,
    recovery_owner,
)
from .store import CheckpointError, Journal
from .transport import RemoteError

RECOVERY_SERVICE = "investigate-mcp-recovery-service-v1"


class LostResearchReply:
    def __init__(self, http, root):
        self.http, self.root, self.accepted = http, root, []
        self.origin, self.headers = getattr(http, "origin", None), getattr(http, "headers", None)

    def request(self, method, path, payload=None, **kwargs):
        response = self.http.request(method, path, payload, **kwargs)
        match = re.fullmatch(r"/session/([^/]+)/prompt_async", path)
        if method == "POST" and match:
            result, _ = response
            if not isinstance(result.get("turn_id"), str) or not result["turn_id"]:
                raise RemoteError("Diagnostic prompt reply omitted identity", unknown_outcome=True)
            self.accepted.append({"session_id": match[1], "turn_id": result["turn_id"]})
            if len(self.accepted) == 2:
                print(
                    "COLLEGIUM_INVESTIGATION_RECOVERY_CUT="
                    + json.dumps({"run_id": self.root, "workers": self.accepted}),
                    flush=True,
                )
                time.sleep(120)
                raise RemoteError("Diagnostic prompt acknowledgment withheld", unknown_outcome=True)
        return response


def recovery_service_checked(engine, root):
    doc = engine.load(root)
    task = doc["intake"]["task"]
    started = engine.journal.connection.execute(
        "SELECT 1 FROM runs WHERE source_id LIKE ? LIMIT 1",
        (root + ":investigation:researching:%",),
    ).fetchone()
    if (
        task["source"] != "text"
        or task["source_id"] not in {RECOVERY_SERVICE, "investigate-mcp-recovery-service-v2"}
        or doc["state"] != "researching"
        or not doc["assessment"]
        or doc["research"]
        or doc["paused"]
        or started
    ):
        raise PolicyError("Recovery cut requires the untouched service research stage")


def checkpoint_service_checked(engine, root):
    doc = engine.load(root)
    if (
        doc["state"] != "ready_for_decision"
        or doc["intake"]["task"]["source_id"] != ("investigate-mcp-recovery-service-v2")
        or any(e["kind"] == "checkpoint_cut_started" for e in engine.journal.events(root))
    ):
        raise PolicyError("Checkpoint cut requires the uncut completed fixed service")
    return doc


def preflight(config, http, sources):
    if config["broker_enabled"] or config["execution_enabled"]:
        raise PolicyError("Installed investigation authority must stay disabled at rest")
    import tempfile

    from .artifacts import Artifacts

    with tempfile.TemporaryDirectory() as directory:
        journal = Journal(directory + "/journal.sqlite3")
        try:
            jobs = InvestigationJobs(config, journal, http, Artifacts(directory + "/artifacts"))
            from .investigation_policy import variants

            for selection in variants():
                binding = jobs.binding(selection)
                row, _ = http.request("GET", "/api/agents/" + binding.agent_id)
                if agent_digest(row) != binding.approved_agent_digest:
                    raise PolicyError("Investigation worker binding drifted")
                if (
                    row.get("model_connection_id") != config["model_connection_id"]
                    or row.get("model") != selection.model
                    or row.get("config", {}).get("effort") != selection.effort
                    or row.get("harness") != "claude-code"
                ):
                    raise PolicyError("Investigation private model/effort configuration differs")
                grants = row.get("config", {}).get("repositories", [])
                if grants != [
                    {
                        "type": "github_repository",
                        "url": "https://github.com/" + config["repository"],
                        "connection": config["github_connection_id"],
                        "access": "read",
                    }
                ]:
                    raise PolicyError(
                        "Investigation workers require the exact read-only repository grant"
                    )
            return {
                **sources.metadata(),
                "worker_bindings_verified": len(variants()),
                "agent_started": False,
                "runtime_effort_verified": False,
                "automation_resumed": False,
                "publication_allowed": False,
            }
        finally:
            journal.close()


def dispatch(
    event,
    state,
    config,
    environ,
    http,
    hooks,
    *,
    sources=None,
    mcp_catalog=None,
    mcp_connect=None,
    delivery_config=None,
):
    if "aggregate_admission" in config:
        from scripts.aggregate.controller import settings_checked

        settings_checked(config)
    fields = {
        "preflight": {"action", "operation"},
        "prepare": {"action", "operation", "intake"},
        "status": {"action", "operation", "run_id"},
        "tick": {"action", "operation", "run_id", "live"},
        "recovery-hold": {"action", "operation", "run_id", "live"},
        "checkpoint-hold": {"action", "operation", "run_id", "live"},
        "pause": {"action", "operation", "run_id"},
        "resume": {"action", "operation", "run_id"},
        "repair": {"action", "operation", "run_id"},
        "mcp-preflight": {"action", "operation"},
        "evidence": {"action", "operation", "run_id", "source_id"},
        "decision-preview": {"action", "operation", "run_id"},
        "approve-decision": {"action", "operation", "run_id", "decision"},
    }
    operation = event.get("operation")
    if (
        event.get("action") != "investigate"
        or operation not in fields
        or set(event) != fields[operation]
    ):
        raise PolicyError("Unknown investigation operation or event fields")
    if config["broker_enabled"] or config["execution_enabled"]:
        raise PolicyError("Investigation requires disabled installed authority")
    if operation in {"tick", "recovery-hold", "checkpoint-hold"} and event["live"] is not True:
        raise PolicyError("Paid investigation dispatch requires explicit live=true")
    if operation == "recovery-hold" and "aggregate_admission" in config:
        raise PolicyError(
            "Aggregate investigation uses normal tick; legacy reply-cut is unsupported"
        )
    identity = hooks["cloud_identity"](environ)
    recovery_owner(config, identity)
    key = environ.get("PIPELINE_CONTROL_KEY")
    if not key or http is None:
        raise PolicyError("Investigation requires its project Vault control key")
    sources = sources or GitSources(config)
    from .artifacts import Artifacts
    from .investigation_mcp import McpSources, requests_checked

    if operation == "mcp-preflight":
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            reader = McpSources(
                config,
                mcp_catalog,
                http,
                environ,
                identity,
                Artifacts(directory),
                connect=mcp_connect,
            )
            result = reader.scope()
            for name in mcp_catalog["sources"]:
                reader.connection(name)
            print(
                "COLLEGIUM_INVESTIGATION_PREFLIGHT="
                + json.dumps(
                    {
                        **result,
                        "tool_schemas_verified": sum(
                            len(x["tools"]) for x in mcp_catalog["sources"].values()
                        ),
                        "backend_tool_results_captured": False,
                    }
                )
            )
        return 0
    if operation == "preflight":
        print("COLLEGIUM_INVESTIGATION_PREFLIGHT=" + json.dumps(preflight(config, http, sources)))
        return 0
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    execution = intended_execution(config)
    fence = receipt = None
    entered = False
    try:
        try:
            fence, receipt = hooks["cloud_fence"](event, state, environ, http, investigation=True)
        except ExternalRecoveryRequired:
            hooks["reconcile_controller"](execution, state, http, key, current_identity=identity)
            fence, receipt = hooks["cloud_fence"](event, state, environ, http, investigation=True)
        entered = True
        with serial_lock(state / "journal.sqlite3"):
            journal = Journal(state / "journal.sqlite3")
            try:
                checkpoints = Checkpoints(execution, http, key, cache_dir=state)
                journal.before_effect = WriteAhead(
                    execution,
                    journal,
                    state / "artifacts",
                    checkpoints,
                    identity,
                ).save
                worker_http = (
                    LostResearchReply(http, event["run_id"])
                    if operation == "recovery-hold"
                    else http
                )
                engine = Investigations(execution, journal, worker_http, state / "artifacts")
                configure_accounting(
                    engine, environ, worker_http, identity, key, state / "artifacts", operation
                )
                response = None
                if operation == "prepare":
                    intake = event["intake"]
                    engine.validate_intake(intake)
                    if "mcp_sources" in intake:
                        requests_checked(intake["mcp_sources"], mcp_catalog)
                    result = engine.existing(intake)
                    if result is None:
                        captured = (
                            sources.capture(intake["head"], intake["sources"])
                            if intake["sources"]
                            else []
                        )
                        if "mcp_sources" in intake:
                            reader = McpSources(
                                config,
                                mcp_catalog,
                                http,
                                environ,
                                identity,
                                engine.artifacts,
                                connect=mcp_connect,
                            )
                            captured.extend(reader.capture(intake["head"], intake["mcp_sources"]))
                        result = engine.admit(intake, captured)
                else:
                    root = event["run_id"]
                    engine.load(root)
                    if operation in {"decision-preview", "approve-decision"}:
                        from .decision_handoff import approve, preview

                        if delivery_config is None:
                            raise PolicyError(
                                "Decision requires its installed working delivery policy"
                            )
                        require_accounting_settled(engine, root)
                        if operation == "decision-preview":
                            response = preview(engine, root, delivery_config)
                        else:
                            envelope = approve(
                                engine,
                                root,
                                delivery_config,
                                event["decision"],
                                http,
                                identity,
                                event,
                                key,
                            )
                            response = {
                                "run_id": root,
                                "state": "decision_approved",
                                "decision_approved": True,
                                "approval": envelope,
                                "agent_started": False,
                            }
                    elif operation == "checkpoint-hold":
                        checkpoint_service_checked(engine, root)
                        journal.record(root, "checkpoint_cut_started", identity)
                        put = checkpoints.put

                        def cut(value, parent):
                            checkpoint = put(value, parent)
                            print(
                                "COLLEGIUM_CHECKPOINT_CUT="
                                + json.dumps(
                                    {
                                        "run_id": root,
                                        "checkpoint": checkpoint,
                                        "checkpoint_io": checkpoints.metrics,
                                    }
                                ),
                                flush=True,
                            )
                            time.sleep(120)
                            raise CheckpointError("Committed checkpoint acknowledgment withheld")

                        checkpoints.put = cut
                        journal.checkpoint({"kind": "tick", "run_id": root})
                    elif operation in {"tick", "recovery-hold"}:
                        if operation == "recovery-hold":
                            recovery_service_checked(engine, root)
                        reconcile_existing(
                            execution,
                            journal,
                            http,
                            NativeGithubApp(execution, http, journal, root),
                            control_key=key,
                            artifacts=state / "artifacts",
                        )
                        journal.checkpoint({"kind": "tick", "run_id": root})
                        engine.step(root)
                        if operation == "recovery-hold":
                            raise PolicyError("Service cut did not reach two research prompts")
                    elif operation in {"pause", "resume"}:
                        engine.pause(root, operation == "pause")
                    elif operation == "repair":
                        engine.retry_payload(root)
                    elif operation == "evidence":
                        doc = engine.load(root)
                        catalog = engine.artifacts.get(doc["sources"])["sources"]
                        found = [s for s in catalog if s["id"] == event["source_id"]]
                        if len(found) != 1:
                            raise PolicyError("Evidence does not belong to this admitted run")
                        if found[0].get("kind") == "mcp":
                            from .investigation_mcp import verify_snapshot

                            verify_snapshot(found[0], engine.artifacts)
                        print(
                            "COLLEGIUM_INVESTIGATION_RESULT="
                            + json.dumps(
                                {
                                    "run_id": root,
                                    "source": found[0],
                                    "raw_response_returned": False,
                                    "agent_started": False,
                                }
                            )
                        )
                        return 0
                    result = {"run_id": root}
                if operation in {"tick", "recovery-hold", "repair"}:
                    flush_accounting(engine, result["run_id"])
                if operation not in {"status", "decision-preview"}:
                    journal.checkpoint({"kind": "tick", "run_id": result["run_id"]})
                print(
                    "COLLEGIUM_INVESTIGATION_RESULT="
                    + json.dumps(
                        {
                            **(
                                response
                                if response is not None
                                else engine.status(result["run_id"])
                            ),
                            "controller_host": "Collegium installed bundle",
                            "config_digest": config_digest(execution),
                            "jira_writes": 0,
                            "github_mutations": 0,
                            "pilot_selected": False,
                            "checkpoint_io": checkpoints.metrics
                            if isinstance(checkpoints.metrics, dict)
                            else {},
                        }
                    ),
                    flush=True,
                )
            finally:
                journal.close()
    finally:
        if entered:
            hooks["save_receipt"](fence, receipt)
        elif operation not in {"status", "preflight", "mcp-preflight", "evidence"}:
            target = (
                state
                / "no-dispatch"
                / (identity["run_id"] + "-" + identity["attempt_id"] + ".json")
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            hooks["save_receipt"](target, identity)
    return 0


ACCOUNTING_TERMINAL = {"ready_for_decision", "decision_approved", "needs_input"}


def configure_accounting(engine, environ, http, identity, key, artifacts, operation):
    if "aggregate_admission" not in engine.config:
        return
    from scripts.aggregate.controller import prepare_cloud

    context = prepare_cloud(
        engine.config, engine.journal, environ, http, identity, operation, key, artifacts
    )
    context.initialize(engine.jobs)


def flush_accounting(engine, root):
    from .ticket_cloud import record_resource_status

    db = engine.journal.connection
    registered = db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_roots'"
    ).fetchone()
    if "aggregate_admission" in engine.config and not (
        registered
        and db.execute("SELECT 1 FROM aggregate_admission_roots WHERE root=?", (root,)).fetchone()
    ):
        return {"state": "ready", "configured": True, "unreserved": True}
    closing = False
    if engine.jobs.resource_accounting_enabled:
        closing = engine.load(root)["state"] in ACCOUNTING_TERMINAL
        result = engine.jobs.platform.finish_root(root, close=closing)
    else:
        result = engine.jobs.flush_resources(root)
    if result.get("configured") is False:
        return result
    if closing:
        result["root_closed"] = (
            result["state"] == "ready" and result.get("result", {}).get("status") == "prepared"
        )
    record_resource_status(engine.journal, root, result)
    return result


def require_accounting_settled(engine, root):
    if "aggregate_admission" not in engine.config:
        return
    from .ticket_cloud import resource_status

    resources = resource_status(engine.journal, root)
    if not resources or resources["state"] != "ready" or not resources.get("root_closed"):
        raise PolicyError("Investigation accounting requires its original terminal ACKs")

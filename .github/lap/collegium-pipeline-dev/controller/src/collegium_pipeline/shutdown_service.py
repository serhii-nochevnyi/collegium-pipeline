"""Fixed DEV planning-only active shutdown fixture; no publication authority."""

import json
import time
from dataclasses import asdict

from .credentials import DEV_SERVER
from .domain import PolicyError, Task

CASES = {lane + "-" + mode for lane in ("ticket", "epic") for mode in ("cancel", "drain")}
BASE = "dbe5e20955dee07fab2a7bc9ab93aa0bcd1b0451"
EXPIRES = 1796199686


def permitted(config):
    return (
        config.get("server") == DEV_SERVER
        and config.get("project_id") == "prj_9b04bbed49c94de99377ca21d628799f"
        and config.get("repository") == "serhii-nochevnyi/collegium-pipeline"
        and config.get("base_branch") == "main"
    )


def task(config, case, suffix=""):
    return Task(
        "text",
        "active-shutdown-service-v1:" + case + suffix,
        config["repository"],
        "[Service] Active shutdown " + case + suffix,
        "Authorized planning-only service, no Jira or product work. Execute the pinned "
        "runtime and checkout commands exactly. The checkout intentionally waits120s "
        "to verify manual cancellation/draining. Then return a minimal plan and acceptance "
        "for this no-change diagnostic in the required JSON envelope. Never modify files, "
        "push, create PRs, or start other agents. The coordinator discards this result.",
    )


def control_task(config, mode):
    if mode not in {"cancel", "drain"}:
        raise PolicyError("Unknown live-control fixture")
    return Task(
        "text",
        "out-of-band-service-v1:" + mode,
        config["repository"],
        "[Service] Independent " + mode + " during long start",
        "Authorized planning-only service. Execute the pinned runtime and checkout "
        "commands exactly; the second tool intentionally waits120s. Then return a "
        "minimal plan for this no-change diagnostic. Do not modify files or publish. "
        "The operator will cancel/drain this owned planning turn and discard its result.",
    )


def hold(config, value):
    if permitted(config) and time.time() < EXPIRES:
        if any(value == control_task(config, mode) for mode in ("cancel", "drain")):
            return 120
        for case in CASES:
            for suffix in ("",) if case.startswith("ticket") else (":A", ":B"):
                if value == task(config, case, suffix):
                    return 120
    return 0


def graph(config, case):
    return {
        "schema_version": "epic/v1",
        "version": 1,
        "strategy": "direct_to_base",
        "epic": asdict(task(config, case)),
        "tickets": [
            {
                "key": k,
                "task": asdict(task(config, case, ":" + k)),
                "depends_on": [] if k != "C" else ["A", "B"],
                "paths": ["docs/active-shutdown-" + case + "-" + k + ".md"],
                "resources": [],
            }
            for k in "ABC"
        ],
    }


def inspect(journal, config, http, root, engine):
    from .capacity import Capacity
    from .epic_cloud import summary
    from .ticket_cloud import status

    doc = engine.load(root) if engine else None
    owners = [root, *[n["run_id"] for n in doc["nodes"].values()]] if doc else [root]
    workers = []
    for owner in owners:
        for row in journal.connection.execute(
            "SELECT id FROM runs WHERE source_id LIKE ?", (owner + ":%",)
        ).fetchall():
            for event in journal.events(row[0]):
                if event["kind"] == "launched":
                    launch = event["data"]
                    turn, _ = http.request(
                        "GET", "/session/" + launch["session_id"] + "/turns/" + launch["turn_id"]
                    )
                    workers.append(
                        {
                            "job": row[0],
                            "owner": owner,
                            **launch,
                            "turn": turn,
                            "pending": bool(journal.get(row[0])["pending_intent"]),
                        }
                    )
    return {
        "run_id": root,
        "delivery": summary({"run_id": root, **doc}) if doc else status(journal, root, config),
        "workers": workers,
        "claims": {owner: Capacity(journal, config).get(owner) for owner in owners},
        "paid_turns": len(workers),
        "pilot_selected": False,
    }


def run(event, state, config, environ, http, hooks, profiles):
    from .config import config_digest
    from .decision_handoff import person_run
    from .delivery import Delivery, serial_lock
    from .epics import Epics
    from .native_broker import NativeGithubApp
    from .recovery import Checkpoints, WriteAhead, intended_execution, recovery_owner
    from .shutdown import requested
    from .store import Journal

    if (
        set(event) != {"action", "mode", "case"}
        or event["action"] != "shutdown-service"
        or event["case"] not in CASES
        or event["mode"] not in {"start", "inspect"}
        or not permitted(config)
        or config["execution_enabled"]
        or config["broker_enabled"]
        or time.time() > EXPIRES
    ):
        raise PolicyError("Only the fixed DEV active-shutdown service is authorized")
    identity = hooks["cloud_identity"](environ)
    recovery_owner(config, identity)
    person_run(http, identity, event)
    automation, _ = http.request("GET", "/api/automations/" + identity["automation_id"])
    if automation["status"] != "paused":
        raise PolicyError("Shutdown service requires its paused controller")
    scoped = intended_execution(config)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    fence, receipt = hooks["cloud_fence"](event, state, environ, http)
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
                epic = event["case"].startswith("epic")
                engine = (
                    Epics(
                        scoped,
                        journal,
                        lambda r: NativeGithubApp(scoped, http, journal, r),
                        http,
                        state / "artifacts",
                    )
                    if epic
                    else None
                )
                root = (
                    engine.admit(graph(scoped, event["case"]))["run_id"]
                    if engine
                    else journal.admit(task(scoped, event["case"]), config_digest(scoped))
                )
                # Only the first planning tick is allowed, even if start is repeated.
                existing = journal.connection.execute(
                    "SELECT 1 FROM runs WHERE source_id LIKE ?", (root + ":%",)
                ).fetchone()
                if epic:
                    existing = existing or any(
                        journal.connection.execute(
                            "SELECT 1 FROM runs WHERE source_id LIKE ?", (n["run_id"] + ":%",)
                        ).fetchone()
                        for n in engine.load(root)["nodes"].values()
                    )
                if event["mode"] == "start" and not existing and not requested(journal, root):
                    journal.checkpoint({"kind": "tick", "run_id": root})
                    if engine:
                        engine.step(root, expected_base=BASE)
                    else:
                        Delivery(
                            scoped,
                            journal,
                            NativeGithubApp(scoped, http, journal, root),
                            http,
                            state / "artifacts",
                        ).step(root, expected_base=BASE)
                journal.checkpoint({"kind": "tick", "run_id": root})
                result = inspect(journal, scoped, http, root, engine)
                print("COLLEGIUM_SHUTDOWN_SERVICE_RESULT=" + json.dumps(result))
            finally:
                journal.close()
    finally:
        hooks["save_receipt"](fence, receipt)
    return 0

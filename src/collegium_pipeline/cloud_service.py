"""Native fixed service runner shared by legacy and working-profile diagnostics."""

import json


def dispatch(event, state, config, environ, http, hooks, *, working=False, profiles=None):
    guard = {"fenced": False}
    try:
        return _cloud_service(
            event, state, config, environ, http, guard, hooks, working=working, profiles=profiles
        )
    finally:
        if guard["fenced"]:
            hooks["save_receipt"](guard["receipt_path"], guard["receipt"])
        else:
            from collegium_pipeline.domain import PolicyError

            try:
                identity = hooks["cloud_identity"](environ)
            except PolicyError:
                identity = None
            if identity:
                folder = state / "no-dispatch"
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                hooks["save_receipt"](
                    folder / (identity["run_id"] + "-" + identity["attempt_id"] + ".json"), identity
                )


def _cloud_service(
    event, state, config, environ, http, guard, hooks, *, working=False, profiles=None
):
    """Manual, fixed one-file diagnostic; the same Delivery engine runs in Collegium."""
    import time

    from collegium_pipeline.config import config_digest
    from collegium_pipeline.delivery import Delivery, serial_lock
    from collegium_pipeline.domain import PolicyError, Task, digest
    from collegium_pipeline.native_broker import NativeGithubApp
    from collegium_pipeline.recovery import (
        Checkpoints,
        ExternalRecoveryRequired,
        WriteAhead,
        reconcile_existing,
    )
    from collegium_pipeline.store import Journal
    from collegium_pipeline.working_service import INITIAL, PATH, SOURCE_ID

    namespace = "delivery" if working else "service"
    source_id = SOURCE_ID if working else "cloud-ci-repair-v1"
    fixture_path = PATH if working else "tests/test_live_service.py"
    if (
        set(event) != {"action", "mode"}
        or event.get("action") != ("working-service" if working else "service-test")
        or event["mode"]
        not in (
            {"run", "inspect", "finalize"}
            if working
            else {"preflight", "run", "inspect", "finalize"}
        )
        or config["execution_enabled"]
        or config["broker_enabled"]
        or (not working and config["allowed_paths"] != ["tests/test_live_service.py"])
    ):
        raise PolicyError("Only the fixed service diagnostic with disabled production is permitted")
    identity = hooks["cloud_identity"](environ)
    owner = config["recovery_store"]["owner"]
    automation, _ = http.request("GET", "/api/automations/" + owner)
    if identity["automation_id"] != owner or automation["status"] != "paused":
        raise PolicyError("Service diagnostic requires its paused installed controller")
    scoped = {
        **config,
        "execution_enabled": True,
        "broker_enabled": True,
        "broker_reads": "native_script",
    }
    fixture = (
        '"""Temporary PR-only fault injection for the Collegium delivery conveyor."""\n\n'
        'import unittest\n\nEXPECTED = "green"\nACTUAL = "red"\n\n\n'
        "class LiveServiceTests(unittest.TestCase):\n"
        "    def test_service_phase(self):\n        self.assertEqual(ACTUAL, EXPECTED)\n"
    )
    if working:
        fixture = INITIAL
    for phase, content in (
        ("initial", fixture),
        ("repaired", fixture.replace('ACTUAL = "red"', 'ACTUAL = "green"')),
    ):
        if digest({fixture_path: content}) != config["service_test"][phase + "_changes_digest"]:
            raise PolicyError("Installed service fixture digest differs")
    requirements = (
        "Authorized SERVICE diagnostic only; no Jira or product pilot. "
        f"Only change {fixture_path}. Initial implementation MUST be byte-identical "
        "to the following fixture, intentionally red. "
        "Initial compile-only validation and reviews MUST accept this required fault injection. "
        "Do not fix it before actual red Actions evidence appears in context.service_red.\n"
        + fixture
        + '\nAfter actual red CI evidence, fixing changes ONLY ACTUAL = "red" to ACTUAL = "green". '
        "Preserve all other bytes and the assertion. Fresh full validation and independent review "
        "accept only this repaired green variant at the exact head. Coordinator owns publication "
        "and CI observation through its App. Same PR, leave open/non-draft/unmerged. "
        "Never alter workflows, permissions, other files or create Jira. "
        "Run both pinned commands VERBATIM as first two "
        "tools; return only result_schema JSON without prose. This packet is authoritative even "
        "when the checked-out baseline predates the installed coordinator."
    )
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = environ["PIPELINE_CONTROL_KEY"]
    if event["mode"] == "preflight":
        journal = Journal(state / "reads.sqlite3")
        try:
            root = journal.admit(
                Task(
                    "text",
                    "cloud-ci-reads-v1",
                    config["repository"],
                    "Service read preflight",
                    "Read existing Actions logs only",
                ),
                config_digest(scoped),
            )
            github = NativeGithubApp(scoped, http, journal, root)
            github.scope()
            job = github.read("/actions/jobs/140757275431")
            logs = github.logs(job["id"])
            if (
                job["conclusion"] != "failure"
                or config["service_test"]["failure_signature"] not in logs
            ):
                raise PolicyError("Native App cannot verify the existing red assertion")
            print(
                json.dumps(
                    {
                        "native_ci_read_verified": True,
                        "logs_digest": digest(logs),
                        "job_id": job["id"],
                        "agent_started": False,
                    }
                )
            )
            return 0
        finally:
            journal.close()
    try:
        receipt_path, receipt = hooks["cloud_fence"](
            event, state, environ, http, service=not working
        )
    except ExternalRecoveryRequired:
        hooks["reconcile_controller"](
            scoped, state, http, key, namespace=namespace, profiles=profiles
        )
        receipt_path, receipt = hooks["cloud_fence"](
            event, state, environ, http, service=not working
        )
    guard.update(fenced=True, receipt_path=receipt_path, receipt=receipt)
    with serial_lock(state / "journal.sqlite3"):
        journal = Journal(state / "journal.sqlite3")
        root = None
        try:
            if event["mode"] in {"inspect", "finalize"}:
                rows = journal.connection.execute(
                    "SELECT id FROM runs WHERE source_id=?", (source_id,)
                ).fetchall()
                if len(rows) != 1:
                    raise PolicyError("No canonical cloud service admission to inspect")
                root = rows[0][0]
                if journal.get(root)["config_digest"] != config_digest(scoped):
                    raise PolicyError("Cloud service configuration changed")
            else:
                root = journal.admit(
                    Task(
                        "text",
                        source_id,
                        config["repository"],
                        "[Service diagnostic] Working profile red CI to green CI"
                        if working
                        else "[Service diagnostic] Installed bundle red CI to green CI",
                        requirements,
                    ),
                    config_digest(scoped),
                )
            driver = Delivery(
                scoped,
                journal,
                NativeGithubApp(scoped, http, journal, root),
                http,
                state / "artifacts",
            )
            if event["mode"] in {"run", "finalize"}:
                journal.before_effect = WriteAhead(
                    scoped,
                    journal,
                    state / "artifacts",
                    Checkpoints(scoped, http, key, namespace=namespace, cache_dir=state),
                    identity,
                    profiles=profiles,
                ).save
                reconcile_existing(
                    scoped,
                    journal,
                    http,
                    driver.broker.github,
                    profiles=profiles,
                    control_key=key,
                    artifacts=state / "artifacts",
                )
                until = time.monotonic() + 480
                while time.monotonic() < until:
                    journal.before_effect({"kind": "tick", "run_id": root})
                    result = (
                        driver.finalize(root) if event["mode"] == "finalize" else driver.step(root)
                    )
                    print(
                        json.dumps(
                            {
                                k: result.get(k)
                                for k in (
                                    "run_id",
                                    "state",
                                    "head",
                                    "cycle",
                                    "repairs",
                                    "pr",
                                    "tokens",
                                )
                            }
                        ),
                        flush=True,
                    )
                    if result["state"] in {"ready_for_acceptance", "blocked", "failed"}:
                        break
                    time.sleep(3)
                journal.before_effect({"kind": "tick", "run_id": root})
            result = driver._load(root)
            if not result:
                raise PolicyError("Cloud service has no accepted delivery tick yet")
            workers = []
            for row in journal.connection.execute(
                "SELECT id FROM runs WHERE source_id LIKE ?", (root + ":%",)
            ):
                child_events = journal.events(row[0])
                for e in child_events:
                    if e["kind"] == "worker_completed":
                        r = driver.artifacts.get(e["data"]["artifact_digest"])
                        workers.append(
                            {
                                "sequences": {
                                    x["kind"]: x["sequence"]
                                    for x in child_events
                                    if x["kind"] in {"job_started", "launched", "worker_completed"}
                                },
                                **{
                                    k: r.get(k)
                                    for k in (
                                        "job_key",
                                        "stage",
                                        "verdict",
                                        "revision",
                                        "commands",
                                        "runtime_evidence",
                                        "observed_tokens",
                                    )
                                },
                            }
                        )
            summary = {
                k: result.get(k)
                for k in (
                    "state",
                    "head",
                    "base",
                    "branch",
                    "cycle",
                    "repairs",
                    "pr",
                    "tokens",
                    "delivered",
                    "ci_green",
                    "service_red",
                    "service_initial_head",
                    "reason",
                )
            }
            root_events = journal.events(root)
            red = [e for e in root_events if e["kind"] == "service_red_verified"]
            summary["red_verified_sequence"] = red[0]["sequence"] if red else None
            ci = [e for e in root_events if e["kind"] == "ci_observed"]
            if ci:
                summary["ci_receipt"] = ci[-1]["data"]
            print(
                "COLLEGIUM_SERVICE_RESULT="
                + json.dumps(
                    {
                        **summary,
                        "run_id": root,
                        "config_digest": config_digest(scoped),
                        **(
                            {
                                "profile": "working",
                                "fixture_path": fixture_path,
                                "native_broker": config["native_broker"],
                                "normal_validation_commands": config["repair_validation_commands"],
                            }
                            if working
                            else {}
                        ),
                        "workers": workers,
                        "cloud_identity": identity,
                        "controller_host": "Collegium installed bundle",
                        "integrity": journal.connection.execute(
                            "PRAGMA integrity_check"
                        ).fetchone()[0],
                    }
                ),
                flush=True,
            )
            return 2 if result["state"] in {"blocked", "failed"} else 0
        except PolicyError as exc:
            # Our policy errors contain controlled diagnostic text, not HTTP bodies/keys.
            reason = {"reason": str(exc), "run_id": root}
            # Keep SQLite unchanged after an unacknowledged tick checkpoint, so its
            # exact snapshot can still be adopted if the store committed the upload.
            hooks["save_receipt"](state / "policy-failure.json", reason)
            print(json.dumps({"service_policy_failure": reason}), flush=True)
            raise
        finally:
            journal.close()

"""One native epic start: common DAG engine, bounded supervision and live control."""

import json
import time

from .domain import PolicyError
from .store import CheckpointError

TERMINAL = {"ready_for_acceptance", "failed", "blocked", "cancelled", "drained"}


def policy_checked(value):
    if (
        not isinstance(value, dict)
        or {
            k: v
            for k, v in value.items()
            if k
            not in {"validation_timeout_seconds", "observation_window_seconds", "target_policy"}
        }
        != {"schema_version": "epic-execution/v1", "parent_profile": "working-artifacts"}
        or "observation_window_seconds" in value
        and (
            type(value["observation_window_seconds"]) is not int
            or not 1 <= value["observation_window_seconds"] <= 6600
        )
        or "validation_timeout_seconds" in value
        and (
            type(value["validation_timeout_seconds"]) is not int
            or value["validation_timeout_seconds"] < 1
        )
    ):
        raise PolicyError("Epic execution requires the installed working-artifacts parent")
    if "target_policy" in value:
        from .target_repo import grant_checked

        try:
            grant_checked(value["target_policy"])
        except ValueError as exc:
            raise PolicyError(str(exc)) from exc
    return value


def observation_seconds(config):
    """A template observation allowance does not renew Git authority lifetimes."""
    return config.get("epic_execution", {}).get(
        "observation_window_seconds", config.get("max_delivery_seconds", 3600)
    )


def settings(parent, definition, policy):
    from .epic_profile import settings as profile_settings

    policy_checked(policy)
    if not parent.get("candidate_export") or len(parent.get("validation_commands", [])) < 3:
        raise PolicyError("Epic execution needs artifact export and the current quality commands")
    profile = {**profile_settings(parent, definition), "epic_execution": policy}
    if "target_policy" in policy:
        from .target_repo import grant_checked, policy_for_config

        try:
            grant_checked(policy["target_policy"], policy_for_config(profile))
        except ValueError as exc:
            raise PolicyError(str(exc)) from exc
    if "validation_timeout_seconds" in policy:
        timeout = policy["validation_timeout_seconds"]
        stage_ceiling = parent.get("max_stage_seconds")
        command_ceiling = parent.get("validation_timeout_seconds", stage_ceiling)
        if (
            type(stage_ceiling) is not int
            or type(command_ceiling) is not int
            or timeout > min(stage_ceiling, command_ceiling)
        ):
            raise PolicyError("Template validation timeout exceeds its installed parent ceiling")
        profile["validation_timeout_seconds"] = timeout
    return profile


def snapshot(engine, root):
    from .control_plane import workers
    from .shutdown import snapshot as shutdown_snapshot

    doc = engine.load(root)
    ids = [root, *[n["run_id"] for n in doc["nodes"].values()]]
    active = [w for run in ids for w in workers(engine.journal, run) if w["pending"]]
    result = {
        "lane": "epic",
        "run_id": root,
        "state": doc["state"],
        "paused": doc["paused"],
        "graph_digest": doc["graph_digest"],
        "base": doc["base"],
        "head": doc["integration_head"],
        "tokens": engine.budget(doc)[0],
        "shutdown": shutdown_snapshot(engine.journal, root),
        "nodes": {
            k: {
                "run_id": n["run_id"],
                "state": n["state"],
                "claim_state": engine.capacity.get(n["run_id"])["state"],
                "queue_reason": n.get("reason")
                if n.get("reason")
                in {
                    "capacity or resource conflict",
                    "epic token reservation exhausted",
                    "prerequisite must be merged, not merely PR-ready",
                    "failed prerequisite",
                    "epic paused",
                }
                else None,
            }
            for k, n in doc["nodes"].items()
        },
        "capacity": engine.capacity.snapshot(),
        "workers": active,
        "delivered": False,
        "final_pr": doc.get("final_pr", {}).get("pr"),
        "evidence_is_snapshot": True,
        **(
            {"observation_window": doc["observation_window"]} if "observation_window" in doc else {}
        ),
        **({"finalization_hold": doc["finalization_hold"]} if "finalization_hold" in doc else {}),
    }

    # Match the control service's real serializer. Only additive diagnostics may
    # be removed; original node/worker/status evidence must remain intact.
    def oversized():
        return len(json.dumps(result).encode()) > 22_000

    while oversized() and result["capacity"]["claims"]:
        result["capacity"]["claims"].pop()
        result["capacity"]["truncated"] = True
    if oversized():
        result["nodes"] = {
            k: {"run_id": n["run_id"], "state": n["state"]} for k, n in doc["nodes"].items()
        }
        result["capacity"]["truncated"] = True
    if oversized():
        result.pop("capacity")  # Pre-existing status already owns this byte budget.
    return result


def terminal(engine, doc):
    if (
        doc["state"] == "ready_for_acceptance"
        and engine.config.get("epic_delivery", {}).get("child_merges") == "signed_integration"
    ):
        return (
            doc.get("final_pr", {}).get("ci", {}).get("state") == "green"
            and doc.get("ci_probe", {}).get("state") == "closed"
        )
    return doc["state"] in TERMINAL


def boundary(engine, root):
    doc = engine.load(root)
    if terminal(engine, doc) or doc["paused"]:
        return True
    states = {n["state"] for n in doc["nodes"].values()}
    active = snapshot(engine, root)["workers"]
    if doc["state"] == "blocked_children" and not active:
        return True
    if engine.config.get("epic_delivery", {}).get("child_merges") == "signed_integration":
        return False
    if (
        "awaiting_merge" in states
        and not active
        and states
        <= {"awaiting_merge", "queued", "merged", "blocked", "failed", "blocked_dependency"}
    ):
        doc.update(
            state="awaiting_external_merge", reason="External reviewed child merges required"
        )
        engine.save(root, doc)
        return True
    return False


class _WindowExpired(Exception):
    """The observation owner cannot start another external workflow effect."""


def drive(engine, root, *, control, native_run, pause=time.sleep, clock=time.monotonic):
    journal = engine.journal
    previous_hook = journal.before_effect
    fence = {"until": None, "settling": False}

    def check(operation):
        if (
            operation["kind"] != "tick"
            and fence["until"] is not None
            and not fence["settling"]
            and clock() >= fence["until"]
        ):
            raise _WindowExpired()

    def before_effect(operation):
        check(operation)
        if previous_hook is not None:
            previous_hook(operation)
        # A durable checkpoint can itself consume the remaining window.
        check(operation)

    journal.before_effect = before_effect
    try:
        return _drive(
            engine,
            root,
            control=control,
            native_run=native_run,
            pause=pause,
            clock=clock,
            fence=fence,
        )
    finally:
        journal.before_effect = previous_hook


def _drive(engine, root, *, control, native_run, pause, clock, fence):
    if control is None:
        raise PolicyError("Long epic start requires its independent control channel")
    journal = engine.journal
    # Same native run retains its deadline across child/executor restart. A later
    # explicit person-started resume gets its own bounded observation window.
    starts = [
        e["data"]["started_at"]
        for e in journal.events(root)
        if e["kind"] == "epic_start" and e["data"].get("native_run") == native_run
    ]
    if not starts:
        starts = [time.time()]
        with journal.transaction():
            journal.record(root, "epic_start", {"started_at": starts[0], "native_run": native_run})
            # A new authenticated manual run owns a new bounded window. Renew only
            # unfinished child deadlines; same-run restarts reuse the existing event.
            doc = engine.load(root)
            if not terminal(engine, doc):
                if (
                    doc.get("observation_window", {}).get("state") == "exhausted"
                    and not doc["paused"]
                ):
                    doc["observation_window"] = {
                        "state": "active",
                        "native_run": native_run,
                        "deadline": starts[0] + observation_seconds(engine.config),
                    }
                    engine.save(root, doc)
                for node in doc["nodes"].values():
                    child = node["run_id"]
                    delivery = engine.driver(child)._load(child)
                    if delivery and delivery["state"] in TERMINAL:
                        continue
                    journal.record(
                        child,
                        "manual_delivery_deadline",
                        {
                            "deadline": starts[0] + observation_seconds(engine.config),
                            "native_run": native_run,
                            "reason": "Manual epic window; existing work and budgets retained",
                        },
                    )
    from .claims_lifecycle import reconcile as reconcile_claims

    reconcile_claims(engine, root, native_run)
    remaining = observation_seconds(engine.config) - (time.time() - starts[0])
    until = clock() + remaining
    fence["until"] = until
    control.snapshotter = lambda: snapshot(engine, root)
    previous = None
    visited = False
    while True:
        window_exhausted = False
        journal.checkpoint({"kind": "tick", "run_id": root})
        mode = control.exchange(journal, root)
        from .shutdown import requested
        from .shutdown import run as shutdown

        local = requested(journal, root)
        if mode or local:
            fence["settling"] = True
            try:
                settled = shutdown(
                    journal,
                    engine.config,
                    engine.http,
                    engine.artifacts.directory,
                    root,
                    "cancel"
                    if mode == "cancel" or local and local["mode"] == "cancel"
                    else "drain",
                    engine=engine,
                )
            finally:
                fence["settling"] = False
            if settled["state"] in TERMINAL:
                latest = control.exchange(journal, root)
                if latest == "cancel" and settled["mode"] != "cancel":
                    continue
                return {"run_id": root, **engine.load(root)}
            if clock() >= until + 120:
                # This bound settles an actual person's shutdown, not ordinary
                # window expiry or an executor returning after a slow tick.
                journal.checkpoint({"kind": "tick", "run_id": root})
                raise PolicyError(
                    "Native epic settlement deadline exceeded; inspect the original run"
                )
        elif clock() < until and _advance_target(engine, root):
            visited = True
        elif (
            terminal(engine, engine.load(root))
            or engine.load(root)["paused"]
            or visited
            and boundary(engine, root)
        ):
            if control.exchange(journal, root):
                continue  # Re-enter the durable mailbox before releasing the native owner.
            return {"run_id": root, **engine.load(root)}
        elif clock() >= until:
            # Observation time is not a request to discard already admitted work.
            # Preserve active claims and effects for a later authenticated resume;
            # only an explicit cancel/drain takes the irreversible shutdown path.
            with journal.transaction():
                engine.pause(root, True)
                doc = engine.load(root)
                window = {
                    "state": "exhausted",
                    "native_run": native_run,
                    "deadline": starts[0] + observation_seconds(engine.config),
                    "required_action": "resume",
                }
                doc.update(state="paused", observation_window=window)
                journal.record(root, "epic_window_exhausted", window)
                engine.save(root, doc)
            window_exhausted = True
        else:
            try:
                engine.step(root)
            except CheckpointError as exc:
                if not isinstance(exc.__cause__, _WindowExpired):
                    raise
                # The intent remains proven unstarted. The next loop publishes
                # the paused graph before returning its resumable checkpoint.
            visited = True
        journal.checkpoint({"kind": "tick", "run_id": root})
        current = snapshot(engine, root)
        progress = {k: current[k] for k in ("run_id", "lane", "state", "head", "nodes")}
        if progress != previous:
            print("COLLEGIUM_DELIVERY_PROGRESS=" + json.dumps(progress), flush=True)
            previous = progress
        if window_exhausted:
            if control.exchange(journal, root):
                continue  # A person's cancel/drain still owns the final boundary.
            return {"run_id": root, **engine.load(root)}
        # Re-enter the mailbox before terminal acceptance or another stage.
        pause(5)


def _advance_target(engine, root):
    registry = getattr(engine, "target_registry", None)
    automatic = getattr(registry, "automatic", None)
    if not callable(automatic):
        return False
    try:
        return automatic(engine, root)
    except CheckpointError as exc:
        if not isinstance(exc.__cause__, _WindowExpired):
            raise
        return True  # Original effect remains unstarted; next loop owns the boundary.

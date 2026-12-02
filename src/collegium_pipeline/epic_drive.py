"""One native epic start: common DAG engine, bounded supervision and live control."""

import json
import time

from .domain import PolicyError

TERMINAL = {"ready_for_acceptance", "failed", "blocked", "cancelled", "drained"}


def policy_checked(value):
    if (
        not isinstance(value, dict)
        or {k: v for k, v in value.items() if k != "validation_timeout_seconds"}
        != {"schema_version": "epic-execution/v1", "parent_profile": "working-artifacts"}
        or "validation_timeout_seconds" in value
        and (
            type(value["validation_timeout_seconds"]) is not int
            or value["validation_timeout_seconds"] < 1
        )
    ):
        raise PolicyError("Epic execution requires the installed working-artifacts parent")
    return value


def settings(parent, definition, policy):
    from .epic_profile import settings as profile_settings

    policy_checked(policy)
    if not parent.get("candidate_export") or len(parent.get("validation_commands", [])) < 3:
        raise PolicyError("Epic execution needs artifact export and the current quality commands")
    profile = {**profile_settings(parent, definition), "epic_execution": policy}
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
    return {
        "lane": "epic",
        "run_id": root,
        "state": doc["state"],
        "paused": doc["paused"],
        "graph_digest": doc["graph_digest"],
        "base": doc["base"],
        "head": doc["integration_head"],
        "tokens": engine.budget(doc)[0],
        "shutdown": shutdown_snapshot(engine.journal, root),
        "nodes": {k: {"run_id": n["run_id"], "state": n["state"]} for k, n in doc["nodes"].items()},
        "workers": active,
        "delivered": False,
        "final_pr": doc.get("final_pr", {}).get("pr"),
        "evidence_is_snapshot": True,
    }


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


def drive(engine, root, *, control, native_run, pause=time.sleep, clock=time.monotonic):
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
                for node in doc["nodes"].values():
                    child = node["run_id"]
                    delivery = engine.driver(child)._load(child)
                    if delivery and delivery["state"] in TERMINAL:
                        continue
                    journal.record(
                        child,
                        "manual_delivery_deadline",
                        {
                            "deadline": starts[0] + engine.config.get("max_delivery_seconds", 3600),
                            "native_run": native_run,
                            "reason": "Manual epic window; existing work and budgets retained",
                        },
                    )
    remaining = engine.config.get("max_delivery_seconds", 3600) - (time.time() - starts[0])
    until = clock() + remaining
    control.snapshotter = lambda: snapshot(engine, root)
    previous = None
    visited = False
    while True:
        if clock() >= until + 120:
            journal.checkpoint({"kind": "tick", "run_id": root})
            raise PolicyError("Native epic settlement deadline exceeded; inspect the original run")
        journal.checkpoint({"kind": "tick", "run_id": root})
        mode = control.exchange(journal, root)
        from .shutdown import requested
        from .shutdown import run as shutdown

        local = requested(journal, root)
        if mode or local:
            settled = shutdown(
                journal,
                engine.config,
                engine.http,
                engine.artifacts.directory,
                root,
                "cancel" if mode == "cancel" or local and local["mode"] == "cancel" else "drain",
                engine=engine,
            )
            if settled["state"] in TERMINAL:
                latest = control.exchange(journal, root)
                if latest == "cancel" and settled["mode"] != "cancel":
                    continue
                return {"run_id": root, **engine.load(root)}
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
            doc = engine.load(root)
            doc.update(state="blocked", reason="Native epic start deadline exceeded")
            engine.save(root, doc)
            shutdown(
                journal,
                engine.config,
                engine.http,
                engine.artifacts.directory,
                root,
                "cancel",
                engine=engine,
            )
        else:
            engine.step(root)
            visited = True
        journal.checkpoint({"kind": "tick", "run_id": root})
        current = snapshot(engine, root)
        progress = {k: current[k] for k in ("run_id", "lane", "state", "head", "nodes")}
        if progress != previous:
            print("COLLEGIUM_DELIVERY_PROGRESS=" + json.dumps(progress), flush=True)
            previous = progress
        # Re-enter the mailbox before terminal acceptance or another stage.
        pause(5)

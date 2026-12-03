"""Durable manual admission stop and observation-only settlement."""

from .artifacts import Artifacts
from .capacity import Capacity
from .delivery_workers import NativeJobs
from .domain import PolicyError


def requested(journal, root):
    rows = [e["data"] for e in journal.events(root) if e["kind"] == "manual_shutdown"]
    return rows[-1] if rows else None


def poll(control, journal, root):
    mode = control.exchange(journal, root) if control else None
    if mode is not None:
        if mode not in {"cancel", "drain"}:
            raise PolicyError("Unknown manual delivery control mode")
        prior = requested(journal, root)
        chosen = "cancel" if mode == "cancel" or prior and prior["mode"] == "cancel" else "drain"
        if not prior or prior["mode"] != chosen:
            journal.record(root, "manual_shutdown", {"mode": chosen, "scope_root": root})
            journal.checkpoint({"kind": "tick", "run_id": root})
        return chosen
    return None


def snapshot(journal, root):
    rows = [e["data"] for e in journal.events(root) if e["kind"] == "manual_shutdown_result"]
    return rows[-1] if rows else None


def interrupt_owned(journal, http, root):
    """Never force-close a turn record; only interrupt the confirmed current turn."""
    for row in journal.connection.execute(
        "SELECT id FROM runs WHERE source_id LIKE ? AND pending_intent IS NOT NULL", (root + ":%",)
    ).fetchall():
        events = journal.events(row[0])
        launches = [e["data"] for e in events if e["kind"] == "launched"]
        requests = [e["data"]["request"] for e in events if e["kind"] == "dispatch_request"]
        if len(launches) != 1 or len(requests) != 1:
            continue  # Unknown launch stays pending; no new session or prompt.
        launch, binding = launches[0], requests[0]["binding"]
        sid, tid = launch["session_id"], launch["turn_id"]
        turn, _ = http.request("GET", "/session/" + sid + "/turns/" + tid)
        session, _ = http.request("GET", "/session/" + sid)
        current, _ = http.request("GET", "/v1/sessions/" + sid)
        if (
            turn.get("id") != tid
            or turn.get("session_id") != sid
            or session.get("id") != sid
            or session.get("agent_id") != binding["agent_id"]
            or session.get("project_id") != binding["project_id"]
        ):
            raise PolicyError("Cancel observation differs from the owned launch")
        if turn.get("status") in {"completed", "failed", "cancelled"} and turn.get("finished_at"):
            continue
        if current.get("turn_id") != tid or current.get("status") != "running":
            continue  # Do not stop somebody else's continuation.
        journal.record(root, "manual_interrupt", {"job": row[0], "session_id": sid, "turn_id": tid})
        journal.checkpoint({"kind": "tick", "run_id": root})
        http.request("POST", "/session/" + sid + "/interrupt")


def run(journal, config, http, artifacts, root, mode, *, engine=None):
    if mode not in {"cancel", "drain"}:
        raise PolicyError("Unknown shutdown operation")
    doc = engine.load(root) if engine else None
    owners = [root, *[n["run_id"] for n in doc["nodes"].values()]] if doc else [root]
    # The admission fence for every descendant commits before any external stop.
    with journal.transaction():
        for owner in owners:
            prior = requested(journal, owner)
            chosen = (
                "cancel" if mode == "cancel" or prior and prior["mode"] == "cancel" else "drain"
            )
            if not prior or prior["mode"] != chosen:
                journal._event(owner, "manual_shutdown", {"mode": chosen, "scope_root": root})
        if doc:
            doc["paused"] = True
            if "finalization_hold" in doc:
                from .epic_final_pr import TARGET_REASON

                if doc.get("reason") == TARGET_REASON:
                    doc.pop("reason")
                doc["finalization_hold"] = {
                    **{k: v for k, v in doc["finalization_hold"].items() if k != "required_action"},
                    "state": "superseded",
                    "superseded_by": requested(journal, root)["mode"],
                }
            if "observation_window" in doc:
                doc["observation_window"] = {
                    **{
                        k: v for k, v in doc["observation_window"].items() if k != "required_action"
                    },
                    "state": "superseded",
                    "superseded_by": requested(journal, root)["mode"],
                }
            engine.save(root, doc)
    journal.checkpoint({"kind": "tick", "run_id": root})
    capacity = Capacity(journal, config)
    results = {}
    for owner in owners:
        chosen = requested(journal, owner)["mode"]
        if chosen == "cancel":
            interrupt_owned(journal, http, owner)
        jobs = NativeJobs(config, journal, http, Artifacts(artifacts))
        drained = jobs.drain(owner)
        released = capacity.release(owner)
        done = not drained["pending"] and released
        value = {
            "mode": chosen,
            "state": ("cancelled" if chosen == "cancel" else "drained")
            if done
            else ("cancelling" if chosen == "cancel" else "draining"),
            "pending_jobs": drained["pending"],
            "discarded_tokens": drained["tokens"],
            "claims_released": released,
            "external_pending": not released,
            "admission_closed": True,
        }
        if (not doc or owner != root) and snapshot(journal, owner) != value:
            journal.record(owner, "manual_shutdown_result", value)
        # Account discarded work without accepting its result or changing prior PR evidence.
        row = journal.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='deliveries'"
        ).fetchone()
        if row:
            import json

            delivery = journal.connection.execute(
                "SELECT document FROM deliveries WHERE run_id=?", (owner,)
            ).fetchone()
            if delivery:
                d = json.loads(delivery[0])
                applied = d.get("unaccepted_tokens", d.get("drained_tokens", 0))
                if drained["tokens"] > applied:
                    delta = drained["tokens"] - applied
                    d["tokens"] += delta
                    d["unaccepted_tokens"] = drained["tokens"]
                    with journal.transaction():
                        journal.connection.execute(
                            "UPDATE deliveries SET document=? WHERE run_id=?",
                            (json.dumps(d), owner),
                        )
                        if doc and owner != root:
                            doc["tokens"] += delta
                            engine.save(root, doc)
        if doc and owner == root:
            doc["tokens"] += drained["tokens"] - doc.get("drained_tokens", 0)
            doc["drained_tokens"] = drained["tokens"]
            engine.save(root, doc)
        results[owner] = value
    result = results[root]
    if doc:
        pending = any(v["state"] in {"cancelling", "draining"} for v in results.values())
        result = {
            **result,
            "state": ("cancelling" if result["mode"] == "cancel" else "draining")
            if pending
            else ("cancelled" if result["mode"] == "cancel" else "drained"),
            "children": {k: results[n["run_id"]] for k, n in doc["nodes"].items()},
            "claims_released": all(v["claims_released"] for v in results.values()),
            "external_pending": any(v["external_pending"] for v in results.values()),
            "pending_jobs": [job for v in results.values() for job in v["pending_jobs"]],
        }
        doc.update(state=result["state"], shutdown=result)
        for node in doc["nodes"].values():
            node.update(state=results[node["run_id"]]["state"], reason="manual_shutdown")
        engine.save(root, doc)
        if snapshot(journal, root) != result:
            journal.record(root, "manual_shutdown_result", result)
    journal.checkpoint({"kind": "tick", "run_id": root})
    return result

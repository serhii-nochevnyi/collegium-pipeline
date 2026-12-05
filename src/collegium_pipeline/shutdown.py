from .artifacts import Artifacts
from .capacity import Capacity
from .delivery_workers import NativeJobs
from .domain import PolicyError


def _fenced(journal, root):
    import json

    row = journal.connection.execute(
        "SELECT data FROM events WHERE run_id=? AND kind='manual_shutdown' "
        "ORDER BY sequence DESC LIMIT 1",
        (root,),
    ).fetchone()
    return json.loads(row[0]) if row else None


def requested(journal, root):
    import json

    fence = _fenced(journal, root)
    requests = [
        json.loads(row[0])
        for row in journal.connection.execute(
            "SELECT data FROM events WHERE run_id=? AND kind='manual_shutdown_request' "
            "ORDER BY sequence DESC",
            (root,),
        )
    ]
    if not requests:
        return fence
    mode = (
        "cancel"
        if any(request["mode"] == "cancel" for request in requests)
        or fence
        and fence["mode"] == "cancel"
        else "drain"
    )
    return {"mode": mode, "scope_root": root}


def poll(control, journal, root):
    mode = control.exchange(journal, root) if control else None
    if mode is not None:
        if mode not in {"cancel", "drain"}:
            raise PolicyError("Unknown manual delivery control mode")
        prior = requested(journal, root)
        chosen = "cancel" if mode == "cancel" or prior and prior["mode"] == "cancel" else "drain"
        fence = _fenced(journal, root)
        if not fence or fence["mode"] != chosen:
            journal.record(root, "manual_shutdown", {"mode": chosen, "scope_root": root})
            journal.checkpoint({"kind": "tick", "run_id": root})
        return chosen
    return None


def snapshot(journal, root):
    rows = [e["data"] for e in journal.events(root) if e["kind"] == "manual_shutdown_result"]
    return rows[-1] if rows else None


def interrupt_owned(journal, http, root, *, checkpoint_root=None, projection=None):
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
        intent = {"job": row[0], "session_id": sid, "turn_id": tid}
        known_intent = projection is not None and intent in projection["interrupts"]
        terminal = turn.get("status") in {"completed", "failed", "cancelled"} and turn.get(
            "finished_at"
        )
        if terminal and not known_intent:
            continue
        if not known_intent and (
            current.get("turn_id") != tid or current.get("status") != "running"
        ):
            continue  # Do not stop somebody else's continuation.
        if not any(
            e["kind"] == "manual_interrupt" and e["data"] == intent for e in journal.events(root)
        ):
            journal.record(root, "manual_interrupt", intent)
        journal.checkpoint({"kind": "tick", "run_id": checkpoint_root or root})
        if projection is None:
            http.request("POST", "/session/" + sid + "/interrupt")


def record_request(journal, root, mode, identity, event, *, binding=None, source_identity=None):
    """Retain the original native manual command, never an inferred person decision."""
    import json

    document = json.loads(
        json.dumps(
            {
                "root": root,
                "mode": mode,
                "identity": identity,
                "event": event,
                "binding": binding,
                **({"source_identity": source_identity} if source_identity is not None else {}),
            }
        )
    )
    if (
        mode not in {"cancel", "drain"}
        or event.get("run_id") != root
        or event.get("operation") != mode
    ):
        raise PolicyError("Shutdown request scope differs")
    if not any(
        e["kind"] == "manual_shutdown_request" and e["data"] == document
        for e in journal.events(root)
    ):
        journal.record(root, "manual_shutdown_request", document)


def run(
    journal, config, http, artifacts, root, mode, *, engine=None, profiles=None, target_stop=None
):
    if mode not in {"cancel", "drain"}:
        raise PolicyError("Unknown shutdown operation")
    doc = engine.load(root) if engine else None
    owners = [root, *[n["run_id"] for n in doc["nodes"].values()]] if doc else [root]
    _begin(journal, root, mode, engine, doc, owners, target_stop=target_stop)
    journal.checkpoint({"kind": "tick", "run_id": root})
    return _settle(journal, config, http, artifacts, root, engine, profiles, doc, owners)


def _begin(journal, root, mode, engine, doc, owners, *, target_stop=None):
    # The admission fence for every descendant commits before any external stop.
    with journal.transaction():
        if target_stop is not None and not any(
            e["kind"] == "epic_target_control_stop" and e["data"] == target_stop
            for e in journal.events(root)
        ):
            journal._event(root, "epic_target_control_stop", target_stop)
        for owner in owners:
            prior = requested(journal, owner)
            chosen = (
                "cancel" if mode == "cancel" or prior and prior["mode"] == "cancel" else "drain"
            )
            fence = _fenced(journal, owner)
            if not fence or fence["mode"] != chosen:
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
        _phase(journal, root, owners[0], "interrupt", {})


def _phase(journal, root, owner, stage, results):
    journal.record(
        root, "manual_shutdown_phase", {"owner": owner, "stage": stage, "results": results}
    )


def _settle(
    journal, config, http, artifacts, root, engine, profiles, doc, owners, *, projection=None
):
    capacity = Capacity(journal, config)
    phases = [e["data"] for e in journal.events(root) if e["kind"] == "manual_shutdown_phase"]
    phase = phases[-1] if phases else {"owner": owners[0], "stage": "interrupt", "results": {}}
    start = owners.index(phase["owner"])
    results = dict(phase["results"])
    if set(results) != set(owners[:start]) or phase["stage"] not in {"interrupt", "settle"}:
        raise PolicyError("Shutdown phase differs from its owned graph")
    for index in range(start, len(owners)):
        owner = owners[index]
        chosen = requested(journal, owner)["mode"]
        jobs = NativeJobs(config, journal, http, Artifacts(artifacts))
        if index != start or phase["stage"] == "interrupt":
            jobs.reconcile_shutdown(
                owner, profiles=profiles, jobs=projection["recover_jobs"] if projection else None
            )
            if chosen == "cancel":
                interrupt_owned(journal, http, owner, checkpoint_root=root, projection=projection)
            _phase(journal, root, owner, "settle", results)
            journal.checkpoint({"kind": "tick", "run_id": root})
        drained = jobs.drain(
            owner,
            profiles=profiles,
            **({k: projection[k] for k in ("settle_jobs", "recover_jobs")} if projection else {}),
        )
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
        if index + 1 < len(owners):
            _phase(journal, root, owners[index + 1], "interrupt", results)
            journal.checkpoint({"kind": "tick", "run_id": root})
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


def recovery_matches(journal, native, config, http, value, *, profiles=None):
    from .aggregate_recovery import shutdown_matches

    return shutdown_matches(journal, native, config, http, value, profiles=profiles)

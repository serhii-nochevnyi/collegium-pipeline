import base64
import copy
import json
import math
import re
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace

from .domain import PolicyError, digest


def reconcile_event(data):
    return data in ({"action": "reconcile"}, {"action": "reconcile", "profile": "epic-template"})


def metadata_origin_event(operation, data, *, journal=None, custody=None):
    if operation.get("kind") != "tick" or set(operation) != {"kind", "run_id"}:
        return data
    if reconcile_event(data) or data == {
        "action": "deliver",
        "operation": "migrate-client",
        "root": operation["run_id"],
    }:
        return None
    if journal is not None and custody:
        root = operation["run_id"]
        suffix = list(
            journal.connection.execute(
                "SELECT run_id,kind,data FROM events WHERE sequence<=? "
                "ORDER BY sequence DESC LIMIT 2",
                (custody["native_event_sequence"],),
            )
        )
        if (
            len(suffix) == 2
            and suffix[0][:2] == (root, "effect_attempt")
            and json.loads(suffix[0][2]) == {"operation": operation}
            and suffix[1][:2] == (root, "migration_reconciliation_observed")
        ):
            observation = json.loads(suffix[1][2])
            if (
                isinstance(observation, dict)
                and set(observation)
                == {"root", "source_checkpoint", "history_digest", "result_digest", "ancestors"}
                and observation["root"] == root
                and observation["history_digest"] == custody["history_digest"]
            ):
                return None
    return data


def _reader(journal, http, config):
    from scripts.aggregate import bindings, controller

    settings = controller.settings_checked(config)
    row = journal.connection.execute(
        "SELECT document FROM aggregate_client_binding WHERE id=1"
    ).fetchone()
    if row is None:
        raise PolicyError("Recovery source binding is missing")
    reader = SimpleNamespace(
        journal=journal,
        binding=bindings.checked(
            json.loads(row[0]), settings["policy"], settings["authority_project"]
        ),
        policy=settings["policy"],
        writer={
            "project_id": config["project_id"],
            "automation_id": config["recovery_store"]["owner"],
        },
    )
    summary, data, frames = bindings._authorize_client_history(reader, http)
    return reader, summary, data, frames


def _memory_matches(
    journal,
    data,
    actual,
    checkpoint,
    value,
    workers,
    brokers=(),
    read_helpers=(),
    contexts=None,
    historical_marks=(),
    *,
    config=None,
    http=None,
    profiles=None,
):
    from scripts.aggregate import bindings, broker_observation

    with tempfile.TemporaryDirectory(prefix="aggregate-recovery-compare-") as temporary:
        path = Path(temporary) / "native.sqlite3"
        path.write_bytes(data)
        native = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        db = sqlite3.connect(":memory:")
        try:
            journal.connection.backup(db)
            from .shutdown import recovery_matches

            if recovery_matches(journal, native, config, http, value, profiles=profiles):
                return []
            observed = {
                digest(json.loads(raw)): (root, json.loads(raw))
                for root, raw in native.execute(
                    "SELECT run_id,data FROM events WHERE kind='migration_reconciliation_observed'"
                )
            }
            operation = value["operation"]
            adoptions = broker_observation.adopted_metadata(
                db,
                native,
                operation,
                checkpoint,
                value["identity"],
                actual["events"]["last_sequence"],
            )
            known = {w["job"]: w for w in workers}
            verified_brokers = {(v["root"], v["key"]): v for v in brokers}
            legacy_rpc = _legacy_rpc_events(brokers)
            from .aggregate_recovery_reads import export_completion_tails

            export_tails = export_completion_tails(
                journal, db, native, brokers, actual["events"]["last_sequence"]
            )
            broker_steps = set()
            worker_steps, pending = {}, []
            context_steps = set()
            previous_tail = None
            for sequence, root, kind, raw in db.execute(
                "SELECT sequence,run_id,kind,data FROM events WHERE sequence>? ORDER BY sequence",
                (actual["events"]["last_sequence"],),
            ):
                item = json.loads(raw)
                imported = kind == "checkpoint_recovered" and item == {
                    "checkpoint": checkpoint,
                    "origin": value["identity"],
                }
                committed = (
                    kind == "migration_reconciliation_committed"
                    and set(item) == {"checkpoint", "observation_digest"}
                    and (
                        item["checkpoint"] == checkpoint or (root, digest(item)) in historical_marks
                    )
                    and item["observation_digest"] in observed
                    and observed[item["observation_digest"]][0] == root
                )
                tick = (
                    operation["kind"] == "tick"
                    and root == operation["run_id"]
                    and (
                        kind == "effect_not_started"
                        and item == {"operation": operation}
                        or kind == "checkpoint_ack_reconciled"
                        and item
                        == {
                            "checkpoint": checkpoint,
                            "origin": value["identity"],
                            "external_effect_started": False,
                        }
                    )
                )
                tick = tick or broker_observation.assigned_tick(
                    db, root, kind, item, operation, previous_tail, read_helpers, sequence
                )
                worker = False
                if kind in {"launch_reconciled", "session_created", "launched"} and root in known:
                    baseline = native.execute(
                        "SELECT state,version,pending_intent FROM runs WHERE id=?", (root,)
                    ).fetchone()
                    if baseline is None or item.get("intent") != baseline[2]:
                        raise PolicyError("Recovery worker tail has no original native intent")
                    step = {"launch_reconciled": 1, "session_created": 2, "launched": 3}[kind]
                    if step <= worker_steps.get(root, 0):
                        raise PolicyError("Recovery worker tail is repeated or out of order")
                    worker_steps[root] = step
                    identity = known[root]
                    if kind == "launch_reconciled":
                        requests = [
                            json.loads(v[0])
                            for v in native.execute(
                                "SELECT data FROM events WHERE run_id=? "
                                "AND kind='dispatch_request'",
                                (root,),
                            )
                            if json.loads(v[0]).get("intent") == baseline[2]
                        ]
                        local = db.execute(
                            "SELECT state,version,pending_intent FROM runs WHERE id=?", (root,)
                        ).fetchone()
                        if (
                            baseline[0] != "reconciling"
                            or len(requests) != 1
                            or local != (requests[0]["stage"], baseline[1] + 1, baseline[2])
                        ):
                            raise PolicyError("Recovery worker tail changed its original state")
                        worker = (
                            item == {"intent": baseline[2]}
                            and identity.get("not_started") is not True
                            or (
                                identity.get("original_receipt") is True
                                and requests[0]["request"].get("continuation") is not None
                                and item == {"intent": baseline[2], "original_receipt": True}
                            )
                            or (
                                identity.get("not_started") is True
                                and identity.get("session_id") is None
                                and item == {"intent": baseline[2], "not_started": True}
                            )
                        )
                        if worker:
                            # Only the comparison copy is normalized. The live
                            # journal keeps its actual recovered state/version.
                            db.execute(
                                "UPDATE runs SET state=?,version=? WHERE id=?",
                                (*baseline[:2], root),
                            )
                    elif kind == "session_created":
                        worker = item == {
                            "intent": baseline[2],
                            "session_id": identity["session_id"],
                        } and not any(
                            json.loads(v[0]).get("intent") == baseline[2]
                            for v in native.execute(
                                "SELECT data FROM events WHERE run_id=? AND kind='session_created'",
                                (root,),
                            )
                        )
                    else:
                        worker = (
                            set(item) == {"intent", "session_id", "turn_id", "at"}
                            and all(item[k] == identity[k] for k in ("session_id", "turn_id"))
                            and type(item["at"]) in (int, float)
                            and math.isfinite(item["at"])
                            and item["at"] > 0
                        )
                helper = (
                    kind
                    in {
                        "broker_rpc_started",
                        "broker_rpc_intent",
                        "aggregate_context_http_authorized",
                    }
                    or kind == "broker_rpc_queued"
                    and set(item) in ({"key", "item_id"}, {"key", "item_id", "causal_receipt"})
                ) and (root, digest(item)) in read_helpers
                legacy = (root, sequence, kind, digest(item)) in legacy_rpc
                context = False
                if kind == "epic_context_acknowledged":
                    identity = (root, digest(item))
                    context = (
                        identity in (contexts or {})
                        and contexts[identity] < sequence
                        and identity not in context_steps
                    )
                    context_steps.add(identity)
                broker = False
                if kind == "broker_done" and (root, item.get("key")) in verified_brokers:
                    from scripts.aggregate import writes

                    identity = (root, item["key"])
                    descriptors = {
                        digest(op): op
                        for (body,) in native.execute(
                            "SELECT data FROM events WHERE run_id=? AND kind='effect_attempt'",
                            (root,),
                        )
                        if (op := json.loads(body).get("operation", {})).get("kind") == "broker"
                        and op.get("key") == item["key"]
                    }
                    proof = verified_brokers[identity]
                    broker = (
                        identity not in broker_steps
                        and len(descriptors) == 1
                        and proof["operation_digest"] in descriptors
                        and (
                            set(item) == {"key", "identity", "result"}
                            or set(item) == {"key", "identity", "result", "operation"}
                            and item["operation"]
                            in {
                                "jira_projection_transition",
                                "jira_export_create",
                                "jira_export_link",
                            }
                            and descriptors[proof["operation_digest"]]["operation"]
                            == item["operation"]
                        )
                        and item["identity"]
                        == writes.identity(root, descriptors[proof["operation_digest"]])
                        and not any(
                            json.loads(v[0]).get("key") == item["key"]
                            for v in native.execute(
                                "SELECT data FROM events WHERE run_id=? AND kind='broker_done'",
                                (root,),
                            )
                        )
                    )
                    if broker:
                        broker_steps.add(identity)
                projection = False
                if kind == "jira_projection_done":
                    name = "jira:projection:" + str(item.get("key"))
                    proof = verified_brokers.get((root, name), {})
                    evidence = proof.get("evidence", {})
                    projection = (
                        evidence.get("status") == "historically_projected"
                        and evidence.get("attribution") == "original_response_and_recorded_readback"
                        and item
                        == {
                            "key": name.removeprefix("jira:projection:"),
                            "observed": evidence.get("observed"),
                            "attribution": "original_response_and_readback",
                        }
                        and any(
                            digest(op) == proof.get("operation_digest")
                            and op.get("key") == name
                            and op.get("operation") == "jira_projection_transition"
                            for (body,) in native.execute(
                                "SELECT data FROM events WHERE run_id=? AND kind='effect_attempt'",
                                (root,),
                            )
                            if (op := json.loads(body).get("operation", {})).get("kind") == "broker"
                        )
                    )
                provisional = (
                    kind == "migration_reconciliation_observed"
                    and isinstance(item, dict)
                    and set(item)
                    == {"root", "source_checkpoint", "history_digest", "result_digest", "ancestors"}
                    and item["root"] == root
                    and item["source_checkpoint"] == checkpoint
                )
                if provisional:
                    pending.append(item)
                interrupted_tick = (
                    bool(pending)
                    and root == pending[-1]["root"]
                    and item == {"operation": {"kind": "tick", "run_id": root}}
                    and (
                        kind == "effect_attempt"
                        or kind == "effect_not_started"
                        and previous_tail == (root, "effect_attempt", item)
                    )
                )
                unsent_prompt = False
                if (
                    kind in {"effect_attempt", "effect_not_started"}
                    and known.get(root, {}).get("prompt_not_started") is True
                ):
                    baseline = native.execute(
                        "SELECT pending_intent FROM runs WHERE id=?", (root,)
                    ).fetchone()
                    expected = (
                        {"operation": {"kind": "prompt", "run_id": root, "intent": baseline[0]}}
                        if baseline and baseline[0]
                        else None
                    )
                    following = db.execute(
                        "SELECT run_id,kind,data FROM events WHERE sequence>? "
                        "ORDER BY sequence LIMIT 1",
                        (sequence,),
                    ).fetchone()
                    unsent_prompt = (
                        expected is not None
                        and item == expected
                        and (
                            kind == "effect_not_started"
                            and previous_tail == (root, "effect_attempt", item)
                            or kind == "effect_attempt"
                            and following is not None
                            and following[:2] == (root, "effect_not_started")
                            and json.loads(following[2]) == item
                        )
                    )
                if not (
                    imported
                    or committed
                    or tick
                    or worker
                    or helper
                    or legacy
                    or context
                    or broker
                    or projection
                    or sequence in export_tails
                    or provisional
                    or interrupted_tick
                    or unsent_prompt
                    or sequence in adoptions
                    or (root, sequence, digest(item)) in read_helpers
                ):
                    raise PolicyError("Recovery local state differs from current native custody")
                previous_tail = (root, kind, item)
            if len(pending) > 100 or len({digest(p) for p in pending}) != len(pending):
                raise PolicyError("Recovery observation tail is incomplete or repeated")
            db.execute("DELETE FROM events WHERE sequence>?", (actual["events"]["last_sequence"],))
            sequence = native.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='events'"
            ).fetchone()
            bindings._comparison_event_sequence(db, sequence[0] if sequence is not None else None)
            db.commit()
            if (
                bindings._client_journal_witness(SimpleNamespace(connection=db))
                != actual["journal"]
            ):
                raise PolicyError("Recovery local journal is incomplete or contradictory")
            return pending
        finally:
            native.close()
            db.close()


def _legacy_rpc_events(brokers):
    return {
        (v["root"], e["sequence"], e["kind"], e["digest"])
        for v in brokers
        if v["evidence"].get("kind") == "original_legacy_broker"
        for e in v["evidence"]["receipt_events"]
    }


def _read_helper_tails(config, journal, http, profiles, sequence, key, artifacts, brokers=()):
    from scripts.aggregate import broker_observation

    from .aggregate_recovery_reads import (
        approved_read_code,
        legacy_projection_tails,
        queued_read_run,
        read_request,
        verify_read_code,
    )
    from .integration_refusals import recovery_tails
    from .namespace_client import pending as context_pending
    from .namespace_client import recovery_request
    from .native_broker import MARKER, NativeGithubApp, ScriptTransport, encode_request
    from .recovery import root_profile
    from .recovery_clients import observation_client

    verified = recovery_tails(config, journal, http, profiles, sequence, key, artifacts)
    verified.update(legacy_projection_tails(config, journal, profiles, sequence))
    contexts, context_reads, context_writes = {}, {}, {}
    rows = journal.connection.execute(
        "SELECT sequence,run_id,data FROM events WHERE sequence>? AND kind='broker_rpc_started'",
        (sequence,),
    ).fetchall()
    queues = journal.connection.execute(
        "SELECT sequence,run_id,data FROM events WHERE sequence>? AND kind='broker_rpc_queued'",
        (sequence,),
    ).fetchall()
    queues = [
        (seq, root, raw)
        for seq, root, raw in queues
        if set(json.loads(raw)) in ({"key", "item_id"}, {"key", "item_id", "causal_receipt"})
    ]
    if len({(root, digest(json.loads(raw))) for _, root, raw in queues}) != len(queues):
        raise PolicyError("Recovery read helper queue receipt is repeated")
    if len(rows) > 100 or len(queues) > 100:
        raise PolicyError("Recovery read helper history exceeds its bound")
    if rows or queues:
        prefix = sqlite3.connect(":memory:")
        try:
            journal.connection.backup(prefix)
            prefix.execute("DELETE FROM events WHERE sequence>?", (sequence,))
            operations = context_pending(SimpleNamespace(connection=prefix))
        finally:
            prefix.close()
        for operation in operations:
            root = operation["run_id"]
            profile = root_profile(config, journal, root, profiles)
            actual, request, body, reference = recovery_request(
                profile, journal, operation, key=key, artifacts=artifacts
            )
            context_reads.setdefault((root, digest(request)), []).append(
                (actual, request, operation, body, reference)
            )
            context_writes.setdefault(root, []).append(
                (actual, request, operation, body, reference)
            )
    legacy_rpc = _legacy_rpc_events(brokers)
    for helper_sequence, root, raw, kind in [
        *((seq, root, raw, "broker_rpc_started") for seq, root, raw in rows),
        *((seq, root, raw, "broker_rpc_queued") for seq, root, raw in queues),
    ]:
        original = json.loads(raw)
        if (kind == "broker_rpc_queued" and (root, digest(original)) in verified) or (
            root,
            helper_sequence,
            kind,
            digest(original),
        ) in legacy_rpc:
            continue
        profile = root_profile(config, journal, root, profiles)
        if "aggregate_admission" not in profile and (
            original.get("mutation") is True or kind == "broker_rpc_queued"
        ):
            from .aggregate_recovery_legacy import pending

            legacy = pending(profile, journal, http, root, original, sequence, key, artifacts)
            if legacy is not None:
                verified.update(legacy)
                continue
        if (
            original.get("mutation") is True
            or kind == "broker_rpc_queued"
            and "causal_receipt" in original
        ):
            broker_observation.assigned_mutation(
                config, journal, http, profiles, sequence, root, original, key, artifacts
            )
            verified.add((root, digest(original)))
            continue
        actual = profile
        if (
            profile.get("epic_delivery")
            and journal.events(root)[0]["data"].get("purpose") == "epic"
        ):
            row = journal.connection.execute(
                "SELECT document FROM epics WHERE run_id=?", (root,)
            ).fetchone()
            if row is not None and json.loads(row[0]).get("final_pr"):
                actual = _publication_profile(profile, journal, root, key)
        item = original
        if kind == "broker_rpc_queued":
            remote = queued_read_run(
                profile,
                journal,
                http,
                root,
                original,
                sequence,
                key,
                [actual, *(entry[0] for entry in context_writes.get(root, []))],
            )
            item = {"key": original["key"], "remote_run": remote, "mutation": False}
        if set(item) != {"key", "remote_run", "mutation"} or item["mutation"] is not False:
            raise PolicyError("Recovery tail cannot add an external mutation")
        remote = item["remote_run"]
        if not isinstance(remote, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", remote):
            raise PolicyError("Recovery read helper identity differs")
        context = context_reads.get((root, item["key"]), [])
        typed = None
        if not context:
            from .aggregate_recovery_reads import context_write_tail, integration, target_read

            transfer = context_write_tail(
                profile,
                journal,
                http,
                root,
                item,
                sequence,
                helper_sequence,
                context_writes.get(root, []),
                key,
                artifacts,
                event={"sequence": helper_sequence, "kind": kind, "data": original},
            )
            if transfer:
                if verified.intersection(transfer[0]):
                    raise PolicyError("Recovery context transfer receipt is repeated")
                verified.update(transfer[0])
                contexts.update(transfer[1])
                continue
            typed = target_read(profile, journal, http, root, item, sequence, key)
            typed = typed or integration(
                config=profile,
                journal=journal,
                http=http,
                root=root,
                item=item,
                through=sequence,
                key=key,
                artifacts=artifacts,
            )
        if context:
            transport = ScriptTransport(context[0][0], http, journal, root, control_key=True)
        elif typed:
            transport = typed[0]
        else:
            client = observation_client(
                actual,
                journal,
                root,
                http=http,
                provided=None,
                control_key=key,
                artifacts=artifacts,
                canonical_config=profile,
            )._client
            if type(client) is not NativeGithubApp or type(client.http) is not ScriptTransport:
                raise PolicyError("Recovery read helper requires its pinned native broker")
            transport = client.http
        approved_ref = approved_read_code(transport)
        if typed:
            _, row, request = typed
        else:
            row, _ = http.request("GET", transport.path + "/runs/" + remote)
            request = (row.get("item") or {}).get("event", {}).get("data") or {}
            if not context:
                request = read_request(request)
        if context:
            if request != encode_request(
                context[0][1], compress=profile.get("broker_compress_requests", False)
            ):
                raise PolicyError("Recovery context helper request differs")
            request = context[0][1]
        verify_read_code(transport, row.get("code_ref"), approved_ref)
        if (
            row.get("id") != remote
            or row.get("automation_id") != transport.binding["automation_id"]
            or row.get("status")
            not in {"succeeded", "failed", "cancelled", "running", "queued", "waiting"}
            or set(request) != {"method", "path", "payload"}
            or request.get("method") != "GET"
            or not (context or typed)
            and request.get("payload") is not None
            or not isinstance(request.get("path"), str)
            or not request["path"].startswith("/repos/" + profile["repository"] + "/")
            or digest(request) != item["key"]
        ):
            raise PolicyError("Recovery read helper producer or request differs")
        complete = row.get("status") == "succeeded" and row.get("output_cut") is False
        lines = (
            [
                line[len(MARKER) :]
                for line in row.get("output_tail", "").splitlines()
                if line.startswith(MARKER)
            ]
            if complete
            else []
        )
        if complete and len(lines) != 1:
            raise PolicyError("Recovery read helper result is incomplete")
        try:
            result = json.loads(lines[0]) if complete else None
        except ValueError as exc:
            raise PolicyError("Recovery read helper JSON cannot be decoded") from exc
        if complete and (
            not isinstance(result, dict)
            or result.get("request_digest") != item["key"]
            or type(result.get("status")) is not int
        ):
            raise PolicyError("Recovery read helper response differs")
        if context and result is not None and 200 <= result["status"] < 300:
            from .epic_namespace import checked_receipt

            for _, _, operation, body, reference in context:
                complete = checked_receipt(result["body"], body, key)
                payload = operation["payload"]
                index = payload["index"]
                if complete or (
                    index is not None
                    and result["body"]["body"]["parts"].get(str(index))
                    == reference["part_digests"][index]
                ):
                    ack = {
                        "operation_digest": digest(operation),
                        "context_digest": payload["context_digest"],
                        "role": payload["role"],
                        "index": index,
                        "observed": True,
                        "repository_mutation": False,
                    }
                    identity = (root, digest(ack))
                    contexts[identity] = min(
                        contexts.get(identity, helper_sequence), helper_sequence
                    )
        identity = (root, digest(original))
        if identity in verified:
            raise PolicyError("Recovery read helper receipt is repeated")
        verified.add(identity)
        queues = [
            json.loads(raw)
            for (raw,) in journal.connection.execute(
                "SELECT data FROM events WHERE run_id=? AND kind='broker_rpc_queued' "
                "AND sequence>? AND sequence<?",
                (root, sequence, helper_sequence),
            )
            if json.loads(raw).get("key") == item["key"]
            and json.loads(raw).get("item_id") == row.get("item_id")
        ]
        if len(queues) > 1:
            raise PolicyError("Recovery read helper queue receipt is repeated")
        if queues:
            queue = queues[0]
            if (
                set(queue) != {"key", "item_id"}
                or not isinstance(queue["item_id"], str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", queue["item_id"])
                or (row.get("item") or {}).get("id") != queue["item_id"]
            ):
                raise PolicyError("Recovery read helper queued item differs")
            verified.add((root, digest(queue)))
    return verified, contexts


def _snapshot_observations(config, journal, http, profiles, through, key, artifacts):
    tail = journal.connection.execute(
        "SELECT 1 FROM events WHERE sequence>? "
        "AND (kind IN ('launch_reconciled','session_created','launched') "
        "OR kind IN ('effect_attempt','effect_not_started') "
        "AND json_extract(data,'$.operation.kind')='prompt') LIMIT 1",
        (through,),
    ).fetchone()
    workers = _worker_observations(config, journal, http, profiles, []) if tail else []
    completed = journal.connection.execute(
        "SELECT 1 FROM events WHERE sequence>? "
        "AND kind IN ('broker_done','jira_projection_done','epic_tick') LIMIT 1",
        (through,),
    ).fetchone()
    brokers = (
        _completed_broker_observations(config, journal, http, profiles, key, artifacts)
        if completed
        else []
    )
    read_helpers, contexts = _read_helper_tails(
        config,
        journal,
        http,
        profiles,
        through,
        key,
        artifacts,
        brokers,
    )
    return workers, brokers, read_helpers, contexts


def checked_snapshot(
    journal, http, config, checkpoint, value, *, profiles=None, control_key=None, artifacts=None
):
    from scripts.aggregate import bindings

    reader, summary, data, frames = _reader(journal, http, config)
    if summary["checkpoint"] != checkpoint or summary["checkpoint_identity"] != value["identity"]:
        raise PolicyError("Recovery must use the current authenticated source checkpoint")
    actual = bindings._source_journal_custody(
        data, reader.policy, reader.binding["authority"]["project_id"]
    )
    workers, brokers, read_helpers, contexts = _snapshot_observations(
        config,
        journal,
        http,
        profiles,
        actual["events"]["last_sequence"],
        control_key,
        artifacts,
    )
    pending = _memory_matches(
        journal,
        data,
        actual,
        checkpoint,
        value,
        workers,
        brokers,
        read_helpers,
        contexts,
        _historical_marks(journal, reader, frames, actual["events"]["last_sequence"]),
        config=config,
        http=http,
        profiles=profiles,
    )
    return {
        "native_event_sequence": actual["events"]["last_sequence"],
        "pending_observations": pending,
        "checkpoint": checkpoint,
        "identity": value["identity"],
        "history_digest": digest([f["document"] for f in frames]),
    }


def _writer(http, reader, current_identity):
    from scripts.aggregate import origin

    from .decision_handoff import person_run

    if current_identity is None:
        raise PolicyError("Recovery requires its calling executor identity")
    source = reader.migration_custody["source"]
    path = "/api/automations/" + source["automation_id"]
    row, _ = http.request("GET", path)
    run, _ = http.request("GET", path + "/runs/" + str(row.get("running_run_id")))
    attempts = run.get("attempts") or []
    if not attempts:
        raise PolicyError("Recovery needs its active native attempt")
    native = {
        "automation_id": source["automation_id"],
        "run_id": run["id"],
        "attempt_id": attempts[-1]["id"],
    }
    if native != current_identity:
        raise PolicyError("Recovery native attempt differs")
    event = (run.get("item") or {}).get("event", {}).get("data") or {}
    allowed = (
        event.get("action") == "reconcile"
        or (event.get("action") == "ticket" and event.get("operation") == "review-findings")
        or (
            event.get("action") in {"ticket", "epic"}
            and event.get("operation") in {"cancel", "drain"}
        )
        or (
            event.get("action") in {"ticket", "epic", "mcp-pilot"}
            and event.get("operation")
            in {
                "start",
                "start-jira",
                "resume",
                "tick",
                "projection-apply",
                "refresh-final-target",
            }
        )
        or (
            event.get("action") == "investigate"
            and event.get("operation")
            in {
                "prepare",
                "status",
                "tick",
                "checkpoint-hold",
                "pause",
                "resume",
                "repair",
                "evidence",
                "decision-preview",
                "approve-decision",
            }
            and (
                event.get("operation") not in {"tick", "recovery-hold", "checkpoint-hold"}
                or event.get("live") is True
            )
        )
        or event.get("action") == "deliver"
        and event.get("live") is True
    )
    if not allowed:
        raise PolicyError("Recovery needs its normal reconcile/start event")
    writer = {"project_id": source["project_id"], **native}
    origin.current_source(http, path, source, writer)
    person_run(http, native, event, recoverable=True)
    return native


def _ancestors(journal, reader, frames, http):
    from scripts.aggregate import bindings

    ancestors, registry = {}, reader.migration_custody["source"]
    for frame in frames:
        capture = bindings.source_upgrade_checked(registry["source_upgrade"], registry)
        producer = capture["producer"]
        identity = {k: producer["writer"][k] for k in ("automation_id", "run_id", "attempt_id")}
        if (
            bindings._source_producer(http, capture["source"], identity, producer["code_ref"])
            != producer
        ):
            raise PolicyError("Recovery predecessor producer differs")
        run, _ = http.request(
            "GET", "/api/automations/" + identity["automation_id"] + "/runs/" + identity["run_id"]
        )
        if (
            digest(run.get("attempts")) != producer["attempts_digest"]
            or run.get("code_ref") != producer["code_ref"]
            or run.get("status") != producer["status"]
            or run.get("id") != identity["run_id"]
            or run.get("automation_id") != identity["automation_id"]
        ):
            raise PolicyError("Recovery predecessor attempts moved")
        root = frame["document"]["root"]
        ancestors[identity["run_id"]] = {
            "kind": "source",
            "automation_id": identity["automation_id"],
            "run_id": identity["run_id"],
            "attempt_ids": [a["id"] for a in run["attempts"]],
            "root": root,
            "config_digest": journal.get(root)["config_digest"],
            "migration_id": frame["document"]["migration_id"],
            "capture_digest": digest(capture),
            "original_checkpoint": capture["store"]["checkpoint"],
            "source_code_ref": producer["code_ref"],
        }
        registry = capture["source"]
    return ancestors


def _controller_ancestors(journal, reader, frames, http, current):
    from scripts.aggregate.ledger import root_id
    from scripts.aggregate.native_state import identity

    owner = reader.writer["automation_id"]
    path = "/api/automations/" + owner + "/runs"
    history, _ = http.request("GET", path + "?limit=100")
    if any(history.get(k) for k in ("has_more", "next_cursor", "next_page", "next")):
        raise PolicyError("Recovery metadata history is incomplete")
    rows = history.get("runs") or []
    if not rows or rows[0]["id"] != current["run_id"] or len({r["id"] for r in rows}) != len(rows):
        raise PolicyError("Recovery metadata history repeats a run")
    known = {f["document"]["approval"]["code_ref"]: f["document"] for f in frames}
    if len(known) != len(frames):
        raise PolicyError("Recovery metadata code lineage is ambiguous")
    found = {}
    for row in rows:
        if row["id"] == current["run_id"]:
            continue
        run, _ = http.request("GET", path + "/" + row["id"])
        item = run.get("item") or {}
        event = item.get("event") or {}
        data = event.get("data") or {}
        if run.get("automation_id") != owner or run.get("id") != row["id"]:
            raise PolicyError("Recovery metadata owner differs")
        if not isinstance(data, dict):
            continue
        migration = (
            set(data) == {"action", "operation", "root"}
            and data.get("action") == "deliver"
            and data.get("operation") == "migrate-client"
            and root_id(data.get("root"))
        )
        recovery = reconcile_event(data) and (run.get("started_by") or {}).get("kind") == "person"
        if not (
            run.get("code_ref") in known
            and (migration or recovery)
            and item.get("source") == "manual"
            and event.get("type") == "lap.automation.manual"
        ):
            continue
        frame = known[run["code_ref"]]
        root = frame["root"]
        attempts = run.get("attempts") or []
        if not identity(run.get("id"), "run") or any(
            not identity(a.get("id"), "att") for a in attempts
        ):
            raise PolicyError("Recovery metadata attempt identity differs")
        if (
            run.get("status") not in {"succeeded", "failed", "cancelled"}
            or len(attempts) not in {1, 2}
            or any(
                a.get("n") != n or a.get("status") not in {"succeeded", "failed", "cancelled"}
                for n, a in enumerate(attempts, 1)
            )
        ):
            raise PolicyError("Recovery metadata attempt is not terminal")
        denied = {}
        if migration and data["root"] != root:
            from .aggregate_migration import rejection

            denied = {"no_dispatch": rejection(run, data, frame)}
        found[run["id"]] = {
            "kind": "metadata" if migration else "recovery",
            **denied,
            "automation_id": owner,
            "run_id": run["id"],
            "attempt_ids": [a["id"] for a in attempts],
            "root": root,
            "config_digest": journal.get(root)["config_digest"],
            "migration_id": frame["migration_id"],
            "capture_digest": frame["capture_digest"],
            "source_code_ref": run["code_ref"],
            "native_event_digest": digest(event),
        }
    return found


def _checkpoint_ancestors(
    config,
    journal,
    reader,
    frames,
    http,
    current,
    downloaded,
    known,
    native_sequence,
    profiles,
    key,
):
    from scripts.aggregate import bindings, origin

    from .config import config_digest
    from .epic_templates import Registry
    from .recovery import checkpoint_origin_checked, checkpoint_origin_profile, root_profile

    source = reader.migration_custody["source"]
    current_pin = {
        "schema_version": "aggregate-source-pin/v1",
        **{k: source[k] for k in ("project_id", "automation_id", "approved_digest")},
        "policy_digest": digest(reader.policy),
    }
    found = {}
    for root, sequence, raw in journal.connection.execute(
        "SELECT run_id,sequence,data FROM events "
        "WHERE kind='migration_reconciliation_observed' AND sequence<=? ORDER BY sequence",
        (native_sequence,),
    ).fetchall():
        event = {
            "kind": "migration_reconciliation_observed",
            "sequence": sequence,
            "data": json.loads(raw),
        }
        for fact in event["data"]["ancestors"]:
            if (
                fact.get("kind") != "checkpoint"
                or fact["run_id"] in known
                or fact["run_id"] in found
            ):
                continue
            path = "/api/automations/" + fact["automation_id"]
            run, _ = http.request("GET", path + "/runs/" + fact["run_id"])
            if (
                run.get("id") != fact["run_id"]
                or run.get("automation_id") != source["automation_id"]
                or run.get("code_ref") != fact["source_code_ref"]
                or fact["writer"]
                != {
                    "project_id": source["project_id"],
                    **{k: fact[k] for k in ("automation_id", "run_id", "attempt_id")},
                }
                or fact["attempt_id"] not in fact["attempt_ids"]
                or not any(
                    frame["document"]["migration_id"] == fact["migration_id"]
                    and frame["document"]["capture_digest"] == fact["capture_digest"]
                    and frame["document"]["approval"]["code_ref"] == fact["source_code_ref"]
                    for frame in frames
                )
                or digest(run.get("attempts")) != fact["native_attempts_digest"]
                or digest((run.get("item") or {}).get("event")) != fact["native_event_digest"]
                or [a["id"] for a in run.get("attempts", [])] != fact["attempt_ids"]
                or run.get("status") not in {"succeeded", "failed", "cancelled"}
            ):
                raise PolicyError("Recovery checkpoint producer changed after observation")
            historical = bindings.source_event_history(
                journal,
                http,
                reader.policy,
                reader.binding["authority"]["project_id"],
                fact["source_pin"],
                fact["writer"],
                root,
                event,
            )
            if not historical:
                if fact["source_pin"] != current_pin:
                    raise PolicyError("Recovery checkpoint source pin differs")
                origin.current_source(http, path, source, fact["writer"], allow_inactive=True)
            if journal.get(fact["root"])["config_digest"] != fact["config_digest"]:
                raise PolicyError("Recovery checkpoint admission differs")
            found[fact["run_id"]] = fact
    checkpoint, value = downloaded
    identity = value["identity"]
    if (
        identity["run_id"] in known
        or identity["run_id"] in found
        or identity["run_id"] == current["run_id"]
    ):
        return found
    profile = checkpoint_origin_profile(config, downloaded, profiles)
    prior, data, attempts, _ = checkpoint_origin_checked(
        profile,
        value,
        http,
        source_history=config,
    )
    item = prior.get("item") or {}
    if (
        identity["automation_id"] != source["automation_id"]
        or (prior.get("started_by") or {}).get("kind") != "person"
        or item.get("source") != "manual"
        or (item.get("event") or {}).get("type") != "lap.automation.manual"
        or any(
            a.get("n") != n or a.get("status") not in {"succeeded", "failed", "cancelled"}
            for n, a in enumerate(attempts, 1)
        )
    ):
        raise PolicyError("Recovery checkpoint needs its terminal native manual producer")
    writer = {"project_id": source["project_id"], **identity}
    origin.current_source(
        http,
        "/api/automations/" + source["automation_id"],
        source,
        writer,
        allow_inactive=True,
    )
    root = value["operation"]["run_id"]
    actual = root_profile(config, journal, root, profiles)
    if config_digest(actual) != value["config_digest"]:
        raise PolicyError("Recovery checkpoint profile differs from its admitted root")
    if isinstance(profiles, Registry):
        event = metadata_origin_event(
            value["operation"],
            data,
            journal=journal,
            custody={
                "native_event_sequence": native_sequence,
                "history_digest": digest([f["document"] for f in frames]),
            },
        )
        profiles.validate_checkpoint(journal, value, origin_event=event, control_key=key)
    frame = frames[0]["document"]
    found[identity["run_id"]] = {
        "kind": "checkpoint",
        **identity,
        "writer": writer,
        "attempt_ids": [a["id"] for a in attempts],
        "root": root,
        "config_digest": value["config_digest"],
        "migration_id": frame["migration_id"],
        "capture_digest": frame["capture_digest"],
        "source_code_ref": prior["code_ref"],
        "native_event_digest": digest(item["event"]),
        "native_attempts_digest": digest(attempts),
        "source_pin": current_pin,
        "source_checkpoint": checkpoint,
    }
    return found


def validate_receipt(journal, receipt):
    if (
        receipt.get("external_effects_reconciled") is not True
        or receipt.get("external_mutations") != 0
    ):
        raise PolicyError("Ancestor recovery requires actual observations")
    root = receipt["root"]
    if journal.get(root)["config_digest"] != receipt["config_digest"]:
        raise PolicyError("Ancestor recovery profile differs")
    observation_root = receipt.get("observation_root", root)
    observed = [
        e
        for e in journal.events(observation_root)
        if e["kind"] == "migration_reconciliation_observed"
        and digest(e["data"]) == receipt.get("observation_digest")
    ]
    commits = [
        e
        for e in journal.events(observation_root)
        if e["kind"] == "migration_reconciliation_committed"
        and e["data"]
        == {
            "checkpoint": receipt["checkpoint"],
            "observation_digest": receipt.get("observation_digest"),
        }
    ]
    if len(observed) != 1 or len(commits) != 1 or commits[0]["sequence"] <= observed[0]["sequence"]:
        raise PolicyError("Ancestor recovery is detached from its real checkpoint")
    candidates = [a for a in observed[0]["data"]["ancestors"] if a["run_id"] == receipt["run_id"]]
    if len(candidates) != 1:
        raise PolicyError("Ancestor recovery observation differs")
    ancestor = candidates[0]
    if any(
        receipt.get(k) != ancestor[k]
        for k in ("automation_id", "attempt_ids", "root", "config_digest")
    ):
        raise PolicyError("Ancestor recovery identity differs")
    row = journal.connection.execute(
        "SELECT document FROM aggregate_client_binding_migrations WHERE migration_id=?",
        (ancestor["migration_id"],),
    ).fetchone()
    if row is None or json.loads(row[0])["capture_digest"] != ancestor["capture_digest"]:
        raise PolicyError("Ancestor recovery migration differs")


def _historical_marks(journal, reader, frames, through):
    from scripts.aggregate import bindings

    marks, registry = set(), reader.migration_custody["source"]
    for frame in frames:
        capture = bindings.source_upgrade_checked(registry["source_upgrade"], registry)
        if digest(capture) != frame["document"]["capture_digest"]:
            raise PolicyError("Recovery receipt capture differs from its approved migration")
        for root, raw in journal.connection.execute(
            "SELECT run_id,data FROM events WHERE kind='migration_reconciliation_observed' "
            "AND sequence<=?",
            (min(through, capture["events"]["last_sequence"]),),
        ):
            marker = {
                "checkpoint": capture["store"]["checkpoint"],
                "observation_digest": digest(json.loads(raw)),
            }
            marks.add((root, digest(marker)))
        registry = capture["source"]
    return marks


def _restore_receipt_commits(journal, state, ancestors, marks):
    from .recovery import validate_import_receipt
    from .store import Journal

    staged, probe = [], Journal(":memory:")
    try:
        journal.connection.backup(probe.connection)
        for run in sorted(ancestors):
            path = state / "reconciled" / (run + ".json")
            if not path.exists():
                continue
            previous = json.loads(path.read_text())
            try:
                validate_import_receipt(probe, previous)
                continue
            except PolicyError:
                if previous.get("schema_version") != "aggregate-ancestor-reconciliation/v1":
                    raise
            root = previous.get("observation_root", previous["root"])
            marker = {
                "checkpoint": previous["checkpoint"],
                "observation_digest": previous.get("observation_digest"),
            }
            present = any(
                e["kind"] == "migration_reconciliation_committed" and e["data"] == marker
                for e in probe.events(root)
            )
            if not present:
                if (root, digest(marker)) not in marks:
                    raise PolicyError("Recovery receipt ACK has no approved captured checkpoint")
                probe.record(root, "migration_reconciliation_committed", marker)
                staged.append((root, marker))
            validate_import_receipt(probe, previous)
    finally:
        probe.close()
    for root, marker in staged:
        journal.record(root, "migration_reconciliation_committed", marker)


def _save_receipts(journal, state, checkpoint, observation):
    from .cloud_hooks import save_receipt

    root = observation["root"]
    marker = {"checkpoint": checkpoint, "observation_digest": digest(observation)}
    if not any(
        e["kind"] == "migration_reconciliation_committed" and e["data"] == marker
        for e in journal.events(root)
    ):
        journal.record(root, "migration_reconciliation_committed", marker)
    folder = state / "reconciled"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for ancestor in observation["ancestors"]:
        receipt = {
            "schema_version": "aggregate-ancestor-reconciliation/v1",
            **{
                k: ancestor[k]
                for k in ("automation_id", "run_id", "attempt_ids", "root", "config_digest")
            },
            **marker,
            "observation_root": root,
            "external_effects_reconciled": True,
            "external_mutations": 0,
        }
        path = folder / (ancestor["run_id"] + ".json")
        if path.exists():
            from .recovery import validate_import_receipt

            previous = json.loads(path.read_text())
            validate_import_receipt(journal, previous)
            if any(
                previous.get(k) != receipt[k] for k in ("automation_id", "run_id", "attempt_ids")
            ):
                raise PolicyError("Existing ancestor receipt identity differs")
            continue
        validate_receipt(journal, receipt)
        save_receipt(path, receipt)


def _observations_settled(value):
    if isinstance(value, list):
        for item in value:
            _observations_settled(item)
    elif isinstance(value, dict):
        unresolved = {
            "blocked",
            "held",
            "unknown",
            "uncertain",
            "reconciling",
            "conflict",
            "needs_owner",
            "needs_configuration",
        }
        verdicts = [value.get(k) for k in ("state", "status")]
        if (
            value.get("attribution") == "unproven"
            or value.get("observed") is False
            or any(isinstance(v, str) and v in unresolved for v in verdicts)
            and any(k in value for k in ("kind", "reason", "reconciliation_writes"))
            or "session_id" in value
            and "turn_id" in value
            and value["turn_id"] is None
            and value.get("not_started") is not True
            and value.get("prompt_not_started") is not True
        ):
            raise PolicyError("External reconciliation remains unresolved")
        for key in ("workers", "broker", "continuations", "observations", "evidence"):
            if key in value:
                _observations_settled(value[key])


def _worker_observations(config, journal, http, profiles, recovered):
    from dataclasses import asdict

    from .domain import Selection
    from .platform import Collegium, WorkerBinding
    from .recovery import reconcile_workers, root_profile
    from .store import Journal

    class ReadOnly:
        origin, headers = http.origin, http.headers

        def request(self, method, *args, **kwargs):
            if method != "GET":
                raise PolicyError("Recovery worker observation cannot submit an action")
            return http.request(method, *args, **kwargs)

    platform = Collegium(ReadOnly())
    observed, known = [], set()
    for (job,) in journal.connection.execute(
        "SELECT id FROM runs WHERE pending_intent IS NOT NULL ORDER BY id"
    ).fetchall():
        intent = journal.get(job)["pending_intent"]
        events = journal.events(job)
        launches = [
            e["data"]
            for e in events
            if e["kind"] == "launched" and e["data"].get("intent") == intent
        ]
        if not launches and not any(
            e["kind"] in {"launch_reconciled", "session_created"}
            and e["data"].get("intent") == intent
            for e in events
        ):
            continue
        requests = [
            e["data"]["request"]
            for e in events
            if e["kind"] == "dispatch_request" and e["data"].get("intent") == intent
        ]
        if len(launches) > 1 or len(requests) != 1:
            raise PolicyError("Recovery known worker receipt is ambiguous")
        request = requests[0]
        profile = root_profile(config, journal, job, profiles)
        bindings = [
            WorkerBinding(**{**w, "selection": Selection(**w["selection"])})
            for w in profile.get("workers", {}).values()
        ]
        matches = [w for w in bindings if asdict(w) == request.get("binding")]
        if len(matches) != 1:
            raise PolicyError("Recovery known worker differs from its frozen profile")
        if not launches:
            # A failed observation can leave a strict launch prefix. Recheck the
            # original request on a disposable journal, using GETs only; this
            # must neither advance the live journal nor create a replacement.
            probe = Journal(":memory:")
            try:
                journal.connection.backup(probe.connection)
                partial = reconcile_workers(
                    profile, probe, ReadOnly(), run_ids=[job], profiles=profiles
                )
            finally:
                probe.close()
            if len(partial) != 1:
                raise PolicyError("Recovery partial worker has no exact native observation")
            observed.append({"job": job, **partial[0]})
            known.add((partial[0].get("session_id"), partial[0].get("turn_id")))
            continue
        binding = matches[0]
        selection = binding.selection
        args = {
            "binding": binding,
            "selection": selection,
            "prompt": request["prompt"],
            "execution_enabled": True,
        }
        if "size" in request:
            args["size"] = request["size"]
        if "session_effort" in request:
            args["session_owned_effort"] = True
        launch = platform.resume_dispatch(journal, job, **args)
        sid, tid = launch["session_id"], launch["turn_id"]
        turn = platform.observe(sid, tid)
        trace = turn.get("trace_id")
        if (
            turn.get("id") != tid
            or turn.get("session_id") != sid
            or not isinstance(trace, str)
            or not re.fullmatch(r"[a-f0-9]{32}", trace)
        ):
            raise PolicyError("Recovery known worker turn identity differs")
        history, _ = http.request("GET", "/session/" + sid + "/runtime_events/list")
        messages = [
            e
            for e in history.get("data", [])
            if e.get("type") == "user.message"
            and e.get("traceparent", "").split("-")[1:2] == [trace]
        ]
        if (
            history.get("has_more")
            or len(messages) != 1
            or "".join(
                p.get("text", "") for p in messages[0].get("content", []) if p.get("type") == "text"
            )
            != request["prompt"]
        ):
            raise PolicyError("Recovery known worker prompt trace differs")
        if (sid, tid) in known:
            raise PolicyError("Recovery worker turn belongs to multiple jobs")
        known.add((sid, tid))
        receipt_proof = {}
        if request.get("continuation") is not None:
            from scripts.aggregate.continuation_receipts import verify

            receipt = verify(journal, job, request, http)
            if receipt != {"intent": intent, "session_id": sid, "turn_id": tid}:
                raise PolicyError("Recovery continuation differs from its original receipt")
            receipt_proof = {"original_receipt": True}
        observed.append({"job": job, "session_id": sid, "turn_id": tid, **receipt_proof})
    # The lower recovery API reports only newly repaired launches. Replace those
    # deltas with freshly verified known launches so a repeat has the same proof.
    return [v for v in recovered if (v.get("session_id"), v.get("turn_id")) not in known] + observed


def _projection_history(journal, operation, done, proof):
    from scripts.aggregate.jira_projection import documents

    root = operation["run_id"]
    core_key = operation["key"].removeprefix("jira:projection:")
    docs = documents(journal, root, core_key)
    if len(docs) != 1:
        raise PolicyError("Recovery projection document is ambiguous")
    plan = docs[0]["operation"]["plan"]
    if done["result"] != {
        "issue_id": plan["issue"]["id"],
        "status_id": plan["target_status_id"],
        "transition_id": plan["transition"]["id"],
    }:
        raise PolicyError("Recovery completed projection result differs")
    events = journal.events(root)
    marks = [
        e for e in events if e["kind"] == "jira_projection_done" and e["data"]["key"] == core_key
    ]
    brokers = [e for e in events if e["kind"] == "broker_done" and e["data"] == done]
    replies = [
        e
        for e in events
        if e["kind"] == "jira_http_reply" and e["data"].get("identity") == done["identity"]
    ]
    if not marks and proof.get("status") != "conflict":
        return proof
    if len(marks) != 1 or len(brokers) != 1 or len(replies) != 1:
        raise PolicyError("Recovery historical projection lacks its original completion")
    mark = marks[0]
    observed = mark["data"].get("observed") or {}
    if (
        not replies[0]["sequence"] < brokers[0]["sequence"] < mark["sequence"]
        or mark["data"]
        != {"key": core_key, "observed": observed, "attribution": "original_response_and_readback"}
        or set(observed) != {"status_id", "updated"}
        or observed["status_id"] != plan["target_status_id"]
        or not isinstance(observed["updated"], str)
        or not observed["updated"]
        or proof.get("attribution") != "original_response_and_readback"
        or proof.get("plan_digest") != digest(plan)
    ):
        raise PolicyError("Recovery historical projection completion differs")
    return {
        **proof,
        "status": "historically_projected",
        "attribution": "original_response_and_recorded_readback",
        "observed": observed,
        "current": proof["observed"],
    }


def _publication_profile(profile, journal, root, key):
    if profile.get("epic_delivery") and journal.events(root)[0]["data"].get("purpose") == "epic":
        from .epic_profile import publication_config, publication_policy

        row = journal.connection.execute(
            "SELECT document FROM epics WHERE run_id=?", (root,)
        ).fetchone()
        if row is None:
            raise PolicyError("Recovery final epic document is missing")
        policy = publication_policy(
            profile, root, json.loads(row[0]), journal=journal, control_key=key
        )
        return publication_config(profile, policy)
    return profile


def _completed_context_observations(config, journal, http, profiles, key, artifacts):
    from .aggregate_recovery_reads import completed_contexts

    return completed_contexts(config, journal, http, profiles, key, artifacts)


def _completed_broker_observations(config, journal, http, profiles, key, artifacts):
    from scripts.aggregate import writes

    from .recovery import reconcile_broker, root_profile
    from .recovery_clients import observation_client

    observed = []
    for (root,) in journal.connection.execute("SELECT id FROM runs ORDER BY id").fetchall():
        events = journal.events(root)
        descriptors = {}
        for event in events:
            operation = event["data"].get("operation")
            if (
                event["kind"] == "effect_attempt"
                and isinstance(operation, dict)
                and operation.get("kind") == "broker"
            ):
                identity = (root, operation["key"])
                if (
                    operation["run_id"] != root
                    or identity in descriptors
                    and descriptors[identity] != operation
                ):
                    raise PolicyError("Recovery completed write identity is contradictory")
                descriptors[identity] = operation
        for (_, name), operation in sorted(descriptors.items()):
            done = [
                e["data"]
                for e in events
                if e["kind"] == "broker_done" and e["data"].get("key") == name
            ]
            if not done:
                continue
            if (
                len(done) != 1
                or done[0].get("identity") != writes.identity(root, operation)
                or done[0].get("operation", operation["operation"]) != operation["operation"]
            ):
                raise PolicyError("Recovery completed write has no exact original result")
            profile = root_profile(config, journal, root, profiles)
            if operation["operation"] in {"branch", "commit", "pr", "draft", "ready"}:
                canonical_profile = profile
                profile = _publication_profile(profile, journal, root, key)
                client = observation_client(
                    profile,
                    journal,
                    root,
                    http=http,
                    provided=None,
                    control_key=key,
                    artifacts=artifacts,
                    canonical_config=canonical_profile,
                )
                if "aggregate_admission" in profile:
                    proof = client.aggregate_observe(operation, done[0]["result"])
                else:
                    from .aggregate_recovery_legacy import verify

                    proof = verify(client, operation, done[0])
            elif operation["operation"] in {
                "epic_target_revision",
                "epic_target_probe_close",
            }:
                from .aggregate_recovery_reads import completed_target

                proof = completed_target(
                    profile,
                    journal,
                    http,
                    operation,
                    next(e for e in events if e["kind"] == "broker_done" and e["data"] == done[0]),
                    key,
                )
            else:
                proof = reconcile_broker(
                    profile,
                    journal,
                    None,
                    operation,
                    http=http,
                    control_key=key,
                    artifacts=artifacts,
                )
            if not isinstance(proof, dict) or not proof or proof.get("not_started") is True:
                raise PolicyError("Recovery completed write lacks positive native proof")
            if operation["operation"] == "epic_integration":
                from .aggregate_recovery_reads import completed_integration

                original = next(
                    e for e in events if e["kind"] == "broker_done" and e["data"] == done[0]
                )
                original_proof = completed_integration(
                    profile, journal, http, operation, original, proof, key, artifacts
                )
                if original_proof is not None:
                    proof = original_proof
            if operation["operation"] == "jira_projection_transition":
                proof = _projection_history(journal, operation, done[0], proof)
            if (
                operation["operation"] in {"jira_export_create", "jira_export_link"}
                and proof.get("result") != done[0]["result"]
            ):
                raise PolicyError("Recovery completed Jira result differs from original response")
            _observations_settled(proof)
            observed.append(
                {
                    "root": root,
                    "key": name,
                    "operation_digest": digest(operation),
                    "evidence": proof,
                }
            )
    return observed


def _observation_digest(result):
    value = copy.deepcopy(result)
    for broker in (value or {}).get("broker", []):
        proof = broker.get("evidence", {})
        if proof.get("kind") != "jira_projection":
            continue
        if proof.get("status") == "historically_projected":
            proof.pop("current", None)
        elif proof.get("status") in {"projected", "already_projected"}:
            proof.get("observed", {}).pop("updated", None)
    return digest(value)


def _with_completed_observations(result, completed):
    if result is None:
        if not completed:
            return None
        result = {
            "mode": "adopted_journal",
            "workers": [],
            "continuations": [],
            "broker": [],
            "external_mutations": 0,
        }
    keys = {(value["root"], value["key"]) for value in completed}
    return {
        **result,
        "broker": [
            value for value in result.get("broker", []) if (value["root"], value["key"]) not in keys
        ]
        + completed,
    }


def _history_profile(config, native, profiles):
    if "aggregate_admission" in config:
        return config
    row = native.execute("SELECT document FROM aggregate_client_binding WHERE id=1").fetchone()
    if row is None:
        raise PolicyError("Migrated history lacks its source binding")
    binding = json.loads(row[0])
    scope = (
        "server",
        "project_id",
        "recovery_store",
        "repository",
        "repository_id",
        "github_connection_id",
        "broker_transport",
        "broker_reads",
        "broker_allow_paused_triggers",
        "broker_compress_requests",
    )
    candidates = {}
    for profile in (profiles or {}).values():
        settings = profile.get("aggregate_admission")
        if (
            settings
            and all(profile.get(k) == config.get(k) for k in scope)
            and digest(settings["policy"]) == binding["policy_digest"]
            and settings["policy"]["epoch"] == binding["epoch"]
            and settings["authority_project"] == binding["authority"]["project_id"]
        ):
            candidates.setdefault(digest(settings), profile)
    if len(candidates) != 1:
        raise PolicyError("Migrated history requires one installed aggregate policy in its scope")
    return next(iter(candidates.values()))


def reconcile_if_migrated(
    config, state, http, key, store, downloaded, *, profiles=None, current_identity=None
):
    from scripts.aggregate import bindings

    from .delivery import serial_lock
    from .recovery import (
        WriteAhead,
        adopt_pending_head,
        checkpoint_origin_profile,
        intended_execution,
        reconcile_existing,
        restore_checkpoint,
    )
    from .store import Journal

    if downloaded is None:
        if (Path(state) / "journal.sqlite3").exists():
            local = Journal(Path(state) / "journal.sqlite3")
            try:
                if bindings.has_client_history(local.connection):
                    raise PolicyError("Source migration has no authenticated native head")
            finally:
                local.close()
        return None
    checkpoint, value = downloaded
    with tempfile.TemporaryDirectory(prefix="aggregate-recovery-head-") as temporary:
        path = Path(temporary) / "native.sqlite3"
        path.write_bytes(base64.b64decode(value["journal"], validate=True))
        db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            if not bindings.has_client_history(db):
                if (Path(state) / "journal.sqlite3").exists():
                    local = Journal(Path(state) / "journal.sqlite3")
                    try:
                        if bindings.has_client_history(local.connection):
                            raise PolicyError(
                                "Source cutover is not native committed; resume migration"
                            )
                    finally:
                        local.close()
                return None
            config = _history_profile(config, db, profiles)
            native_sequence = db.execute("SELECT MAX(sequence) FROM events").fetchone()[0]
            native_journal = Journal(path)
            try:
                native_reader, _, _, _ = _reader(native_journal, http, config)
                current_identity = _writer(http, native_reader, current_identity)
            finally:
                native_journal.close()
        finally:
            db.close()
    state = Path(state)
    with serial_lock(state / "journal.sqlite3"):
        imported = not (state / "journal.sqlite3").exists()
        if imported:
            restore_checkpoint(
                config,
                state,
                store,
                http,
                None,
                checkpoint_data=downloaded,
                profiles=profiles,
                current_identity=current_identity,
                source_history=config,
            )
        journal = Journal(state / "journal.sqlite3")
        try:
            # The native head was authenticated above. An older local binding
            # cannot authenticate against a successor before that head is imported.
            adopted = adopt_pending_head(
                checkpoint_origin_profile(config, downloaded, profiles),
                journal,
                state / "artifacts",
                store,
                checkpoint_data=downloaded,
                profiles=profiles,
            )
            head_path = state / "checkpoint-head.json"
            local_head = json.loads(head_path.read_text()) if head_path.exists() else None
            fence_path = state / "cloud-fence.json"
            fence = json.loads(fence_path.read_text()) if fence_path.exists() else None
            if (
                not imported
                and not adopted
                and local_head != checkpoint
                and (not fence or fence["run_id"] != value["identity"]["run_id"])
            ):
                # Another executor can have published a newer signed head.
                # Use ordinary authenticated import (including its rollback guard)
                # before comparing local recovery tails with that snapshot.
                journal.close()
                restore_checkpoint(
                    config,
                    state,
                    store,
                    http,
                    None,
                    checkpoint_data=downloaded,
                    profiles=profiles,
                    current_identity=current_identity,
                    source_history=config,
                )
                imported = True
                journal = Journal(state / "journal.sqlite3")
            # A fresh import already authenticated the exact native snapshot
            # before its ordinary reconciliation appended local observations.
            custody = {"native_event_sequence": native_sequence, "pending_observations": []}
            if not imported:
                custody = checked_snapshot(
                    journal,
                    http,
                    config,
                    checkpoint,
                    value,
                    profiles=profiles,
                    control_key=key,
                    artifacts=state / "artifacts",
                )
            reader, _, _, frames = _reader(journal, http, config)
            writer = _writer(http, reader, current_identity)
            ancestors = _ancestors(journal, reader, frames, http)
            for rid, ancestor in _controller_ancestors(
                journal, reader, frames, http, writer
            ).items():
                ancestors.setdefault(rid, ancestor)
            ancestors.update(
                _checkpoint_ancestors(
                    config,
                    journal,
                    reader,
                    frames,
                    http,
                    writer,
                    downloaded,
                    ancestors,
                    custody["native_event_sequence"],
                    profiles,
                    key,
                )
            )
            result = reconcile_existing(
                config,
                journal,
                http,
                None,
                profiles=profiles,
                control_key=key,
                artifacts=state / "artifacts",
                broker_details=True,
            )
            completed = _completed_broker_observations(
                config, journal, http, profiles, key, state / "artifacts"
            )
            completed = (
                _completed_context_observations(
                    config, journal, http, profiles, key, state / "artifacts"
                )
                + completed
            )
            result = _with_completed_observations(result, completed)
            if result is not None:
                result["workers"] = _worker_observations(
                    config, journal, http, profiles, result.get("workers", [])
                )
            _observations_settled(result)
            _restore_receipt_commits(
                journal,
                state,
                ancestors,
                _historical_marks(journal, reader, frames, custody["native_event_sequence"]),
            )
            root = frames[0]["document"]["root"]
            observation = {
                "root": root,
                "source_checkpoint": checkpoint,
                "history_digest": digest([f["document"] for f in frames]),
                "result_digest": _observation_digest(result),
                "ancestors": [ancestors[k] for k in sorted(ancestors)],
            }
            pending = custody["pending_observations"]
            for provisional in pending:
                expected = {a["run_id"]: a for a in observation["ancestors"]}
                previous_ancestors = provisional["ancestors"]
                fields = [
                    k for k in observation if k != "ancestors" and provisional[k] != observation[k]
                ]
                if (
                    fields
                    or not isinstance(previous_ancestors, list)
                    or len({a["run_id"] for a in previous_ancestors}) != len(previous_ancestors)
                    or any(expected.get(a["run_id"]) != a for a in previous_ancestors)
                ):
                    raise PolicyError(
                        "Recovery uncommitted observation differs from fresh native facts: "
                        + ",".join(fields or ["ancestors"])
                    )
            previous = [
                e["data"]
                for e in journal.events(root)
                if e["kind"] == "migration_reconciliation_observed"
                and e["sequence"] <= custody["native_event_sequence"]
                and all(
                    e["data"].get(k) == observation[k]
                    for k in ("root", "history_digest", "result_digest", "ancestors")
                )
            ]
            if previous:
                # Native custody was checked before the fresh observation pass.
                _save_receipts(journal, state, checkpoint, previous[-1])
                return {
                    "mode": "migration_ancestors_reconciled",
                    "checkpoint": checkpoint,
                    "ancestor_runs": sorted(ancestors),
                    "observations": result,
                    "external_mutations": 0,
                    "duplicate": True,
                }
            if observation not in pending:
                journal.record(root, "migration_reconciliation_observed", observation)
            journal.before_effect = WriteAhead(
                intended_execution(config),
                journal,
                state / "artifacts",
                store,
                writer,
                profiles=profiles,
            ).save
            persisted = bindings.durable_tick(journal, root, writer)
            _, after, _, _ = _reader(journal, http, config)
            if after["checkpoint"] != persisted:
                raise PolicyError("Reconciliation checkpoint is not native committed")
            _save_receipts(journal, state, persisted, observation)
            return {
                "mode": "migration_ancestors_reconciled",
                "checkpoint": persisted,
                "ancestor_runs": sorted(ancestors),
                "observations": result,
                "external_mutations": 0,
            }
        finally:
            journal.close()


def _native_manual_event(config, http, identity, event):
    if (
        not isinstance(identity, dict)
        or set(identity) != {"automation_id", "run_id", "attempt_id"}
        or any(
            not isinstance(identity[k], str)
            or not re.fullmatch(prefix + r"_[A-Za-z0-9]+", identity[k])
            for k, prefix in (("automation_id", "aut"), ("run_id", "run"), ("attempt_id", "att"))
        )
    ):
        return None
    path = "/api/automations/" + identity["automation_id"]
    automation, _ = http.request("GET", path)
    if automation.get("project_id") != config["project_id"] or automation.get("status") != "paused":
        return None
    row, _ = http.request("GET", path + "/runs/" + identity["run_id"])
    actor, item = row.get("started_by") or {}, row.get("item") or {}
    if (
        row.get("id") != identity["run_id"]
        or row.get("automation_id") != identity["automation_id"]
        or row.get("status") not in {"running", "succeeded", "failed", "cancelled"}
        or actor.get("kind") != "person"
        or not isinstance(actor.get("id"), str)
        or not actor["id"].startswith("usr_")
        or item.get("source") != "manual"
        or (item.get("event") or {}).get("type") != "lap.automation.manual"
        or (item.get("event") or {}).get("data") != event
        or sum(
            a.get("id") == identity["attempt_id"]
            and a.get("status") in {"running", "succeeded", "failed", "cancelled"}
            for a in row.get("attempts") or []
        )
        != 1
    ):
        return None
    return row


def _original_control_code(config, http, identity, *, run=None):
    if (
        not isinstance(identity, dict)
        or set(identity) != {"automation_id", "run_id", "attempt_id"}
        or any(
            not isinstance(identity[k], str)
            or not re.fullmatch(prefix + r"_[A-Za-z0-9]+", identity[k])
            for k, prefix in (("automation_id", "aut"), ("run_id", "run"), ("attempt_id", "att"))
        )
    ):
        return None
    path = "/api/automations/" + identity["automation_id"]
    if run is None:
        automation, _ = http.request("GET", path)
        if (
            automation.get("project_id") != config["project_id"]
            or automation.get("status") != "paused"
        ):
            return None
        run, _ = http.request("GET", path + "/runs/" + identity["run_id"])
    ref = run.get("code_ref")
    if (
        run.get("id") != identity["run_id"]
        or run.get("automation_id") != identity["automation_id"]
        or run.get("status") not in {"running", "succeeded", "failed", "cancelled"}
        or sum(a.get("id") == identity["attempt_id"] for a in run.get("attempts") or []) != 1
        or not isinstance(ref, str)
        or not re.fullmatch(r"v[1-9][0-9]*", ref)
    ):
        return None
    code, _ = http.request("GET", path + "/code?version=" + ref[1:])
    current = code.get("current") or {}
    return (
        current.get("files")
        if type(current.get("version")) is int and current["version"] == int(ref[1:])
        else None
    )


def original_shutdown_binding(config, http, source, identity, event, automation):
    """Resolve a pending manual request through its original publisher and code."""
    row = _native_manual_event(config, http, identity, event)
    if row is None or identity["automation_id"] != automation:
        raise PolicyError("Control request has no original native person event")
    parent = _original_control_code(config, http, source)
    code = _original_control_code(config, http, identity, run=row)
    if not isinstance(parent, dict) or not isinstance(code, dict):
        raise PolicyError("Control request has no original native code")
    candidates = []
    for path, body in parent.items():
        if path.endswith("/control-plane.json"):
            binding = json.loads(body)
            if (
                isinstance(binding, dict)
                and binding.get("owner") == config["recovery_store"]["owner"]
                and binding.get("automation_id") == automation
                and binding.get("files_digest") == digest(code)
            ):
                candidates.append(binding)
    if len(candidates) != 1:
        raise PolicyError("Control request lacks its original native binding; reissue it")
    return candidates[0]


def _shutdown_request(config, http, document, root, *, source_identity=None):
    """Authenticate the original native manual command and its historical code."""
    try:
        base = {"root", "mode", "identity", "event", "binding"}
        if not isinstance(document, dict) or set(document) not in (
            base,
            base | {"source_identity"},
        ):
            return False
        identity, event, binding = (document[k] for k in ("identity", "event", "binding"))
        if (
            document["root"] != root
            or document["mode"] not in {"cancel", "drain"}
            or not isinstance(event, dict)
            or event.get("run_id") != root
            or event.get("operation") != document["mode"]
        ):
            return False
        owner = config["recovery_store"]["owner"]
        row = _native_manual_event(config, http, identity, event)
        if row is None:
            return False
        if binding is None:
            if "source_identity" in document:
                return False
            return identity["automation_id"] == owner and event.get("action") in {
                "ticket",
                "mcp-pilot",
                "epic",
            }
        if (
            not isinstance(binding, dict)
            or set(binding) != {"automation_id", "name", "owner", "files_digest"}
            or binding["owner"] != owner
            or binding["automation_id"] != identity["automation_id"]
            or event
            != {"action": "delivery-control", "operation": document["mode"], "run_id": root}
        ):
            return False
        original_source = document.get("source_identity", source_identity)
        if not isinstance(original_source, dict) or original_source.get("automation_id") != owner:
            return False
        parent = _original_control_code(config, http, original_source)
        code = _original_control_code(config, http, identity, run=row)
        if (
            not isinstance(parent, dict)
            or not isinstance(code, dict)
            or digest(code) != binding["files_digest"]
        ):
            return False
        return (
            sum(
                json.loads(body) == binding
                for path, body in parent.items()
                if path.endswith("/control-plane.json")
            )
            == 1
        )
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


def _target_control_stop(config, http, document, root, request):
    try:
        if (
            not isinstance(document, dict)
            or set(document) != {"event", "identity", "mode", "control"}
            or not request
            or not request.get("binding")
            or document["mode"] != request["mode"]
        ):
            return False
        event = document["event"]
        if (
            not isinstance(event, dict)
            or set(event)
            != {
                "action",
                "operation",
                "profile",
                "run_id",
                "hold_digest",
                "source_head",
                "target_head",
            }
            or any(
                event.get(k) != v
                for k, v in {
                    "action": "epic",
                    "operation": "refresh-final-target",
                    "profile": "epic-template",
                    "run_id": root,
                }.items()
            )
            or any(
                not isinstance(event[k], str)
                or not re.fullmatch(r"[a-f0-9]{" + str(n) + "}", event[k])
                for k, n in (("hold_digest", 64), ("source_head", 40), ("target_head", 40))
            )
        ):
            return False
        control = document["control"]
        parent = _original_control_code(config, http, document["identity"])
        return (
            document["identity"]["automation_id"] == config["recovery_store"]["owner"]
            and _native_manual_event(config, http, document["identity"], event) is not None
            and isinstance(parent, dict)
            and isinstance(control, dict)
            and set(control) == {"automation_id", "name", "owner", "files_digest"}
            and control["owner"] == config["recovery_store"]["owner"]
            and control["automation_id"] == request["binding"]["automation_id"]
            and sum(
                json.loads(body) == control
                for path, body in parent.items()
                if path.endswith("/control-plane.json")
            )
            == 1
        )
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


def shutdown_matches(journal, native, config, http, value, *, profiles=None):
    """Recognize a committed prefix of GET-only shutdown settlement replay.

    Both databases are disposable. No live events, claims or receipts change.
    A process can die between any two SQLite commits, without a Python error.
    """
    import json
    import math
    import tempfile
    from contextlib import contextmanager

    from scripts.aggregate import bindings

    from .artifacts import Artifacts
    from .epics import Epics
    from .recovery import root_profile
    from .shutdown import _begin, _fenced, _settle, record_request
    from .store import Journal
    from .transport import RemoteError

    if config is None or http is None:
        return False
    through = native.execute("SELECT COALESCE(MAX(sequence),0) FROM events").fetchone()[0]
    local = [
        (owner, kind, json.loads(data))
        for owner, kind, data in journal.connection.execute(
            "SELECT run_id,kind,data FROM events WHERE sequence>? ORDER BY sequence", (through,)
        )
    ]
    roots = {
        owner
        for owner, kind, data in local
        if kind in {"manual_shutdown_request", "manual_shutdown_phase", "epic_target_control_stop"}
    }
    if not roots:
        roots = {data.get("scope_root") for owner, kind, data in local if kind == "manual_shutdown"}
    if not roots:
        roots = {owner for owner, kind, data in local if kind == "resource_settlement"}
    if not roots:
        roots = {
            owner
            for owner, kind, data in local
            if kind == "aggregate_request_permanently_unsubmitted"
        }
    if not roots:
        roots = {
            owner
            for owner, kind, data in local
            if kind in {"aggregate_admission_step", "aggregate_admission_generation"}
            and data.get("key") in {"finish-root", "reserve"}
        }
    if len(roots) > 1:
        return False
    root = next(iter(roots)) if roots else value["operation"].get("run_id")
    if not isinstance(root, str):
        return False
    operation = {"kind": "tick", "run_id": root}

    class ReadOnly:
        origin = getattr(http, "origin", None)
        headers = getattr(http, "headers", {})

        def request(self, method, *args, **kwargs):
            if method != "GET":
                raise PolicyError("Recovery shutdown projection is read-only")
            return http.request(method, *args, **kwargs)

    class Matched(BaseException):
        pass

    expected, candidate = Journal(":memory:"), Journal(":memory:")
    try:
        native.backup(expected.connection)
        expected.readonly_projection = True
        journal.connection.backup(candidate.connection)
        # A tick has no model/repository side effect. Only its final exact
        # checkpoint markers are incidental to the pure metadata projection.
        last = candidate.connection.execute(
            "SELECT sequence,run_id,kind,data FROM events WHERE sequence>? "
            "ORDER BY sequence DESC LIMIT 2",
            (through,),
        ).fetchall()
        remove = None

        def exact(row):
            return row[1] == root and json.loads(row[3]) == {"operation": operation}

        if last and last[0][2] == "effect_attempt" and exact(last[0]):
            remove = last[0][0]
        elif (
            len(last) == 2
            and [r[2] for r in last] == ["effect_not_started", "effect_attempt"]
            and all(exact(r) for r in last)
        ):
            remove = last[1][0]
        if remove is not None:
            candidate.connection.execute("DELETE FROM events WHERE sequence>=?", (remove,))
            sequence = candidate.connection.execute("SELECT MAX(sequence) FROM events").fetchone()[
                0
            ]
            bindings._comparison_event_sequence(candidate.connection, sequence)
        target = bindings._client_journal_witness(candidate)
        # A pure accounting checkpoint loss must not execute a new epic tick or phase.
        probe = Journal(":memory:")
        try:
            native.backup(probe.connection)
            probe.readonly_projection = True
            if _unsubmitted_projection(config, probe, ReadOnly(), root, candidate, value, target):
                return True
            if _staged_phase_projection(
                config, probe, ReadOnly(), root, candidate, value, target, profiles=profiles
            ):
                return True
            if _acknowledged_close(config, probe, ReadOnly(), root):
                from .ticket_cloud import record_resource_status

                record_resource_status(probe, root, {"state": "ready", "root_closed": True})
                if bindings._client_journal_witness(probe) == target:
                    return True
            if _resource_projection(config, probe, ReadOnly(), root, candidate, through, target):
                return True
        finally:
            probe.close()
        tail = [
            {**e, "run_id": run}
            for (run,) in candidate.connection.execute("SELECT id FROM runs")
            for e in candidate.events(run)
            if e["sequence"] > through
        ]
        projection = {
            "settle_jobs": {e["run_id"] for e in tail if e["kind"] == "worker_drained"},
            "recover_jobs": {
                e["run_id"]
                for e in tail
                if e["kind"] in {"launched", "session_created", "launch_reconciled"}
            },
            "interrupts": [e["data"] for e in tail if e["kind"] == "manual_interrupt"],
        }
        projection["recover_jobs"].update(projection["settle_jobs"])
        launches = {e["sequence"]: e for e in tail if e["kind"] == "launched"}

        def matches():
            # record_launch's local observation time conveys no dispatch grant.
            # Preserve it on the comparison copy only after normal GET recovery
            # has independently reconstructed the exact intent/session/turn.
            for sequence, row in launches.items():
                current = expected.connection.execute(
                    "SELECT run_id,kind,data FROM events WHERE sequence=?", (sequence,)
                ).fetchone()
                if current is None or current[:2] != (row["run_id"], "launched"):
                    continue
                actual, observed = row["data"], json.loads(current[2])
                at = actual.get("at")
                if (
                    set(actual) == set(observed) == {"intent", "session_id", "turn_id", "at"}
                    and all(actual[k] == observed[k] for k in ("intent", "session_id", "turn_id"))
                    and type(at) in {int, float}
                    and math.isfinite(at)
                ):
                    expected.connection.execute(
                        "UPDATE events SET data=? WHERE sequence=?",
                        (json.dumps(actual, sort_keys=True), sequence),
                    )
            return bindings._client_journal_witness(expected) == target

        transaction = expected.transaction

        @contextmanager
        def observe_commit():
            with transaction():
                yield
            if not expected.connection.in_transaction and matches():
                raise Matched()

        profile = root_profile(config, expected, root, profiles)
        with tempfile.TemporaryDirectory(prefix="shutdown-recovery-observation-") as temporary:
            artifacts = Artifacts(temporary)
            for key, document in value["artifacts"].items():
                if artifacts.put(document) != key:
                    return False
            epic = expected.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='epics'"
            ).fetchone()
            epic = (
                epic
                and expected.connection.execute(
                    "SELECT 1 FROM epics WHERE run_id=?", (root,)
                ).fetchone()
            )
            engine = (
                Epics(profile, expected, lambda _: None, ReadOnly(), temporary) if epic else None
            )
            if engine:
                engine.control_key = getattr(http, "headers", {}).get("X-Api-Key")
            doc = engine.load(root) if engine else None
            owners = [root, *[n["run_id"] for n in doc["nodes"].values()]] if doc else [root]
            if matches():
                return True
            requests = [e for e in tail if e["kind"] == "manual_shutdown_request"]
            if len(requests) > 1:
                return False
            expected.transaction = observe_commit
            for request in requests:
                document = request["data"]
                if request["run_id"] != root or not _shutdown_request(
                    config, ReadOnly(), document, root, source_identity=value["identity"]
                ):
                    return False
                record_request(
                    expected,
                    root,
                    document["mode"],
                    document["identity"],
                    document["event"],
                    binding=document["binding"],
                    source_identity=document.get("source_identity"),
                )
            prior = _fenced(expected, root)
            retained = [
                e["data"] for e in expected.events(root) if e["kind"] == "manual_shutdown_request"
            ]
            request = next(
                (r for r in reversed(retained) if r["mode"] == "cancel"),
                retained[-1] if retained else None,
            )
            mode = prior["mode"] if prior else None
            if request and (mode is None or request["mode"] == "cancel"):
                if mode != request["mode"] and not _shutdown_request(
                    config, ReadOnly(), request, root, source_identity=value["identity"]
                ):
                    return False
                mode = request["mode"]
            if mode is None:
                return False
            stops = [e for e in tail if e["kind"] == "epic_target_control_stop"]
            if len(stops) > 1:
                return False
            target_stop = stops[0]["data"] if stops else None
            if stops and (
                not engine
                or stops[0]["run_id"] != root
                or not _shutdown_request(
                    config, ReadOnly(), request, root, source_identity=value["identity"]
                )
                or not _target_control_stop(config, ReadOnly(), target_stop, root, request)
            ):
                return False
            if stops:
                from .target_registry import authorize_preview

                authorize_preview(engine, root, target_stop["event"])
            opening = (
                requests
                or stops
                or any(
                    e["run_id"] == root
                    and (
                        e["kind"] == "manual_shutdown"
                        or e["kind"] == "manual_shutdown_phase"
                        and e["data"] == {"owner": root, "stage": "interrupt", "results": {}}
                    )
                    for e in tail
                )
            )
            if opening:
                chosen = (
                    "cancel" if mode == "cancel" or prior and prior["mode"] == "cancel" else "drain"
                )
                if (
                    (not prior or prior["mode"] != chosen)
                    and request
                    and request["binding"] is not None
                    and target_stop is None
                ):
                    expected.record(root, "manual_shutdown", {"mode": chosen, "scope_root": root})
                _begin(expected, root, mode, engine, doc, owners, target_stop=target_stop)
            _settle(
                expected,
                profile,
                ReadOnly(),
                temporary,
                root,
                engine,
                profiles,
                doc,
                owners,
                projection=projection,
            )
            if not matches() and _acknowledged_close(config, expected, ReadOnly(), root):
                from .ticket_cloud import record_resource_status

                record_resource_status(expected, root, {"state": "ready", "root_closed": True})
        return matches()
    except Matched:
        return True
    except (PolicyError, RemoteError, OSError):
        return False
    finally:
        candidate.close()
        expected.close()


def _unsubmitted_projection(config, native, http, root, candidate, value, target):
    """Replay the source's positive no-post retirement only, with no checkpoint."""
    from scripts.aggregate import bindings, unsubmitted
    from scripts.aggregate.ledger import Denied

    from .store import Journal

    probe = Journal(":memory:")
    try:
        native.connection.backup(probe.connection)
        probe.readonly_projection = True
        through = probe.connection.execute(
            "SELECT COALESCE(MAX(sequence),0) FROM events"
        ).fetchone()[0]
        tail = [
            e
            for e in candidate.events(root)
            if e["sequence"] > through and e["kind"] == "aggregate_request_permanently_unsubmitted"
        ]
        if len(tail) != 1 or value["operation"] != {"kind": "tick", "run_id": root}:
            return False
        document = tail[0]["data"]
        writer = {"project_id": config["project_id"], **value["identity"]}
        if document.get("source") != writer:
            return False
        if not probe.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_steps'"
        ).fetchone():
            return False
        phases = [
            (key, json.loads(body))
            for key, body in probe.connection.execute(
                "SELECT key,document FROM aggregate_admission_steps WHERE root=?", (root,)
            )
        ]
        keys = [
            key
            for key, phase in phases
            if phase["request_digest"] == document.get("request_digest")
        ]
        if len(keys) != 1 or keys[0] not in {"reserve", "finish-root"}:
            return False
        flow = _settlement_flow(config, probe, http)
        if flow is None:
            return False
        flow.client.writer, flow.client.native = writer, value["identity"]
        try:
            unsubmitted.retire(flow.client, root, document["request"], phase_key=keys[0])
        except Denied as error:
            # The normal method validates and commits its positive barrier first.
            # This disposable observer has no write-ahead callback: no checkpoint
            # or external execution is fabricated to make its final tick pass.
            if str(error) != "aggregate_binding_requires_write_ahead":
                return False
        else:
            return False
        return bindings._client_journal_witness(probe) == target
    except (Denied, PolicyError, KeyError, TypeError, ValueError, AttributeError):
        return False
    finally:
        probe.close()


def _bootstrap_reserve(config, journal, root, value, profiles):
    """Use the already-custodied signed integration preparation, never a new intent."""
    from .config import config_digest
    from .epic_integration import action_id
    from .epic_profile import configured, integration_policy
    from .recovery import root_profile

    if not journal.connection.execute("SELECT 1 FROM sqlite_master WHERE name='epics'").fetchone():
        return False
    row = journal.connection.execute(
        "SELECT document FROM epics WHERE run_id=?", (root,)
    ).fetchone()
    if row is None:
        return False
    doc = json.loads(row[0])
    profile = root_profile(config, journal, root, profiles)
    binding = doc.get("epic_publication") or {}
    bootstrap = (binding.get("bootstrap") or {}).get("action")
    if doc.get("paused") is not False or not bootstrap or bootstrap.get("kind") != "ensure":
        return False
    expected = {
        "epic_id": root,
        "graph_digest": digest(doc["graph"]),
        "config_digest": config_digest(profile),
        "policy_digest": digest(integration_policy(profile)),
        "bootstrap": bootstrap,
        "action": bootstrap,
    }
    expected["action_id"] = action_id(expected)
    events = journal.events(root)
    return (
        doc["graph_digest"] == expected["graph_digest"]
        and binding.get("profile_digest") == digest(configured(profile))
        and bootstrap.get("target_head") == binding.get("target_head")
        and any(
            e["kind"] == "epic_integration_prepared" and e["data"] == {"core": expected}
            for e in events
        )
        and any(
            e["kind"] == "epic_integration_authority"
            and e["data"].get("action_id") == expected["action_id"]
            and (e["data"].get("authority") or {}).get("native_identity") == value["identity"]
            and e["data"].get("native_run") == value["identity"]["run_id"]
            for e in events
        )
    )


def _staged_phase_projection(
    config, native, http, root, candidate, value, target, *, profiles=None
):
    """Compare only native-plan preparation metadata; never infer an RPC or grant."""
    from scripts.aggregate import admission, bindings, client_hold, outbox
    from scripts.aggregate.ledger import Denied, encoded

    from .shutdown import _fenced
    from .store import Journal
    from .transport import RemoteError

    probe = Journal(":memory:")
    try:
        native.connection.backup(probe.connection)
        probe.readonly_projection = True
        probe.connection.execute(
            "CREATE TABLE IF NOT EXISTS aggregate_admission_steps "
            "(root TEXT,key TEXT,document TEXT NOT NULL,PRIMARY KEY(root,key))"
        )
        probe.connection.commit()
        extras = [
            e
            for e in candidate.events(root)
            if e["sequence"]
            > probe.connection.execute("SELECT COALESCE(MAX(sequence),0) FROM events").fetchone()[0]
            and e["kind"] in {"aggregate_admission_step", "aggregate_admission_generation"}
        ]
        if len(extras) != 1 or extras[0]["data"].get("key") not in {"finish-root", "reserve"}:
            return False
        key = extras[0]["data"]["key"]
        plan = probe.connection.execute(
            "SELECT document FROM aggregate_admission_roots WHERE root=?", (root,)
        ).fetchone()
        if plan is None:
            return False
        plan = json.loads(plan[0])
        row = candidate.connection.execute(
            "SELECT document FROM aggregate_admission_steps WHERE root=? AND key=?", (root, key)
        ).fetchone()
        if row is None:
            return False
        phase = json.loads(row[0])
        command = {
            "operation": "close" if key == "finish-root" else "reserve",
            "arguments": {"root": root}
            if key == "finish-root"
            else {"request": plan["reservation"]},
            "origin": {"project_id": config["project_id"], **value["identity"]},
        }
        base = {"command", "request_id", "request_digest"}
        if set(phase) not in (base, base | {"generation"}) or phase["command"] != command:
            return False
        old = probe.connection.execute(
            "SELECT document,rowid FROM aggregate_admission_steps WHERE root=? AND key=?",
            (root, key),
        ).fetchone()
        flow = _settlement_flow(config, probe, http)
        if flow is None:
            return False
        reason = "positively_unsubmitted_old_attempt"
        if old:
            from scripts.aggregate import job_settlement

            previous = json.loads(old[0])
            retired = (
                probe.connection.execute(
                    "SELECT document FROM aggregate_unsubmitted_requests WHERE request_id=?",
                    (previous["request_id"],),
                ).fetchone()
                if probe.connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='aggregate_unsubmitted_requests'"
                ).fetchone()
                else None
            )
            if retired:
                retired = json.loads(retired[0])
                if (
                    retired
                    != {
                        "request": {
                            "id": previous["request_id"],
                            "root": root,
                            "command": previous["command"],
                        },
                        "request_digest": previous["request_digest"],
                        "source": retired.get("source"),
                        "binding_digest": digest(
                            bindings.binding_for_phase(flow.client, root, key, previous)
                        ),
                        "reason": "no_post_preparation",
                    }
                    or not isinstance(retired.get("source"), dict)
                    or set(retired["source"])
                    != {"project_id", "automation_id", "run_id", "attempt_id"}
                    or any(
                        retired["source"][k] != command["origin"][k]
                        for k in ("project_id", "automation_id")
                    )
                ):
                    return False
            else:
                result = job_settlement._result(flow, root, previous) or {}
                reason = result.get("code")
                if result.get("status") != "denied" or not (
                    reason
                    in {
                        "aggregate_compute_exhausted",
                        "aggregate_admission_exhausted",
                        "source_evidence_unavailable",
                    }
                    or reason == "source_native_attempt_is_not_current"
                    and previous["command"]["origin"] != command["origin"]
                ):
                    return False
            if (
                phase["request_id"] == previous["request_id"]
                or type(phase.get("generation")) is not int
                or phase["generation"] != previous.get("generation", 0) + 1
                or phase["generation"] >= plan["max_phase_generations"]
                or any(previous["command"][k] != command[k] for k in ("operation", "arguments"))
            ):
                return False
        elif "generation" in phase:
            return False
        fence = _fenced(probe, root)
        if key == "reserve" and not old:
            workers = [
                row[0]
                for row in probe.connection.execute(
                    "SELECT id FROM runs WHERE source_id LIKE ?", (root + ":%",)
                )
                if any(
                    e["kind"] == "admitted" and e["data"].get("purpose") == "delivery_worker"
                    for e in probe.events(row[0])
                )
                and probe.get(row[0])["state"] == "planning"
                and not _fenced(probe, row[0])
            ]
            done = {
                e["data"].get("identity", e["data"].get("key"))
                for e in probe.events(root)
                if e["kind"] in {"broker_done", "jira_http_done"}
            }
            intents = [
                e
                for e in probe.events(root)
                if e["kind"] in {"broker_intent", "jira_http_intent"}
                and e["data"].get("identity", e["data"].get("key")) is not None
                and e["data"].get("identity", e["data"].get("key")) not in done
            ]
            if fence or not (
                workers or intents or _bootstrap_reserve(config, probe, root, value, profiles)
            ):
                return False
        context_roots = {root, fence.get("scope_root") if fence else root}
        if (
            value["operation"].get("kind") != "tick"
            or value["operation"].get("run_id") not in context_roots
        ):
            return False
        terminal = False
        if probe.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='investigations'"
        ).fetchone():
            doc = probe.connection.execute(
                "SELECT document FROM investigations WHERE run_id=?", (root,)
            ).fetchone()
            terminal = bool(
                doc
                and json.loads(doc[0]).get("state")
                in {"ready_for_decision", "decision_approved", "needs_input"}
            )
        if (
            key == "finish-root"
            and not terminal
            and not (fence and fence["mode"] in {"cancel", "drain"})
        ):
            return False
        request = outbox.request_checked(
            {"id": phase["request_id"], "root": root, "command": command}
        )
        if (
            digest(request) != phase["request_digest"]
            or client_hold.pending(probe, root) is not None
        ):
            return False
        if key == "finish-root":
            # The old phase remains authenticated in native custody. Omit only
            # that metadata row while verifying its already-ACKed prerequisites.
            if old:
                probe.connection.execute(
                    "DELETE FROM aggregate_admission_steps WHERE root=? AND key=?", (root, key)
                )
                probe.connection.commit()
            settled = admission.WorkerAdmissions(flow.client, http).finish_root(root)
            if settled["state"] != "ready" or settled.get("reservation_retained") is not True:
                return False
        with probe.transaction():
            if old:
                if key == "finish-root":
                    probe.connection.execute(
                        "INSERT INTO aggregate_admission_steps(rowid,root,key,document) "
                        "VALUES(?,?,?,?)",
                        (old[1], root, key, old[0]),
                    )
                probe.connection.execute(
                    "UPDATE aggregate_admission_steps SET document=? WHERE root=? AND key=?",
                    (encoded(phase).decode(), root, key),
                )
                probe._event(
                    root,
                    "aggregate_admission_generation",
                    {
                        "key": key,
                        "previous": previous,
                        "following": phase,
                        "reason": reason,
                    },
                )
            else:
                probe.connection.execute(
                    "INSERT INTO aggregate_admission_steps VALUES(?,?,?)",
                    (root, key, encoded(phase).decode()),
                )
                probe._event(root, "aggregate_admission_step", {"key": key, **phase})
            bindings.record_phase_binding(flow.client, root, key, phase)
        return bindings._client_journal_witness(probe) == target
    except (
        Denied,
        PolicyError,
        RemoteError,
        ValueError,
        AttributeError,
        KeyError,
        TypeError,
        OSError,
    ):
        return False
    finally:
        probe.close()


def _resource_projection(config, probe, http, root, candidate, through, target):
    """Replay only a derived status row; custody/grants and capacity stay native."""
    from scripts.aggregate import admission, bindings
    from scripts.aggregate.ledger import Denied

    from .ticket_cloud import record_resource_status, resource_frontier
    from .transport import RemoteError

    rows = candidate.connection.execute(
        "SELECT run_id,data FROM events WHERE sequence>? AND kind='resource_settlement'",
        (through,),
    ).fetchall()
    if len(rows) != 1 or rows[0][0] != root:
        return False
    try:
        data = json.loads(rows[0][1])
    except (ValueError, TypeError):
        return False
    required = {"state", "reason", "root_closed", "through_sequence"}
    if (
        not isinstance(data, dict)
        or set(data) not in (required, required | {"unreserved"})
        or data["root_closed"] is not False
        or data["through_sequence"] != resource_frontier(probe, root)
        or not probe.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_roots'"
        ).fetchone()
        or not probe.connection.execute(
            "SELECT 1 FROM aggregate_admission_roots WHERE root=?", (root,)
        ).fetchone()
    ):
        return False
    try:
        flow = _settlement_flow(config, probe, http)
        if flow is None:
            return False
        if data["state"] in {"held", "denied"} and "unreserved" not in data:
            # This conservative display cannot release capacity or authorize a
            # completion. Every authoritative table must still match native.
            if data["reason"] is not None and (
                not isinstance(data["reason"], str) or len(data["reason"]) > 4096
            ):
                return False
            result = {"state": data["state"], "reason": data["reason"]}
        elif data["state"] == "ready":
            # The reader deliberately has no submit/ACK methods. A ready result
            # must follow from existing original ACKs, without advancing an RPC.
            result = admission.WorkerAdmissions(flow.client, http).finish_root(root)
            if result["state"] != "ready" or result.get("result"):
                return False
        else:
            return False
        record_resource_status(probe, root, result)
        return bindings._client_journal_witness(probe) == target
    except (Denied, PolicyError, RemoteError, AttributeError, KeyError, TypeError, OSError):
        return False


def _settlement_flow(config, journal, http):
    from scripts.aggregate import bindings, controller

    context = getattr(journal, "aggregate_native_controller", None)
    if context is not None:
        flow = context.flow
    elif getattr(journal, "readonly_projection", False):
        settings = controller.settings_checked(config)
        row = journal.connection.execute(
            "SELECT document FROM aggregate_client_binding WHERE id=1"
        ).fetchone()
        if row is None:
            return None
        reader = SimpleNamespace(
            journal=journal,
            binding=bindings.checked(
                json.loads(row[0]), settings["policy"], settings["authority_project"]
            ),
            policy=settings["policy"],
            writer={
                "project_id": config["project_id"],
                "automation_id": config["recovery_store"]["owner"],
            },
        )
        bindings.reader_history(reader, http)
        flow = SimpleNamespace(client=reader)
    else:
        return None
    return flow


def acknowledged_absence(config, journal, http, root, job):
    from scripts.aggregate import job_settlement
    from scripts.aggregate.ledger import Denied

    from .transport import RemoteError

    if (
        not journal.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_steps'"
        ).fetchone()
        or not journal.connection.execute(
            "SELECT 1 FROM aggregate_admission_steps WHERE root=? AND key=?",
            (root, "settle:" + job),
        ).fetchone()
    ):
        return None
    try:
        flow = _settlement_flow(config, journal, http)
        return job_settlement.absent_receipt(flow, root, job) if flow else None
    except (Denied, PolicyError, RemoteError, OSError):
        return None


def _acknowledged_close(config, journal, http, root):
    from scripts.aggregate import consumption
    from scripts.aggregate.ledger import Denied

    from .transport import RemoteError

    if not journal.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_steps'"
    ).fetchone():
        return False
    row = journal.connection.execute(
        "SELECT document FROM aggregate_admission_steps WHERE root=? AND key='finish-root'",
        (root,),
    ).fetchone()
    if row is None:
        return False
    try:
        flow = _settlement_flow(config, journal, http)
        if flow is None:
            return False
        step = json.loads(row[0])
        _, observed = consumption._observed(flow.client, root, step["request_digest"])
        command = observed["request"]["command"]
        return (
            command == step["command"]
            and command["operation"] == "close"
            and command["arguments"] == {"root": root}
            and json.loads(observed["receipt"])["body"]["result"].get("status") == "prepared"
        )
    except (Denied, PolicyError, RemoteError, OSError):
        return False

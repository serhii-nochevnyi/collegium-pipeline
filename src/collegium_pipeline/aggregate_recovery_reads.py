import base64
import json
import re
import zlib

from .domain import PolicyError, digest
from .transport import RemoteError


def approved_read_code(transport):
    transport.scope()
    approved = getattr(transport, "approved_code_ref", None)
    if approved is None:
        code, _ = transport.http.request("GET", transport.path + "/code")
        current = code.get("current") or {}
        if (
            digest(current.get("files")) != transport.approved_files_digest
            or type(current.get("version")) is not int
            or current["version"] < 1
        ):
            raise PolicyError("Recovery read code version differs")
        approved = "v" + str(current["version"])
    return approved


def verify_read_code(transport, ref, approved):
    from .native_broker import binding_matches

    if not isinstance(ref, str) or not re.fullmatch(r"v[1-9][0-9]*", ref):
        raise PolicyError("Recovery original read code reference differs")
    if ref != approved:
        code, _ = transport.http.request("GET", transport.path + "/code?version=" + ref[1:])
        current = code.get("current") or {}
        if type(current.get("version")) is not int or current["version"] != int(ref[1:]):
            raise PolicyError("Recovery historical read code differs from its approved pin")
        if digest(current.get("files")) != transport.approved_files_digest:
            owner, _ = transport.http.request("GET", transport.path)
            if not binding_matches(owner, code, transport.config):
                raise PolicyError("Recovery historical read code differs from its approved pin")


def queued_read_run(
    config, journal, http, root, item, through, key, candidates, *, wire_digest=None
):
    from . import aggregate_targets

    if (
        set(item) != {"key", "item_id"}
        or not isinstance(item["item_id"], str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item["item_id"])
    ):
        raise PolicyError("Recovery queued read identity differs")
    candidates = [config, *candidates]
    integration = config.get("epic_delivery", {}).get("integration_broker")
    if integration:
        candidates.append({**config, "native_broker": integration})
    for (raw,) in journal.connection.execute(
        "SELECT data FROM events WHERE run_id=? AND kind='effect_attempt' AND sequence<=?",
        (root, through),
    ):
        operation = json.loads(raw).get("operation") or {}
        if (
            operation.get("kind") == "broker"
            and operation.get("operation") in aggregate_targets.OPERATIONS
        ):
            candidates.append(
                target_actions(config, journal, http, operation, key).transport_config
            )
    matches, seen = [], set()
    for actual in candidates:
        identity = actual["native_broker"]["automation_id"]
        if identity in seen:
            continue
        seen.add(identity)
        path = "/api/automations/" + identity
        try:
            rows, _ = http.request("GET", path + "/runs?limit=100")
        except RemoteError as exc:
            if exc.status == 404:
                continue
            raise
        runs = rows.get("runs")
        if (
            not isinstance(runs, list)
            or len(runs) > 100
            or any(not isinstance(r, dict) for r in runs)
        ):
            raise PolicyError("Recovery queued read run history differs")
        for candidate in runs:
            if candidate.get("item_id") != item["item_id"]:
                continue
            remote = candidate.get("id")
            if not isinstance(remote, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", remote):
                raise PolicyError("Recovery queued read run identity differs")
            row, _ = http.request("GET", path + "/runs/" + remote)
            if (
                row.get("id") != remote
                or row.get("automation_id") != identity
                or row.get("item_id") != item["item_id"]
                or (row.get("item") or {}).get("id") != item["item_id"]
            ):
                raise PolicyError("Recovery queued read assignment differs")
            wire = (row.get("item") or {}).get("event", {}).get("data")
            if wire_digest is not None:
                if digest(wire) != wire_digest:
                    raise PolicyError("Recovery queued helper wire differs")
                matches.append(remote)
                continue
            method = (
                "NS_CONTEXT"
                if isinstance(wire, dict) and wire.get("method") == "NS_CONTEXT"
                else "GET"
            )
            try:
                request = read_request(wire, method=method)
            except PolicyError:
                # Compressed cache transfers still undergo their typed verifier.
                request = read_request(wire, method="NS_CONTEXT")
            if digest(request) != item["key"]:
                raise PolicyError("Recovery queued read request differs")
            matches.append(remote)
    if len(matches) != 1:
        raise PolicyError("Recovery queued read needs one existing native assignment")
    return matches[0]


def original_read(transport, item, request, approved, row=None, *, method="GET"):
    from .native_broker import MARKER

    if (
        not isinstance(item, dict)
        or set(item) != {"key", "remote_run", "mutation"}
        or item["mutation"] is not False
        or item["key"] != digest(request)
        or not isinstance(item["remote_run"], str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item["remote_run"])
    ):
        raise PolicyError("Recovery original read identity differs")
    if row is None:
        row, _ = transport.http.request("GET", transport.path + "/runs/" + item["remote_run"])
    verify_read_code(transport, row.get("code_ref"), approved)
    if (
        item != {"key": digest(request), "remote_run": item.get("remote_run"), "mutation": False}
        or row.get("id") != item["remote_run"]
        or row.get("automation_id") != transport.binding["automation_id"]
        or row.get("status") != "succeeded"
        or row.get("output_cut") is not False
        or read_request((row.get("item") or {}).get("event", {}).get("data"), method=method)
        != request
    ):
        raise PolicyError("Recovery original read producer or request differs")
    lines = [
        line[len(MARKER) :]
        for line in row.get("output_tail", "").splitlines()
        if line.startswith(MARKER)
    ]
    if len(lines) != 1:
        raise PolicyError("Recovery original read is incomplete")
    try:
        reply = json.loads(lines[0])
    except ValueError as exc:
        raise PolicyError("Recovery original read JSON cannot be decoded") from exc
    if (
        not isinstance(reply, dict)
        or reply.get("request_digest") != item["key"]
        or type(reply.get("status")) is not int
        or not 200 <= reply["status"] < 300
    ):
        raise PolicyError("Recovery original read response differs")
    return reply.get("body")


def context_write_tail(
    config,
    journal,
    http,
    root,
    item,
    sequence,
    helper_sequence,
    candidates,
    key,
    artifacts,
    *,
    event=None,
):
    from . import epic_namespace as namespace
    from .namespace_client import namespace_policy, validated_artifact
    from .native_broker import ScriptTransport

    for actual, _, operation, _, reference in candidates:
        transport = ScriptTransport(actual, http, journal, root, control_key=True)
        try:
            row, _ = http.request("GET", transport.path + "/runs/" + item["remote_run"])
        except RemoteError as exc:
            if exc.status == 404:
                continue
            raise
        if row.get("automation_id") != transport.binding["automation_id"]:
            continue
        wire = (row.get("item") or {}).get("event", {}).get("data")
        try:
            request = read_request(wire, method="NS_CONTEXT")
        except PolicyError:
            continue
        if digest(request) != item["key"]:
            continue
        artifact = validated_artifact(config, journal, root, reference, artifacts)
        body = namespace.verified_request(
            request["payload"], namespace_policy(config, operation["payload"]["role"]), key
        )
        index = operation["payload"]["index"]
        if (
            request["path"] != "/repos/" + config["repository"] + "/epic-context"
            or body["ref"] != reference["ref"]
            or body["purpose"] != "context-write"
            or body["operation"] != ("context-finish" if index is None else "context-part")
            or body["payload"]
            != (None if index is None else {"index": index, "data": artifact["parts"][index]})
        ):
            raise PolicyError("Recovery context transfer differs from its immutable intent")
        result = original_read(
            transport, item, request, approved_read_code(transport), row, method="NS_CONTEXT"
        )
        complete = namespace.checked_receipt(result, body, key)
        if not complete and (
            index is None
            or result["body"]["parts"].get(str(index)) != reference["part_digests"][index]
        ):
            raise PolicyError("Recovery context transfer has no accepted immutable bytes")
        events = journal.events(root)
        authorized = {
            "operation_digest": digest(operation),
            "wire_digest": digest(wire),
            "helper_code_ref": row["code_ref"],
            "repository_mutation": False,
            "paid_dispatch": False,
        }
        matches = [
            e
            for e in events
            if sequence < e["sequence"] < helper_sequence
            and e["kind"] == "aggregate_context_http_authorized"
            and digest(e["data"]) == digest(authorized)
        ]
        if "aggregate_admission" in config and len(matches) != 1:
            raise PolicyError("Recovery context transfer lacks its original HTTP boundary")
        receipts = read_events(
            events,
            event or {"sequence": helper_sequence, "kind": "broker_rpc_started", "data": item},
            row,
            sequence,
        )
        verified = {(root, e["digest"]) for e in receipts}
        if "aggregate_admission" in config:
            verified.add((root, digest(authorized)))
        ack = {
            "operation_digest": digest(operation),
            "context_digest": operation["payload"]["context_digest"],
            "role": operation["payload"]["role"],
            "index": index,
            "observed": False,
            "repository_mutation": False,
        }
        return verified, {(root, digest(ack)): helper_sequence}
    return None


def completed_contexts(config, journal, http, profiles, key, artifacts):
    from .epic_namespace import checked_receipt
    from .namespace_client import recovery_request
    from .native_broker import ScriptTransport
    from .recovery import root_profile

    intents, acknowledged = {}, {}
    for sequence, root, kind, raw in journal.connection.execute(
        "SELECT sequence,run_id,kind,data FROM events WHERE kind IN "
        "('epic_context_intent','epic_context_acknowledged') ORDER BY sequence"
    ):
        data = json.loads(raw)
        if kind == "epic_context_intent":
            operation = data["operation"]
            if operation.get("run_id") != root or data["idempotency_key"] != digest(operation):
                raise PolicyError("Recovery context intent differs")
            intents[(root, digest(operation))] = (sequence, operation)
        elif data.get("observed") is True and (root, data["operation_digest"]) in intents:
            acknowledged[(root, data["operation_digest"])] = (sequence, data)
    results = []
    for identity, (ack_sequence, ack) in acknowledged.items():
        root = identity[0]
        intent_sequence, operation = intents[identity]
        if intent_sequence >= ack_sequence:
            raise PolicyError("Recovery context ACK precedes its intent")
        references = [
            e["data"] for e in journal.events(root) if e["kind"] == "epic_context_reference"
        ]
        if not references:
            raise PolicyError("Recovery context ACK has no frozen reference")
        reference = references[-1]
        if operation["payload"]["artifact_digest"] != reference["artifact_digest"]:
            continue  # Closed transfers for a previous immutable graph are not current work.
        profile = root_profile(config, journal, root, profiles)
        actual, request, body, reference = recovery_request(
            profile, journal, operation, key=key, artifacts=artifacts
        )
        payload = operation["payload"]
        if ack != {
            "operation_digest": digest(operation),
            "context_digest": payload["context_digest"],
            "role": payload["role"],
            "index": payload["index"],
            "observed": True,
            "repository_mutation": False,
        }:
            raise PolicyError("Recovery context ACK differs from its operation")
        candidates = [
            json.loads(raw)
            for (raw,) in journal.connection.execute(
                "SELECT data FROM events WHERE run_id=? AND kind='broker_rpc_started' "
                "AND sequence>? AND sequence<? ORDER BY sequence DESC",
                (root, intent_sequence, ack_sequence),
            )
            if json.loads(raw).get("key") == digest(request)
        ]
        if not candidates:
            raise PolicyError("Recovery context ACK lacks its original read")
        transport = ScriptTransport(actual, http, journal, root, control_key=True)
        value = original_read(transport, candidates[0], request, approved_read_code(transport))
        complete = checked_receipt(value, body, key)
        index = payload["index"]
        if not complete and not (
            index is not None
            and value["body"]["parts"].get(str(index)) == reference["part_digests"][index]
        ):
            raise PolicyError("Recovery context ACK has no matching immutable bytes")
        results.append(
            {
                "root": root,
                "key": operation["key"],
                "evidence": {
                    "kind": "epic_context",
                    "key": operation["key"],
                    "observed": True,
                    "complete": complete,
                    "repository_mutation": False,
                },
            }
        )
    return results


def read_request(wire, *, method="GET"):
    if method not in {"GET", "NS_CONTEXT"}:
        raise PolicyError("Recovery helper method is outside its typed contract")
    if not isinstance(wire, dict):
        raise PolicyError("Recovery read wire is not an object")
    if "encoding" not in wire:
        request = wire
    else:
        if (
            set(wire) != {"encoding", "request_digest", "data"}
            or wire["encoding"] != "zlib-base64"
            or not isinstance(wire["data"], str)
            or len(wire["data"]) > 256000
        ):
            raise PolicyError("Recovery read wire encoding differs")
        decoder = zlib.decompressobj()
        try:
            raw = decoder.decompress(base64.b64decode(wire["data"], validate=True), 2_000_001)
        except (ValueError, zlib.error) as exc:
            raise PolicyError("Recovery read wire cannot be decoded") from exc
        if (
            len(raw) > 2_000_000
            or not decoder.eof
            or decoder.unused_data
            or decoder.unconsumed_tail
        ):
            raise PolicyError("Recovery read wire exceeds its bound")
        try:
            request = json.loads(raw)
        except ValueError as exc:
            raise PolicyError("Recovery read wire JSON cannot be decoded") from exc
        if digest(request) != wire["request_digest"]:
            raise PolicyError("Recovery read wire digest differs")
    if not isinstance(request, dict) or set(request) != {"method", "path", "payload"}:
        raise PolicyError("Recovery read request shape differs")
    if request["method"] != method:
        raise PolicyError("Recovery read cannot authorize a mutation")
    return request


def target_actions(config, journal, http, operation, key):
    from . import target_client, target_probe_client, target_repo_client

    root = operation["run_id"]
    if operation["operation"] == "epic_target_probe_close":
        actions = target_probe_client.action_for(config, journal, http, root, key)
    else:
        records = [e for e in journal.events(root) if e["kind"] == "epic_target_prepared"]
        if len(records) != 1:
            raise PolicyError("Recovery target needs one original prepared witness")
        cls = (
            target_repo_client.Actions
            if records[0]["data"].get("body", {}).get("schema_version")
            == "epic-target-repo-prepared/v1"
            else target_client.Actions
        )
        actions = cls(config, journal, http, root, key)
    if actions.descriptor() != operation:
        raise PolicyError("Recovery target changed its original operation")
    return actions


def read_events(events, read, row, after):
    if read["kind"] == "broker_rpc_queued":
        item = read["data"]
        if (
            set(item) != {"key", "item_id"}
            or row.get("item_id") != item["item_id"]
            or (row.get("item") or {}).get("id") != item["item_id"]
        ):
            raise PolicyError("Recovery readback queue differs from its original helper")
        return [{"sequence": read["sequence"], "kind": read["kind"], "digest": digest(item)}]
    queues = [
        e
        for e in events
        if after < e["sequence"] < read["sequence"]
        and e["kind"] == "broker_rpc_queued"
        and e["data"].get("key") == read["data"]["key"]
    ]
    if (
        len(queues) > 1
        or queues
        and (
            set(queues[0]["data"]) != {"key", "item_id"}
            or not isinstance(queues[0]["data"]["item_id"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", queues[0]["data"]["item_id"])
            or row.get("item_id") != queues[0]["data"]["item_id"]
            or (row.get("item") or {}).get("id") != queues[0]["data"]["item_id"]
        )
    ):
        raise PolicyError("Recovery readback queue differs from its original helper")
    return [
        {"sequence": e["sequence"], "kind": e["kind"], "digest": digest(e["data"])}
        for e in [*queues, read]
    ]


def completed_target(config, journal, http, operation, done, key):
    from .aggregate_recovery_legacy import receipt
    from .aggregate_targets import result as target_result

    actions = target_actions(config, journal, http, operation, key)
    requests = {digest(r): r for r in actions.write_requests()}
    events = journal.events(operation["run_id"])
    writes = [
        e
        for e in events
        if e["sequence"] < done["sequence"]
        and (
            e["kind"] == "broker_rpc_started"
            and e["data"].get("mutation") is True
            or e["kind"] == "broker_rpc_queued"
            and (
                e["data"].get("causal_receipt") is True
                if "aggregate_admission" in config
                else set(e["data"]) == {"key", "item_id"}
            )
        )
        and e["data"].get("key") in requests
    ]
    if not writes:
        raise PolicyError("Recovery completed target has no original native write")
    if "aggregate_admission" in config:
        from scripts.aggregate.broker_observation import verify

        proof = verify(
            config,
            journal,
            actions.transport,
            operation,
            done["data"]["result"],
            target_actions=actions,
        )
        expected = proof["result"]
        proof["receipt_events"] = []
    else:
        proof = receipt(
            actions.transport, operation, done["data"], requests[writes[-1]["data"]["key"]]
        )
        expected = target_result(actions, proof.pop("body"))
    cached = done["data"]["result"]
    if not isinstance(cached, dict) or any(cached.get(k) != v for k, v in expected.items()):
        raise PolicyError("Recovery completed target contradicts its native write")
    request = {
        "method": "GET",
        "path": actions.path + "/observe",
        "payload": actions.payload("observe"),
    }
    reads = [
        e
        for e in events
        if writes[-1]["sequence"] < e["sequence"] < done["sequence"]
        and e["kind"] == "broker_rpc_started"
        and e["data"].get("mutation") is False
        and e["data"].get("key") == digest(request)
    ]
    if not reads:
        raise PolicyError("Recovery completed target has no original native readback")
    read = reads[-1]
    row, _ = http.request("GET", actions.transport.path + "/runs/" + read["data"]["remote_run"])
    value = original_read(
        actions.transport, read["data"], request, approved_read_code(actions.transport), row
    )
    if (
        not isinstance(value, dict)
        or value.get("observed") is not True
        or {k: v for k, v in value.items() if k != "observed"} != cached
    ):
        raise PolicyError("Recovery completed target differs from its original native readback")
    proof["result"] = cached
    proof["receipt_events"].extend(read_events(events, read, row, writes[-1]["sequence"]))
    return proof


def target_read(config, journal, http, root, item, through, key):
    from . import aggregate_targets

    operations = {}
    for (raw,) in journal.connection.execute(
        "SELECT data FROM events WHERE run_id=? AND kind='effect_attempt' AND sequence<=?",
        (root, through),
    ):
        operation = json.loads(raw).get("operation") or {}
        if (
            operation.get("kind") == "broker"
            and operation.get("operation") in aggregate_targets.OPERATIONS
        ):
            if operation.get("run_id") != root:
                raise PolicyError("Recovery target descriptor belongs to another root")
            operations[digest(operation)] = operation
    for operation in operations.values():
        probe = operation["operation"] == "epic_target_probe_close"
        kind = "epic_target_probe_prepared" if probe else "epic_target_prepared"
        records = [
            e for e in journal.events(root) if e["kind"] == kind and e["sequence"] <= through
        ]
        if len(records) != 1:
            continue
        actions = target_actions(config, journal, http, operation, key)
        actions = aggregate_targets.checked(config, journal, operation, actions)
        request = {
            "method": "GET",
            "path": actions.path + "/observe",
            "payload": actions.payload("observe"),
        }
        if digest(request) != item["key"]:
            continue
        try:
            row, _ = http.request("GET", actions.transport.path + "/runs/" + item["remote_run"])
        except RemoteError as exc:
            if exc.status == 404:
                return None
            raise
        if row.get("automation_id") != actions.transport.binding["automation_id"]:
            return None
        if read_request((row.get("item") or {}).get("event", {}).get("data")) != request:
            raise PolicyError("Recovery target read differs from its original signed witness")
        return actions.transport, row, request
    return None


def integration(config, journal, http, root, item, through, key, artifacts):
    from . import epic_integration_contract as contract
    from . import epic_namespace as namespace
    from .epic_integration import Actions
    from .epic_profile import integration_policy
    from .namespace_client import namespace_policy
    from .native_broker import ScriptTransport

    if not config.get("epic_delivery"):
        return None
    cores = {}
    for (raw,) in journal.connection.execute(
        "SELECT data FROM events WHERE run_id=? AND kind='effect_attempt' AND sequence<=?",
        (root, through),
    ):
        operation = json.loads(raw).get("operation") or {}
        if operation.get("kind") == "broker" and operation.get("operation") == "epic_integration":
            core = operation["payload"]
            if (
                operation["run_id"] != root
                or operation["key"] != "integration:" + core["action_id"]
            ):
                raise PolicyError("Recovery integration descriptor differs")
            cores[digest(core)] = core
    if not cores:
        return None
    profile = {**config, "native_broker": config["epic_delivery"]["integration_broker"]}
    transport = ScriptTransport(profile, http, journal, root, control_key=True)
    try:
        row, _ = http.request("GET", transport.path + "/runs/" + item["remote_run"])
    except RemoteError as exc:
        if exc.status == 404:
            return None
        raise
    if row.get("automation_id") != transport.binding["automation_id"]:
        return None
    try:
        request = read_request((row.get("item") or {}).get("event", {}).get("data"))
        namespaced = bool(config.get("epic_origin"))
        suffix = "/epic-namespace" if namespaced else "/epic-integration"
        if (
            not key
            or digest(request) != item["key"]
            or request["path"] != "/repos/" + config["repository"] + suffix + "/observe"
        ):
            raise PolicyError("Recovery integration read scope differs")
        body = (
            namespace.verified_request(
                request["payload"], namespace_policy(config, "integration"), key
            )
            if namespaced
            else contract.verified(request["payload"], integration_policy(config), key)
        )
        if body["purpose"] != "observe":
            raise PolicyError("Recovery integration read is not observation authority")
        if namespaced:
            refs = [e for e in journal.events(root) if e["kind"] == "epic_context_reference"]
            if not refs or refs[-1]["sequence"] > through:
                raise PolicyError("Recovery integration context is not native committed")
            selected = [c for c in cores.values() if c == body["payload"]]
        else:
            selected = [c for c in cores.values() if all(body.get(k) == v for k, v in c.items())]
        if len(selected) != 1:
            raise PolicyError("Recovery integration read has no original native operation")
        actions = Actions(
            config, journal, http, root, key, body["native_identity"], artifacts=artifacts
        )
        authority = {k: body[k] for k in ("native_identity", "issued_at", "expires_at")}
        if actions._proof(selected[0], authority) != request["payload"]:
            raise PolicyError("Recovery integration read differs from its frozen graph")
        return transport, row, request
    except (ValueError, KeyError, TypeError, zlib.error) as exc:
        raise PolicyError("Recovery integration read proof differs") from exc


def legacy_integration_write(config, journal, http, operation, done, read, key, artifacts):
    from scripts.aggregate.broker_observation import integration_result

    from .aggregate_recovery_legacy import receipt
    from .epic_integration import Actions

    root, core = operation["run_id"], operation["payload"]
    actions = Actions(
        config, journal, http, root, key, read["native_identity"], artifacts=artifacts
    )
    events = journal.events(root)
    authorities = [
        e["data"]["authority"]
        for e in events
        if e["kind"] == "epic_integration_authority"
        and e["sequence"] < done["sequence"]
        and e["data"].get("action_id") == core["action_id"]
    ]
    requests = {}
    for authority in authorities:
        request = {
            "method": "NS_ACTION" if actions.namespaced else "EPIC_ACTION",
            "path": actions.path,
            "payload": actions._proof(core, authority, purpose="write"),
        }
        requests[digest(request)] = request
    submissions = [
        e
        for e in events
        if (
            e["kind"] == "broker_rpc_started"
            and e["data"].get("mutation") is True
            or e["kind"] == "broker_rpc_queued"
            and set(e["data"]) == {"key", "item_id"}
        )
        and e["sequence"] < done["sequence"]
        and e["data"].get("key") in requests
    ]
    if not submissions:
        raise PolicyError("Recovery completed integration lacks its original mutation helper")
    proof = receipt(
        actions.transport, operation, done["data"], requests[submissions[-1]["data"]["key"]]
    )
    expected = integration_result(operation, proof.pop("body"), actions)
    cached = done["data"]["result"]
    if any(cached.get(k) != v for k, v in expected.items()):
        raise PolicyError("Recovery integration contradicts its original native mutation")
    return proof


def completed_integration(config, journal, http, operation, done, native, key, artifacts):
    from .native_broker import ScriptTransport

    cached = done["data"]["result"]
    if not isinstance(cached, dict) or any(cached.get(k) != v for k, v in native.items()):
        raise PolicyError("Recovery completed integration result differs from original response")
    root = operation["run_id"]
    profile = {**config, "native_broker": config["epic_delivery"]["integration_broker"]}
    transport = ScriptTransport(profile, http, journal, root, control_key=True)
    approved = approved_read_code(transport)
    attempt = journal.connection.execute(
        "SELECT sequence,data FROM events WHERE run_id=? AND kind='effect_attempt' "
        "AND sequence<? AND json_extract(data,'$.operation.key')=? ORDER BY sequence DESC LIMIT 1",
        (root, done["sequence"], operation["key"]),
    ).fetchone()
    if attempt is None or json.loads(attempt[1]).get("operation") != operation:
        raise PolicyError("Recovery integration result has no original exact attempt")
    rows = journal.connection.execute(
        "SELECT sequence,data FROM events WHERE run_id=? AND kind='broker_rpc_started' "
        "AND sequence>? AND sequence<? AND json_extract(data,'$.mutation')=0 "
        "ORDER BY sequence DESC LIMIT 101",
        (root, attempt[0], done["sequence"]),
    ).fetchall()
    if len(rows) > 100:
        raise PolicyError("Recovery integration result history exceeds its bound")
    for read_sequence, raw in rows:
        item = json.loads(raw)
        if item.get("mutation") is not False:
            continue
        try:
            row, _ = http.request("GET", transport.path + "/runs/" + item["remote_run"])
        except RemoteError as exc:
            if exc.status == 404:
                continue
            raise
        if row.get("automation_id") != transport.binding["automation_id"]:
            continue
        request = read_request((row.get("item") or {}).get("event", {}).get("data"))
        suffix = (
            "/epic-namespace/observe" if config.get("epic_origin") else "/epic-integration/observe"
        )
        if request["path"] != "/repos/" + config["repository"] + suffix:
            continue
        body = (request.get("payload") or {}).get("body") or {}
        core = body.get("payload") if config.get("epic_origin") else body
        if not isinstance(core, dict) or core.get("action_id") != operation["payload"]["action_id"]:
            continue
        typed = integration(config, journal, http, root, item, done["sequence"], key, artifacts)
        if typed is None or typed[1] != row:
            raise PolicyError("Recovery integration original read producer differs")
        value = original_read(transport, item, request, approved, row)
        if (
            isinstance(value, dict)
            and value.get("observed") is True
            and {k: v for k, v in value.items() if k != "observed"} == cached
        ):
            if "aggregate_admission" not in config:
                proof = legacy_integration_write(
                    config, journal, http, operation, done, body, key, artifacts
                )
                proof["result"] = cached
                proof["receipt_events"].extend(
                    read_events(
                        journal.events(root),
                        {"sequence": read_sequence, "kind": "broker_rpc_started", "data": item},
                        row,
                        proof["receipt_events"][-1]["sequence"],
                    )
                )
                return proof
            return None
        raise PolicyError(
            "Recovery completed integration result differs from its original signed read"
        )
    raise PolicyError("Recovery completed integration result lacks its original signed read")


def export_completion_tails(journal, db, native, brokers, through):
    roots = {
        v["root"] for v in brokers if v.get("evidence", {}).get("kind") == "original_jira_export"
    }
    if not roots:
        return set()
    from types import SimpleNamespace

    from .jira_export import preview

    allowed = set()
    for root in roots:
        before = native.execute("SELECT document FROM epics WHERE run_id=?", (root,)).fetchone()
        current = db.execute("SELECT document FROM epics WHERE run_id=?", (root,)).fetchone()
        if before is None or current is None:
            raise PolicyError("Recovery export needs its original epic document")
        baseline, actual = json.loads(before[0]), json.loads(current[0])
        expected = json.loads(before[0])
        record = expected.get("jira_export", {})
        policy = record.get("metered_policy")
        if not isinstance(policy, dict):
            raise PolicyError("Recovery export lacks its original metered policy")
        plan = preview(
            SimpleNamespace(journal=journal, load=lambda _, baseline=baseline: baseline),
            root,
            policy,
        )
        if record.get("plan_digest") != digest(plan):
            raise PolicyError("Recovery export original plan differs")
        operations = {
            digest(op): op
            for (raw,) in native.execute(
                "SELECT data FROM events WHERE run_id=? AND kind='effect_attempt'", (root,)
            )
            if (op := json.loads(raw).get("operation", {})).get("kind") == "broker"
        }
        for proof in brokers:
            if (
                proof["root"] != root
                or proof.get("evidence", {}).get("kind") != "original_jira_export"
            ):
                continue
            operation = operations.get(proof["operation_digest"])
            result = proof["evidence"]["result"]
            if operation is None or proof["key"] != operation["key"]:
                raise PolicyError("Recovery export has no original operation")
            if operation["operation"] == "jira_export_create":
                node = operation["key"].removeprefix("jira:create:")
                specs = [s for s in plan["issues"] if s["node"] == node]
                if len(specs) != 1 or set(result) != {"id", "key"}:
                    raise PolicyError("Recovery export issue completion differs")
                if actual.get("jira_export", {}).get("issues", {}).get(node) != record[
                    "issues"
                ].get(node):
                    record["issues"][node] = {
                        **result,
                        "marker": specs[0]["marker"],
                        "state": "verified",
                    }
            elif operation["operation"] == "jira_export_link":
                specs = [s for s in plan["links"] if operation["key"] == "jira:link:" + digest(s)]
                if len(specs) != 1:
                    raise PolicyError("Recovery export link completion differs")
                spec = specs[0]
                if result != {
                    "from": record["issues"][spec["from"]]["key"],
                    "to": record["issues"][spec["to"]]["key"],
                    "type": spec["type"],
                }:
                    raise PolicyError("Recovery export link result differs")
                if actual.get("jira_export", {}).get("links", {}).get(digest(spec)) != record[
                    "links"
                ].get(digest(spec)):
                    record["links"][digest(spec)] = {**spec, "state": "verified"}
            else:
                raise PolicyError("Recovery export operation differs")
        final = actual.get("jira_export", {}).get("state")
        if final == "verified":
            if (
                set(record["issues"]) != {s["node"] for s in plan["issues"]}
                or set(record["links"]) != {digest(s) for s in plan["links"]}
                or any(
                    v.get("state") != "verified"
                    for v in [*record["issues"].values(), *record["links"].values()]
                )
            ):
                raise PolicyError("Recovery export final mapping is incomplete")
            record["state"] = "verified"
        if actual != expected:
            raise PolicyError("Recovery export document differs from original results")
        ticks = list(
            db.execute(
                "SELECT sequence,data FROM events WHERE run_id=? "
                "AND kind='epic_tick' AND sequence>?",
                (root, through),
            )
        )
        if len(ticks) > 100:
            raise PolicyError("Recovery export completion history exceeds its bound")
        for seq, raw in ticks:
            if json.loads(raw) != {
                "state": baseline["state"],
                "graph_digest": baseline["graph_digest"],
            }:
                raise PolicyError("Recovery export changed its original epic")
            allowed.add(seq)
        db.execute("UPDATE epics SET document=? WHERE run_id=?", (before[0], root))
    return allowed


def legacy_projection_tails(config, journal, profiles, through):
    from datetime import datetime

    from .credentials import DEV_SERVER
    from .jira_projection_apply import completed, intents, not_started, reconcile
    from .recovery import root_profile
    from .store import Journal

    rows = journal.connection.execute(
        "SELECT sequence,run_id,data FROM events WHERE sequence>? "
        "AND kind='jira_projection_done' ORDER BY sequence",
        (through,),
    ).fetchall()
    if len(rows) > 100:
        raise PolicyError("Recovery projection completion history exceeds its bound")
    if not rows:
        return set()
    prefix, allowed = Journal(":memory:"), set()
    try:
        journal.connection.backup(prefix.connection)
        prefix.connection.execute("DELETE FROM events WHERE sequence>?", (through,))
        for sequence, root, raw in rows:
            item = json.loads(raw)
            if item.get("attribution") != "observed_target_not_causality":
                continue
            profile = root_profile(config, prefix, root, profiles)
            if (
                "aggregate_admission" in profile
                or profile.get("server") != DEV_SERVER
                or any(profile.get(k) != config.get(k) for k in ("server", "project_id"))
            ):
                raise PolicyError("Recovery legacy projection leaves its original DEV profile")
            operations = [op for op in intents(prefix, root) if op["key"] == item.get("key")]
            if (
                len(operations) != 1
                or completed(prefix, operations[0])
                or not_started(prefix, operations[0])
            ):
                raise PolicyError("Recovery legacy projection lacks its pending source attempt")
            # Reconcile can only read Jira. Its completion event stays in this
            # disposable comparison journal; live history is never repaired.
            proof = reconcile(prefix, operations[0])
            observed = item.get("observed")
            if (
                proof.get("status") != "projected"
                or not isinstance(observed, dict)
                or set(observed) != {"status_id", "updated"}
                or observed["status_id"] != proof["observed"]["status_id"]
                or item
                != {
                    "key": operations[0]["key"],
                    "observed": observed,
                    "attribution": "observed_target_not_causality",
                }
            ):
                raise PolicyError("Recovery legacy projection differs from fresh Jira readback")
            # A later unrelated edit changes updated. This legacy marker claims
            # observed target state, never an authenticated causal transition.
            try:
                stamps = [
                    datetime.fromisoformat(value.replace("Z", "+00:00"))
                    for value in (
                        operations[0]["plan"]["expected"]["updated"],
                        observed["updated"],
                        proof["observed"]["updated"],
                    )
                ]
                if (
                    any(value.tzinfo is None for value in stamps)
                    or not stamps[0] <= stamps[1] <= stamps[2]
                ):
                    raise ValueError("Projection metadata time differs")
            except (TypeError, ValueError, AttributeError) as exc:
                raise PolicyError("Recovery legacy projection update metadata differs") from exc
            allowed.add((root, sequence, digest(item)))
        return allowed
    finally:
        prefix.close()

import json
import re

from .domain import PolicyError, digest
from .native_broker import (
    MARKER,
    NativeGithubApp,
    ScriptTransport,
    binding_matches,
    encode_request,
    mutation_request,
)
from .recovery_clients import ObservationGithub


def verify(client, operation, done):
    from scripts.aggregate.broker_observation import github_result

    from .namespace_client import role_for_config

    if type(client) is not ObservationGithub or type(client._client) is not NativeGithubApp:
        raise PolicyError("Legacy recovery requires its original native broker")
    native = client._client
    transport = native.http
    if type(transport) is not ScriptTransport or "aggregate_admission" in transport.config:
        raise PolicyError("Legacy recovery cannot substitute for aggregate accounting")
    config, journal = transport.config, transport.journal
    if role_for_config(config) == "child":
        from scripts.aggregate.broker_http import namespace_request

        request = namespace_request(config, journal, operation, native.namespace_authority)
    else:
        request = mutation_request(
            config["repository"], operation["operation"], operation["payload"]
        )
    proof = receipt(transport, operation, done, request)
    result = github_result(operation, proof["body"], allowed_paths=config["allowed_paths"])
    if result != done["result"]:
        raise PolicyError("Legacy recovery stored result contradicts native response")
    return {k: v for k, v in {**proof, "result": result}.items() if k != "body"}


def receipt(transport, operation, done, request, *, through=None, started=None):
    if "aggregate_admission" in transport.config:
        raise PolicyError("Legacy recovery cannot substitute for aggregate accounting")
    config, journal, root = transport.config, transport.journal, operation["run_id"]
    key = digest(request)
    events = journal.events(root)
    intents = [
        e
        for e in events
        if e["kind"] == "broker_intent" and e["data"].get("key") == operation["key"]
    ]
    completed = [e for e in events if e["kind"] == "broker_done" and e["data"] == done]
    from scripts.aggregate.writes import identity

    if (
        not intents
        or done is not None
        and (len(completed) != 1 or intents[-1]["data"]["identity"] != done["identity"])
        or done is None
        and (
            type(through) is not int
            or intents[-1]["sequence"] > through
            or intents[-1]["data"]["identity"] != identity(root, operation)
        )
    ):
        raise PolicyError("Legacy recovery original intent differs")
    end = completed[0]["sequence"] if done is not None else max(e["sequence"] for e in events) + 1
    attempts = [
        e
        for e in events
        if e["kind"] == "effect_attempt"
        and intents[-1]["sequence"] < e["sequence"] < end
        and e["data"].get("operation") == operation
        and (done is not None or e["sequence"] <= through)
    ]
    if not attempts:
        raise PolicyError("Legacy recovery has no original checkpointed attempt")
    tail = [e for e in events if attempts[-1]["sequence"] < e["sequence"] < end]
    submitted = [
        e for e in tail if e["kind"] == "broker_rpc_intent" and e["data"].get("key") == key
    ]
    receipts = [
        e
        for e in tail
        if e["kind"] == "broker_rpc_started"
        and e["data"].get("key") == key
        and e["data"].get("mutation") is True
    ]
    queued = [e for e in tail if e["kind"] == "broker_rpc_queued" and e["data"].get("key") == key]
    if len(receipts) > 1 or len(queued) > 1 or len(submitted) != 1 or not (receipts or queued):
        raise PolicyError("Legacy recovery original helper receipt is uncertain")
    boundary = receipts[0] if receipts else queued[0]
    if (
        submitted[0]["sequence"] >= boundary["sequence"]
        or done is None
        and boundary["data"] != started
    ):
        raise PolicyError("Legacy recovery original helper receipt is uncertain")
    if (
        submitted[0]["data"] != {"key": key}
        or queued
        and (
            set(queued[0]["data"]) != {"key", "item_id"}
            or not isinstance(queued[0]["data"]["item_id"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", queued[0]["data"]["item_id"])
            or not submitted[0]["sequence"] < queued[0]["sequence"]
            or receipts
            and queued[0]["sequence"] >= receipts[0]["sequence"]
        )
    ):
        raise PolicyError("Legacy recovery helper receipt shape differs")
    rid = (
        receipts[0]["data"]["remote_run"]
        if receipts
        else transport.assigned_run(queued[0]["data"]["item_id"], True)
    )
    if not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", rid):
        raise PolicyError("Legacy recovery helper identity differs")
    if receipts and receipts[0]["data"] != {"key": key, "remote_run": rid, "mutation": True}:
        raise PolicyError("Legacy recovery helper receipt shape differs")
    transport.scope()
    row, _ = transport.http.request("GET", transport.path + "/runs/" + rid)
    code_ref = row.get("code_ref", "")
    wire = encode_request(request, compress=config.get("broker_compress_requests", False))
    if (
        row.get("id") != rid
        or row.get("automation_id") != transport.binding["automation_id"]
        or row.get("status")
        not in (
            {"succeeded"}
            if done is not None
            else {"succeeded", "failed", "cancelled", "running", "queued", "waiting"}
        )
        or done is not None
        and row.get("output_cut") is not False
        or not isinstance(code_ref, str)
        or not re.fullmatch(r"v[1-9][0-9]*", code_ref)
        or (row.get("item") or {}).get("event", {}).get("data") != wire
    ):
        raise PolicyError("Legacy recovery native helper producer differs")
    if queued and (
        set(queued[0]["data"]) != {"key", "item_id"}
        or row.get("item_id") != queued[0]["data"]["item_id"]
        or (row.get("item") or {}).get("id") != queued[0]["data"]["item_id"]
    ):
        raise PolicyError("Legacy recovery helper queue identity differs")
    owner, _ = transport.http.request("GET", transport.path)
    code, _ = transport.http.request("GET", transport.path + "/code?version=" + code_ref[1:])
    current = code.get("current") or {}
    if (
        type(current.get("version")) is not int
        or current["version"] != int(code_ref[1:])
        or not binding_matches(owner, code, config)
    ):
        raise PolicyError("Legacy recovery original helper code differs")
    proof = {
        "kind": "original_legacy_broker",
        "run_id": rid,
        "code_ref": code_ref,
        "request_digest": key,
        "receipt_events": [
            {"sequence": e["sequence"], "kind": e["kind"], "digest": digest(e["data"])}
            for e in [submitted[0], *queued, *receipts]
        ],
    }
    if done is None:
        return proof
    lines = [
        line[len(MARKER) :]
        for line in row.get("output_tail", "").splitlines()
        if line.startswith(MARKER)
    ]
    if len(lines) != 1:
        raise PolicyError("Legacy recovery native response is incomplete")
    try:
        reply = json.loads(lines[0])
    except ValueError as exc:
        raise PolicyError("Legacy recovery native response JSON cannot be decoded") from exc
    if (
        not isinstance(reply, dict)
        or reply.get("request_digest") != key
        or type(reply.get("status")) is not int
        or not 200 <= reply["status"] < 300
        or not isinstance(reply.get("body"), dict)
    ):
        raise PolicyError("Legacy recovery native response differs")
    return {**proof, "body": reply["body"]}


def pending(config, journal, http, root, item, through, key, artifacts):
    from .aggregate_recovery import _publication_profile
    from .aggregate_recovery_reads import target_actions
    from .namespace_client import role_for_config
    from .recovery_clients import observation_client
    from .store import Journal

    queued = set(item) == {"key", "item_id"}
    if not queued and (
        set(item) != {"key", "remote_run", "mutation"} or item["mutation"] is not True
    ):
        raise PolicyError("Legacy recovery pending receipt shape differs")
    prefix = Journal(":memory:")
    try:
        journal.connection.backup(prefix.connection)
        prefix.connection.execute("DELETE FROM events WHERE sequence>?", (through,))
        operations = {
            digest(op): op
            for e in prefix.events(root)
            if e["kind"] == "effect_attempt"
            and isinstance(op := e["data"].get("operation"), dict)
            and op.get("kind") == "broker"
        }
        matches = []
        for operation in operations.values():
            if operation.get("run_id") != root:
                raise PolicyError("Legacy recovery operation belongs to another root")
            candidates = []
            if operation["operation"] in {"epic_target_revision", "epic_target_probe_close"}:
                actions = target_actions(config, prefix, http, operation, key)
                candidates = [(actions.transport, request) for request in actions.write_requests()]
            elif operation["operation"] == "epic_integration":
                from .epic_integration import Actions

                for e in prefix.events(root):
                    if (
                        e["kind"] != "epic_integration_authority"
                        or e["data"].get("action_id") != operation["payload"]["action_id"]
                    ):
                        continue
                    authority = e["data"]["authority"]
                    actions = Actions(
                        config,
                        prefix,
                        http,
                        root,
                        key,
                        authority["native_identity"],
                        artifacts=artifacts,
                    )
                    request = {
                        "method": "NS_ACTION" if actions.namespaced else "EPIC_ACTION",
                        "path": actions.path,
                        "payload": actions._proof(operation["payload"], authority, purpose="write"),
                    }
                    candidates.append((actions.transport, request))
            elif operation["operation"] in {"branch", "commit", "pr", "draft", "ready"}:
                actual = _publication_profile(config, prefix, root, key)
                client = observation_client(
                    actual,
                    prefix,
                    root,
                    http=http,
                    provided=None,
                    control_key=key,
                    artifacts=artifacts,
                    canonical_config=config,
                )
                if (
                    type(client._client) is not NativeGithubApp
                    or type(client._client.http) is not ScriptTransport
                ):
                    raise PolicyError("Legacy recovery requires its original native helper")
                if role_for_config(actual) == "child":
                    from scripts.aggregate.broker_http import namespace_request

                    request = namespace_request(
                        actual, prefix, operation, client._client.namespace_authority
                    )
                else:
                    request = mutation_request(
                        actual["repository"], operation["operation"], operation["payload"]
                    )
                candidates = [(client._client.http, request)]
            for transport, request in candidates:
                if digest(request) == item["key"]:
                    matches.append((transport, operation, request))
        if not matches and queued:
            return None
        if len(matches) != 1:
            raise PolicyError("Legacy recovery pending request lacks one original operation")
        transport, operation, request = matches[0]
        if "aggregate_admission" in transport.config:
            raise PolicyError("Legacy recovery cannot substitute for aggregate accounting")
        # The reconstructed action owns its typed scope and frozen capability.
        # Observe tail receipts on the live journal without replacing that scope.
        transport.journal = journal
        proof = receipt(transport, operation, None, request, through=through, started=item)
        return {(root, e["digest"]) for e in proof["receipt_events"]}
    finally:
        prefix.close()

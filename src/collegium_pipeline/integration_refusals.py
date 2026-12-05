import json
import re

from .domain import PolicyError, digest
from .native_broker import MARKER, encode_request

LEGACY_FILES = "98771d63dfc4c93f7d38bb56c59140c8c9fa52fc92da3c4e0831d78f70cc1896"


def reconcile(actions, operation, *, observation_only=False):
    core = operation["payload"]
    namespaced = bool(getattr(actions, "namespaced", False))
    if core["action"]["kind"] != "refresh" and not namespaced:
        return None
    actions._proof(core)
    requests = []
    for event in actions.journal.events(actions.root):
        if (
            event["kind"] != "epic_integration_authority"
            or event["data"]["action_id"] != core["action_id"]
        ):
            continue
        requests.append(
            {
                "method": "NS_ACTION" if namespaced else "EPIC_ACTION",
                "path": actions.path,
                "payload": actions._proof(core, event["data"]["authority"], purpose="write"),
            }
        )
    return reconcile_requests(
        actions.transport,
        actions.journal,
        operation,
        requests,
        config=actions.config,
        legacy_allowed=not namespaced,
        observation_only=observation_only,
    )


def reconcile_requests(
    transport,
    journal,
    operation,
    requests,
    *,
    config=None,
    legacy_allowed=False,
    mode_success=False,
    observation_only=False,
):
    root = operation["run_id"]
    config = config or {}
    core = operation["payload"]
    events = journal.events(root)
    intents = [
        e for e in events if e["kind"] == "broker_intent" and e["data"]["key"] == operation["key"]
    ]
    expected = digest(
        {"run": root, "key": operation["key"], "operation": operation["operation"], "payload": core}
    )
    if not intents or intents[-1]["data"]["identity"] != expected:
        raise PolicyError("Refusal does not match the canonical integration intent")
    transport.scope()  # Current exact role/code pin and ordinary scope checks still apply.
    approved_files_digest = transport.approved_files_digest
    intent_sequence = intents[-1]["sequence"]
    attempts = [
        e
        for e in events
        if e["kind"] == "effect_attempt"
        and e["sequence"] > intent_sequence
        and e["data"]["operation"] == operation
    ]
    if not attempts:
        return None
    cutoff = attempts[-1]["sequence"]
    requests = {digest(request): request for request in requests}
    submissions = [
        e
        for e in events
        if e["sequence"] > cutoff
        and e["kind"] == "broker_rpc_intent"
        and e["data"]["key"] in requests
    ]
    receipts = [
        e
        for e in events
        if e["sequence"] > cutoff
        and e["kind"] == "broker_rpc_started"
        and e["data"]["key"] in requests
        and e["data"].get("mutation") is True
    ]
    if not receipts and (observation_only or "aggregate_admission" not in config):
        receipts = queued_receipts(
            transport, events, cutoff, requests, causal="aggregate_admission" in config
        )
    if (
        len(submissions) != 1
        or len(receipts) != 1
        or submissions[0]["data"]["key"] != receipts[0]["data"]["key"]
        or submissions[0]["sequence"] >= receipts[0]["sequence"]
    ):
        return None  # Another or unknown dispatch can never inherit an older refusal.
    key = receipts[0]["data"]["key"]
    wire = encode_request(requests[key], compress=config.get("broker_compress_requests", False))
    for receipt in receipts:
        rid = receipt["data"]["remote_run"]
        native = receipt.get("native")
        if native is None:
            native, _ = transport.http.request("GET", transport.path + "/runs/" + rid)
        code_ref = native.get("code_ref", "")
        if (
            native.get("id") != rid
            or native.get("automation_id") != transport.binding["automation_id"]
            or native.get("status") != "succeeded"
            or native.get("output_cut") is not False
            or not isinstance(code_ref, str)
            or not re.fullmatch(r"v[1-9][0-9]*", code_ref)
            or (native.get("item") or {}).get("event", {}).get("data") != wire
        ):
            continue
        lines = [
            line[len(MARKER) :]
            for line in native.get("output_tail", "").splitlines()
            if line.startswith(MARKER)
        ]
        if len(lines) != 1:
            continue
        try:
            response = json.loads(lines[0])
        except ValueError as exc:
            raise PolicyError("Refusal native JSON cannot be decoded") from exc
        if not isinstance(response, dict) or not isinstance(response.get("body") or {}, dict):
            raise PolicyError("Refusal native response shape differs")
        body = response.get("body") or {}
        if response.get("request_digest") != key:
            continue
        code, _ = transport.http.request("GET", transport.path + "/code?version=" + code_ref[1:])
        files_digest = digest(code["current"]["files"])
        if (
            mode_success
            and operation["operation"] in {"draft", "ready"}
            and response.get("status") == 200
            and native.get("id") == rid
            and files_digest == approved_files_digest
            and body
            == {
                "pullRequest": {
                    "id": core["pullRequestId"],
                    "isDraft": operation["operation"] == "draft",
                }
            }
            and body["pullRequest"]["isDraft"] is (operation["operation"] == "draft")
        ):
            return {
                "key": operation["key"],
                "completed": True,
                "native_run": rid,
                "request_digest": key,
                "files_digest": files_digest,
            }
        if response.get("status") != 400:
            continue
        modern = (
            files_digest == approved_files_digest
            and body.get("code") == "broker_pre_effect_refused"
            and body.get("effect_not_started") is True
        )
        # Narrow migration for the immutable v2 code whose unique message is
        # emitted in child_checked before before_effect or any remote write.
        legacy = (
            legacy_allowed
            and transport.binding["automation_id"] == "aut_b0ebbd72f1bc4363b27e3fc4a0913019"
            and config["server"] == "https://agentic-platform.infrateam-dev.xyz"
            and config["project_id"] == "prj_9b04bbed49c94de99377ca21d628799f"
            and config["repository"] == "serhii-nochevnyi/collegium-pipeline"
            and code_ref == "v2"
            and files_digest == LEGACY_FILES
            and body
            == {
                "code": "broker_scope_refused",
                "message": "Child PR leaves its accepted integration revision",
            }
        )
        if not (modern or legacy):
            continue
        evidence = {
            "native_run": rid,
            "code_ref": code_ref,
            "files_digest": files_digest,
            "request_digest": key,
            "historical_code_migration": legacy,
        }
        if observation_only:
            return {"key": operation["key"], "not_started": True, "evidence": evidence}
        with journal.transaction():
            journal.record(root, "epic_integration_refusal", evidence)
            journal.record(root, "effect_not_started", {"operation": operation})
            journal.record(
                root,
                "broker_not_started",
                {
                    "key": operation["key"],
                    "identity": expected,
                    "intent_sequence": intents[-1]["sequence"],
                    "descriptor_digest": digest(operation),
                    "evidence": evidence,
                },
            )
        return {"key": operation["key"], "not_started": True, "evidence": evidence}

    return None


def recovery_tails(config, journal, http, profiles, through, key, artifacts):
    from .epic_integration import Actions
    from .recovery import root_profile
    from .store import Journal

    rows = list(
        journal.connection.execute(
            "SELECT sequence,run_id,kind,data FROM events WHERE sequence>? ORDER BY sequence",
            (through,),
        )
    )
    starts = [i for i, row in enumerate(rows) if row[2] == "epic_integration_refusal"]
    if len(starts) > 100:
        raise PolicyError("Recovery refusal history exceeds its bound")
    if not starts:
        return set()
    prefix, allowed, seen = Journal(":memory:"), set(), set()
    try:
        journal.connection.backup(prefix.connection)
        prefix.connection.execute("DELETE FROM events WHERE sequence>?", (through,))
        for i in starts:
            tail = rows[i : i + 3]
            root = rows[i][1]
            if len(tail) != 3 or any(row[1] != root for row in tail):
                raise PolicyError("Recovery refusal tail is incomplete")
            operation = json.loads(tail[1][3]).get("operation", {})
            events = prefix.events(root)
            attempts = [
                e["kind"]
                for e in events
                if e["kind"] in {"effect_attempt", "effect_not_started"}
                and e["data"] == {"operation": operation}
            ]
            if (
                operation.get("kind") != "broker"
                or operation.get("run_id") != root
                or operation.get("operation") != "epic_integration"
                or digest(operation) in seen
                or not attempts
                or attempts[-1] != "effect_attempt"
                or any(
                    e["kind"] == "broker_done" and e["data"].get("key") == operation.get("key")
                    for e in events
                )
            ):
                raise PolicyError("Recovery refusal has no original checkpointed operation")
            seen.add(digest(operation))
            profile = root_profile(config, prefix, root, profiles)
            if "aggregate_admission" in profile:
                raise PolicyError("Recovery legacy refusal cannot replace aggregate accounting")
            authorities = [
                e["data"]["authority"]
                for e in events
                if e["kind"] == "epic_integration_authority"
                and e["data"].get("action_id") == operation["payload"]["action_id"]
            ]
            if not authorities:
                raise PolicyError("Recovery refusal lacks original authority")
            actions = Actions(
                profile,
                prefix,
                http,
                root,
                key,
                authorities[-1]["native_identity"],
                artifacts=artifacts,
            )
            actions.journal = actions.transport.journal = journal
            proof = reconcile(actions, operation, observation_only=True)
            if not proof or proof.get("not_started") is not True:
                raise PolicyError("Recovery refusal lacks original native evidence")
            intents = [
                e
                for e in events
                if e["kind"] == "broker_intent" and e["data"].get("key") == operation["key"]
            ]
            if not intents:
                raise PolicyError("Recovery refusal lacks original broker intent")
            evidence = proof["evidence"]
            expected = [
                ("epic_integration_refusal", evidence),
                ("effect_not_started", {"operation": operation}),
                (
                    "broker_not_started",
                    {
                        "key": operation["key"],
                        "identity": intents[-1]["data"]["identity"],
                        "intent_sequence": intents[-1]["sequence"],
                        "descriptor_digest": digest(operation),
                        "evidence": evidence,
                    },
                ),
            ]
            if [(r[2], json.loads(r[3])) for r in tail] != expected:
                raise PolicyError("Recovery refusal tail differs from original native evidence")
            tick = {"operation": {"kind": "tick", "run_id": root}}
            for kind in ("effect_attempt", "effect_not_started"):
                pos = i + len(tail)
                if (
                    pos < len(rows)
                    and rows[pos][1:3] == (root, kind)
                    and json.loads(rows[pos][3]) == tick
                ):
                    tail.append(rows[pos])
                else:
                    break
            allowed.update((r[1], r[0], digest(json.loads(r[3]))) for r in tail)
        return allowed
    finally:
        prefix.close()


def queued_receipts(transport, events, cutoff, requests, *, causal=True):
    """Normalize a genuine saved queue receipt; never invent a started event."""
    queued = [
        e
        for e in events
        if e["sequence"] > cutoff
        and e["kind"] == "broker_rpc_queued"
        and e["data"]["key"] in requests
    ]
    if len(queued) != 1:
        return []
    queue = queued[0]
    fields = {"key", "item_id", "causal_receipt"} if causal else {"key", "item_id"}
    if set(queue["data"]) != fields or causal and queue["data"]["causal_receipt"] is not True:
        return []
    rid = transport.assigned_run(queue["data"]["item_id"], True)
    native, _ = transport.http.request("GET", transport.path + "/runs/" + rid)
    if (
        native.get("id") != rid
        or native.get("automation_id") != transport.binding["automation_id"]
        or native.get("item_id") != queue["data"]["item_id"]
        or (native.get("item") or {}).get("id") != queue["data"]["item_id"]
    ):
        return []
    return [{**queue, "data": {**queue["data"], "remote_run": rid}, "native": native}]

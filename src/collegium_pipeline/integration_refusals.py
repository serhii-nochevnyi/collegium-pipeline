"""Read-only proof of a pinned executor's pre-write integration refusal."""

import json
import re

from .domain import PolicyError, digest
from .native_broker import MARKER, encode_request

LEGACY_FILES = "98771d63dfc4c93f7d38bb56c59140c8c9fa52fc92da3c4e0831d78f70cc1896"


def reconcile(actions, operation):
    """Never infer no effect from an ordinary HTTP 400 or a missing Git marker."""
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
    """Only a pinned typed receipt for the latest exact attempt proves no effect."""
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
    if observation_only and not receipts and "aggregate_admission" in config:
        from scripts.aggregate.broker_observation import queued_receipts

        receipts = queued_receipts(transport, events, cutoff, requests)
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
            (observation_only and native.get("id") != rid)
            or native.get("automation_id") != transport.binding["automation_id"]
            or native.get("status") != "succeeded"
            or native.get("output_cut") is not False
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
        response = json.loads(lines[0])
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

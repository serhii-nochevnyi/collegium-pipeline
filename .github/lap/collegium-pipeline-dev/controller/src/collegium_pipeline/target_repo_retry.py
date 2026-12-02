"""Renew only an unchanged target whose exact prior dispatch is proven unstarted."""

import copy

from . import epic_integration_contract as contract
from . import target_prepare, target_repo, target_repo_authority, target_revision
from .broker import broker_unstarted
from .domain import PolicyError


def wire(body, frame, authorization):
    return {
        "capability": body["capability"],
        "request": {
            "proof": frame,
            **{k: body["prepared"][k] for k in ("children", "settlement")},
        },
        "authorization": authorization,
    }


def checked(proof, body, original_digest, ceiling, key):
    if (
        not isinstance(proof, dict)
        or set(proof) != {"body", "mac"}
        or not isinstance(proof["body"], dict)
        or proof != contract.signed(proof["body"], key)
    ):
        raise PolicyError("Repository target retry needs its signed original witness")
    value = proof["body"]
    if (
        set(value)
        != {"schema_version", "original_digest", "no_effect_sequence", "write", "authorization"}
        or value["schema_version"] != "epic-target-repo-retry/v1"
        or value["original_digest"] != original_digest
        or type(value["no_effect_sequence"]) is not int
        or value["no_effect_sequence"] < 0
    ):
        raise PolicyError("Repository target retry changed its original intent")
    request = wire(body, value["write"], value["authorization"])
    auth, _, _ = target_repo_authority.checked(request, ceiling, key)
    if auth["purpose"] != "write" or value["write"]["body"]["core"] != body["prepared"]["core"]:
        raise PolicyError("Repository retry cannot replace its original target effect")
    return value


def settled_again(engine, action):
    """Exclude only completed typed no-effect target RPCs, never unknown handles."""
    journal, root, descriptor = engine.journal, action.root, action.descriptor()
    requests = {contract.identity(request) for request in action.write_requests()}
    events = journal.events(root)
    excluded = set()
    for event in events:
        if event["kind"] != "broker_rpc_started" or event["data"]["key"] not in requests:
            continue
        data = event["data"]
        releases = [
            e
            for e in events
            if e["kind"] == "broker_not_started"
            and e["sequence"] > event["sequence"]
            and e["data"].get("descriptor_digest") == contract.identity(descriptor)
            and e["data"].get("evidence", {}).get("request_digest") == data["key"]
            and e["data"].get("evidence", {}).get("native_run") == data["remote_run"]
        ]
        if not releases:
            raise PolicyError("Repository target retry has an unresolved original RPC")
        excluded.add(data["key"])

    class SettledJournal:
        def __getattr__(self, name):
            return getattr(journal, name)

        def events(self, member):
            return [
                e
                for e in journal.events(member)
                if not (
                    member == root
                    and e["kind"]
                    in {
                        "broker_rpc_intent",
                        "broker_rpc_queued",
                        "broker_rpc_started",
                        "broker_rpc_refused",
                    }
                    and e["data"].get("key") in excluded
                )
            ]

    view = copy.copy(engine)
    view.journal = SettledJournal()
    again = target_prepare.prepare(
        view,
        root,
        action.policy,
        intent_timestamp=action.prepared["core"]["intent_timestamp"],
    )
    if again != action.prepared:
        raise PolicyError("Repository retry requires the unchanged settled original graph")


def prepare(engine, action, identity, event, key, *, timestamp):
    descriptor = action.descriptor()
    events = engine.journal.events(action.root)
    intents = [
        e for e in events if e["kind"] == "broker_intent" and e["data"]["key"] == descriptor["key"]
    ]
    expected = contract.identity(
        {
            "run": action.root,
            "key": descriptor["key"],
            "operation": descriptor["operation"],
            "payload": descriptor["payload"],
        }
    )
    if any(e["kind"] == "broker_done" and e["data"]["key"] == descriptor["key"] for e in events):
        return False
    if intents and not broker_unstarted(engine.journal, action.root, descriptor["key"], expected):
        action.reconcile_refusal()
        if not broker_unstarted(engine.journal, action.root, descriptor["key"], expected):
            return False
    settled_again(engine, action)
    previous_issued = [action.body["write"]["body"]["issued_at"]]
    previous_issued.extend(value["write"]["body"]["issued_at"] for value in action.renewals)
    timestamp = max(int(timestamp), max(previous_issued) + 1)
    frame = target_revision.request(
        action.prepared["core"],
        action.policy,
        key,
        purpose="write",
        native_identity=identity,
        issued_at=timestamp,
        expires_at=timestamp + 900,
    )
    ceiling = target_repo.policy_for_config(engine.config)
    request = target_repo_authority.request(
        action.body["capability"],
        {"proof": frame, **{k: action.prepared[k] for k in ("children", "settlement")}},
        "target",
        event,
        ceiling,
        key,
    )
    target_repo_authority.owner_checked(request, ceiling, key, engine.http)
    proof = contract.signed(
        {
            "schema_version": "epic-target-repo-retry/v1",
            "original_digest": action.original_digest,
            "no_effect_sequence": intents[-1]["sequence"] if intents else 0,
            "write": frame,
            "authorization": request["authorization"],
        },
        key,
    )
    checked(proof, action.body, action.original_digest, ceiling, key)
    engine.journal.record(action.root, "epic_target_repo_retry", proof)
    return True


def values(body, journal, root, ceiling, key):
    """Validate every renewal against its earlier exact proven-no-effect intent."""
    core = body["prepared"]["core"]
    descriptor = {
        "kind": "broker",
        "run_id": root,
        "key": "target:" + contract.identity(core),
        "operation": "epic_target_revision",
        "payload": core,
    }
    original_digest = contract.identity(contract.signed(body, key))
    issued = body["write"]["body"]["issued_at"]
    result, events = [], journal.events(root)
    for event in events:
        if event["kind"] != "epic_target_repo_retry":
            continue
        value = checked(event["data"], body, original_digest, ceiling, key)
        earlier = [e for e in events if e["sequence"] < event["sequence"]]
        intents = [
            e
            for e in earlier
            if e["kind"] == "broker_intent" and e["data"]["key"] == descriptor["key"]
        ]
        if (
            value["write"]["body"]["issued_at"] <= issued
            or value["no_effect_sequence"] != (intents[-1]["sequence"] if intents else 0)
            or any(
                e["kind"] == "broker_done" and e["data"]["key"] == descriptor["key"]
                for e in earlier
            )
            or intents
            and not any(
                e["kind"] == "broker_not_started"
                and e["sequence"] > intents[-1]["sequence"]
                and e["data"].get("intent_sequence") == intents[-1]["sequence"]
                and e["data"].get("descriptor_digest") == contract.identity(descriptor)
                for e in earlier
            )
        ):
            raise PolicyError(
                "Repository target renewal lacks its earlier exact no-effect boundary"
            )
        issued = value["write"]["body"]["issued_at"]
        result.append(value)
    return result

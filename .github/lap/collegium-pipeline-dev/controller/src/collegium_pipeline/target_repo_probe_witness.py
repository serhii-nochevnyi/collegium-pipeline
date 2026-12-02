"""Frozen repository RPC frames for the original probe's final close only."""

import copy

from . import epic_integration_contract as contract
from . import target_probe_client, target_repo, target_repo_authority
from .domain import PolicyError

SCHEMA = "epic-target-repo-probe-prepared/v1"
BASE_FIELDS = frozenset(
    {"schema_version", "target_prepared_digest", "policy", "core", "write", "observe"}
)


def wire(original, frame, authorization):
    return {
        "capability": original["capability"],
        "request": {"proof": frame},
        "authorization": authorization,
    }


def checked(proof, config, journal, root, key):
    if (
        not key
        or not isinstance(proof, dict)
        or set(proof) != {"body", "mac"}
        or not isinstance(proof["body"], dict)
        or proof != contract.signed(proof["body"], key)
    ):
        raise PolicyError("Repository probe needs its signed original witness")
    body = proof["body"]
    if (
        set(body) != BASE_FIELDS | {"owner_authority"}
        or body["schema_version"] != SCHEMA
        or not isinstance(body["owner_authority"], dict)
        or set(body["owner_authority"]) != {"write", "observe"}
    ):
        raise PolicyError("Repository probe witness fields changed")
    legacy = {k: body[k] for k in BASE_FIELDS}
    legacy["schema_version"] = "epic-target-probe-prepared/v1"
    _, original = target_probe_client.checked(
        contract.signed(legacy, key), config, journal, root, key
    )
    if original["schema_version"] != "epic-target-repo-prepared/v1":
        raise PolicyError("Repository probe cannot borrow a literal target admission")
    ceiling = target_repo.policy_for_config(config)
    for purpose in ("write", "observe"):
        auth, _, _ = target_repo_authority.checked(
            wire(original, body[purpose], body["owner_authority"][purpose]),
            ceiling,
            key,
        )
        if auth["operation"] != "probe-close" or auth["purpose"] != purpose:
            raise PolicyError("Repository probe witness changed its exact operation or purpose")
    if (
        body["owner_authority"]["write"]["body"]["event_digest"]
        != body["owner_authority"]["observe"]["body"]["event_digest"]
    ):
        raise PolicyError("Repository probe observation replaced its original native event")
    return body, original


def authorization(original, frame, event, config, key):
    return target_repo_authority.request(
        original["capability"],
        {"proof": frame},
        "probe-close",
        event,
        target_repo.policy_for_config(config),
        key,
    )["authorization"]


def seal(body, config, original, event, key):
    value = copy.deepcopy(body)
    value["schema_version"] = SCHEMA
    value["owner_authority"] = {
        purpose: authorization(original, body[purpose], event, config, key)
        for purpose in ("write", "observe")
    }
    return contract.signed(value, key)


def renewals(body, original, config, journal, root, key):
    events, result = journal.events(root), []
    original_digest = contract.identity(contract.signed(body, key))
    core = body["core"]
    descriptor = target_probe_client.descriptor_for(root, core)
    issued = body["write"]["body"]["issued_at"]
    for event in events:
        if event["kind"] != "epic_target_probe_retry":
            continue
        proof, value = event["data"], event["data"].get("body", {})
        if (
            proof != contract.signed(value, key)
            or set(value)
            != {"schema_version", "original_digest", "no_effect_sequence", "write", "authorization"}
            or value["schema_version"] != "epic-target-repo-probe-retry/v1"
            or value["original_digest"] != original_digest
            or type(value["no_effect_sequence"]) is not int
        ):
            raise PolicyError("Repository probe retry changed its original witness")
        auth, _, _ = target_repo_authority.checked(
            wire(original, value["write"], value["authorization"]),
            target_repo.policy_for_config(config),
            key,
        )
        earlier = [e for e in events if e["sequence"] < event["sequence"]]
        intents = [
            e
            for e in earlier
            if e["kind"] == "broker_intent" and e["data"]["key"] == descriptor["key"]
        ]
        if (
            auth["operation"] != "probe-close"
            or auth["purpose"] != "write"
            or value["write"]["body"]["core"] != core
            or auth["issued_at"] <= issued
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
            raise PolicyError("Repository probe retry lacks the original no-effect boundary")
        issued = auth["issued_at"]
        result.append(value)
    return result


def validate_checkpoint(config, journal, root, value, key, *, origin_event=None):
    records = [e["data"] for e in journal.events(root) if e["kind"] == "epic_target_probe_prepared"]
    if len(records) != 1:
        raise PolicyError("Repository probe checkpoint needs its one original witness")
    body, original = checked(records[0], config, journal, root, key)
    retries = renewals(body, original, config, journal, root, key)
    auth = (retries[-1]["authorization"] if retries else body["owner_authority"]["write"])["body"]
    if (
        value["operation"] != target_probe_client.descriptor_for(root, body["core"])
        or value["identity"] != auth["native_identity"]
        or origin_event is not None
        and contract.identity(origin_event) != auth["event_digest"]
    ):
        raise PolicyError("Repository probe checkpoint changed original owner, event or action")

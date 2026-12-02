"""Versioned durable admission and original RPC witnesses for repository targets."""

import copy

from . import epic_integration_contract as contract
from . import target_client, target_repo, target_repo_authority
from .config import config_digest
from .domain import PolicyError

SCHEMA = "epic-target-repo-prepared/v1"
BASE_FIELDS = frozenset(
    {
        "schema_version",
        "profile_digest",
        "binding",
        "policy",
        "prepared",
        "write",
        "observe",
    }
)


def checked(proof, config, root, key):
    if (
        not key
        or not isinstance(proof, dict)
        or set(proof) != {"body", "mac"}
        or not isinstance(proof["body"], dict)
        or proof != contract.signed(proof["body"], key)
    ):
        raise PolicyError("Repository target witness requires its original signature")
    body = proof["body"]
    if (
        set(body) != BASE_FIELDS | {"capability", "owner_authority"}
        or body["schema_version"] != SCHEMA
    ):
        raise PolicyError("Repository target witness fields changed")
    ceiling = target_repo.policy_for_config(config)
    cap = target_repo.checked(body["capability"], ceiling, key)
    policy, _ = target_repo.literal_policies(body["capability"], ceiling, key)
    if (
        cap["context"]["origin"]["root_id"] != root
        or cap["context"]["config_digest"] != config_digest(config)
        or cap["grant"] != config.get("epic_execution", {}).get("target_policy")
        or body["policy"] != policy
        or body["binding"] != cap["grant"]["helper_binding"]
        or not isinstance(body["owner_authority"], dict)
        or set(body["owner_authority"]) != {"write", "observe"}
    ):
        raise PolicyError("Repository target witness differs from its frozen admitted grant")
    # Reuse every original settlement/core/purpose/owner check. The outer v2
    # signature was checked first; this projection is never a stored v1 witness.
    legacy = {k: body[k] for k in BASE_FIELDS}
    legacy["schema_version"] = "epic-target-prepared/v1"
    target_client.checked(contract.signed(legacy, key), config, root, key)
    for purpose in ("write", "observe"):
        wire = payload(body, purpose)
        auth, actual_policy, _ = target_repo_authority.checked(wire, ceiling, key)
        if actual_policy != policy or auth["purpose"] != purpose or auth["operation"] != "target":
            raise PolicyError("Repository target witness changed its original RPC authority")
    if (
        body["owner_authority"]["write"]["body"]["event_digest"]
        != body["owner_authority"]["observe"]["body"]["event_digest"]
    ):
        raise PolicyError("Repository target observation replaced its original native event")
    return body


def payload(body, purpose):
    if purpose not in {"write", "observe"}:
        raise PolicyError("Repository target witness has no such effect purpose")
    return {
        "capability": body["capability"],
        "request": {
            "proof": body[purpose],
            **{k: body["prepared"][k] for k in ("children", "settlement")},
        },
        "authorization": body["owner_authority"][purpose],
    }


def create(config, root, capability, prepared, frames, event, key):
    """Seal complete original request pairs; does not launch or authorize an effect."""
    ceiling = target_repo.policy_for_config(config)
    cap = target_repo.checked(capability, ceiling, key)
    policy, _ = target_repo.literal_policies(capability, ceiling, key)
    authorizations = {}
    for purpose in ("write", "observe"):
        inner = {"proof": frames[purpose], **{k: prepared[k] for k in ("children", "settlement")}}
        authorizations[purpose] = target_repo_authority.request(
            capability,
            inner,
            "target",
            event,
            ceiling,
            key,
        )["authorization"]
    body = {
        "schema_version": SCHEMA,
        "profile_digest": config_digest(config),
        "binding": copy.deepcopy(cap["grant"]["helper_binding"]),
        "policy": policy,
        "prepared": copy.deepcopy(prepared),
        **copy.deepcopy(frames),
        "capability": copy.deepcopy(capability),
        "owner_authority": authorizations,
    }
    proof = contract.signed(body, key)
    checked(proof, config, root, key)
    return proof


def validate_checkpoint(config, journal, root, value, key, *, origin_event=None):
    records = [e["data"] for e in journal.events(root) if e["kind"] == "epic_target_prepared"]
    if len(records) != 1:
        raise PolicyError("Repository target checkpoint needs its single original witness")
    body = checked(records[0], config, root, key)
    core = body["prepared"]["core"]
    expected = {
        "kind": "broker",
        "run_id": root,
        "key": "target:" + contract.identity(core),
        "operation": "epic_target_revision",
        "payload": core,
    }
    from .target_repo_retry import values

    renewals = values(body, journal, root, target_repo.policy_for_config(config), key)
    auth = (renewals[-1]["authorization"] if renewals else body["owner_authority"]["write"])["body"]
    if (
        value["operation"] != expected
        or value["identity"] != auth["native_identity"]
        or origin_event is not None
        and contract.identity(origin_event) != auth["event_digest"]
    ):
        raise PolicyError("Repository target checkpoint changed original owner, event or action")
    return body

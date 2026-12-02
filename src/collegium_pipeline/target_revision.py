"""Pure, separately scoped target-revision contract; grants no installed authority.

Original admission and namespace pins remain immutable. A future adapter must
independently authenticate the current native operation and settle old writers
before a request verified here may reach the Git backend.
"""

import hashlib
import hmac
import json
import re

from . import epic_integration_contract as contract

DOMAIN = "epic-target-revision/v1"


def policy_checked(policy):
    fields = {
        "schema_version",
        "server",
        "project_id",
        "owner",
        "repository",
        "repository_id",
        "root_id",
        "integration_branch",
        "final_branch",
        "origin_digest",
        "config_digest",
        "graph_digest",
        "bootstrap_digest",
        "admission_target",
        "children",
        "allowed_paths",
        "original_helpers",
        "original_helper_pins",
    }
    if not isinstance(policy, dict) or set(policy) != fields:
        raise ValueError("An exact, separately installed target-revision policy is required")
    root = contract.uuid(policy["root_id"])
    if (
        policy["schema_version"] != "epic-target-policy/v1"
        or policy["server"] != "https://agentic-platform.infrateam-dev.xyz"
        or not isinstance(policy["project_id"], str)
        or not re.fullmatch(r"prj_[a-f0-9]{32}", policy["project_id"])
        or policy["integration_branch"] != "collegium-integration/" + root
    ):
        raise ValueError("Target revision requires its exact DEV root and project")
    for field in ("origin_digest", "config_digest", "graph_digest", "bootstrap_digest"):
        contract.sha(policy[field], 64)
    contract.sha(policy["admission_target"])
    children = policy["children"]
    if (
        not isinstance(children, dict)
        or not 1 <= len(children) <= 100
        or any(
            not isinstance(k, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", k)
            for k in children
        )
        or len(set(children.values())) != len(children)
    ):
        raise ValueError("Target revision requires the complete original child identities")
    for child in children.values():
        contract.uuid(child)
    helpers = policy["original_helpers"]
    if (
        not isinstance(helpers, list)
        or len(helpers) != 3
        or len(set(helpers)) != 3
        or helpers != sorted(helpers)
        or policy["owner"] in helpers
        or any(not isinstance(h, str) or not re.fullmatch(r"aut_[a-f0-9]{32}", h) for h in helpers)
    ):
        raise ValueError("Target policy needs its three original scoped helper identities")
    pins = policy["original_helper_pins"]
    if not isinstance(pins, dict) or set(pins) != set(helpers):
        raise ValueError("Target policy needs all original helper code/ownership pins")
    for pin in pins.values():
        contract.sha(pin, 64)
    # Reuse the repository/ref/path validation without granting that old role.
    literal = {
        k: policy[k]
        for k in (
            "server",
            "project_id",
            "owner",
            "repository",
            "repository_id",
            "integration_branch",
            "final_branch",
            "allowed_paths",
        )
    }
    literal.update(
        schema_version="epic-integration-policy/v2",
        child_refresh=True,
        ci_probe=True,
        required_checks=[{"name": "unused", "app_slug": "unused"}],
    )
    contract.policy_checked(
        literal,
        {
            "repository": policy["repository"],
            "base_branch": policy["integration_branch"],
            "allowed_paths": policy["allowed_paths"],
        },
    )
    if not isinstance(policy["allowed_paths"], list) or not policy["allowed_paths"]:
        raise ValueError("Target revision needs bounded accepted paths")
    contract.paths_checked(policy["allowed_paths"], policy["allowed_paths"])
    return policy


def core_checked(core, policy):
    policy_checked(policy)
    if (
        not isinstance(core, dict)
        or set(core)
        != {
            "schema_version",
            "policy_digest",
            "expected_head",
            "target_head",
            "hold_digest",
            "child_receipts_digest",
            "sequence",
            "previous",
            "intent_timestamp",
            "settlement_digest",
        }
        or core["schema_version"] != DOMAIN
        or core["policy_digest"] != contract.identity(policy)
        or type(core["sequence"]) is not int
        or core["sequence"] != 1
        or core["previous"] is not None
        or type(core["intent_timestamp"]) is not int
        or core["intent_timestamp"] < 0
    ):
        raise ValueError("Only the first exact installed target revision is supported")
    for field in ("expected_head", "target_head"):
        contract.sha(core[field])
    for field in ("hold_digest", "child_receipts_digest", "settlement_digest"):
        contract.sha(core[field], 64)
    if core["target_head"] in {policy["admission_target"], core["expected_head"]}:
        raise ValueError("Target revision requires a distinct changed target")
    return core


def request(core, policy, key, *, purpose, native_identity, issued_at, expires_at):
    core_checked(core, policy)
    body = {
        "schema_version": "epic-target-request/v1",
        "core": core,
        "action_id": contract.identity(core),
        "purpose": purpose,
        "native_identity": native_identity,
        "issued_at": issued_at,
        "expires_at": expires_at,
    }
    proof = contract.signed(body, key)
    return verified(proof, policy, key)


def verified(proof, policy, key):
    if (
        not isinstance(key, str)
        or not key
        or not isinstance(proof, dict)
        or set(proof) != {"body", "mac"}
        or not isinstance(proof["mac"], str)
        or not hmac.compare_digest(contract.signed(proof["body"], key)["mac"], proof["mac"])
    ):
        raise ValueError("Target request requires its original signature")
    body = proof["body"]
    if (
        not isinstance(body, dict)
        or set(body)
        != {
            "schema_version",
            "core",
            "action_id",
            "purpose",
            "native_identity",
            "issued_at",
            "expires_at",
        }
        or body["schema_version"] != "epic-target-request/v1"
        or body["purpose"] not in {"write", "observe"}
    ):
        raise ValueError("Target request has unexpected authority fields")
    core_checked(body["core"], policy)
    if body["action_id"] != contract.identity(body["core"]):
        raise ValueError("Target action identity differs")
    identity = body["native_identity"]
    if not isinstance(identity, dict) or set(identity) != {"automation_id", "run_id", "attempt_id"}:
        raise ValueError("Target request needs its exact native owner")
    for field, prefix in (("automation_id", "aut"), ("run_id", "run"), ("attempt_id", "att")):
        if not isinstance(identity[field], str) or not re.fullmatch(
            prefix + r"_[a-f0-9]{32}", identity[field]
        ):
            raise ValueError("Target request needs canonical native identities")
    if identity["automation_id"] != policy["owner"]:
        raise ValueError("Target revision belongs to another controller")
    if (
        type(body["issued_at"]) is not int
        or type(body["expires_at"]) is not int
        or body["issued_at"] < body["core"]["intent_timestamp"]
        or not 1 <= body["expires_at"] - body["issued_at"] <= 900
    ):
        raise ValueError("Target request needs a bounded original authority window")
    return proof


def commit_identity(core, policy, key, *, tree):
    """Independent identity of the helper's exact unsigned canonical Git object."""
    proof = receipt(core, policy, key, tree=tree)
    date = str(core["intent_timestamp"]) + " +0000"
    identity = "Collegium integration <collegium@users.noreply.github.com> " + date
    raw = (
        "tree "
        + tree
        + "\nparent "
        + core["expected_head"]
        + "\nparent "
        + core["target_head"]
        + "\nauthor "
        + identity
        + "\ncommitter "
        + identity
        + "\n\nRefresh accepted epic final target\n\nCollegium-Epic-Target: "
        + json.dumps(proof, sort_keys=True)
        + "\n"
    ).encode()
    return hashlib.sha1(b"commit " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def receipt(core, policy, key, *, tree):
    core_checked(core, policy)
    return contract.signed(
        {
            "schema_version": "epic-target-receipt/v1",
            "action_id": contract.identity(core),
            "policy_digest": contract.identity(policy),
            "root_id": policy["root_id"],
            "graph_digest": policy["graph_digest"],
            "config_digest": policy["config_digest"],
            "ref": policy["integration_branch"],
            "parents": [core["expected_head"], core["target_head"]],
            "tree": contract.sha(tree),
        },
        key,
    )

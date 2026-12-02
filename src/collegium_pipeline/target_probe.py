"""Separate exact-probe closure capability following a signed target revision."""

import hmac
import re
import time
from urllib.parse import quote

from . import epic_integration_contract as contract
from . import target_authority as authority
from . import target_revision as target


class CloseOutcomeUnknown(RuntimeError):
    """The original close intent must be observed before any retry."""


def pr_checked(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"number", "node_id"}
        or type(value["number"]) is not int
        or value["number"] < 1
        or not isinstance(value["node_id"], str)
        or not re.fullmatch(r"[A-Za-z0-9_=-]{1,200}", value["node_id"])
    ):
        raise ValueError("Probe closure requires an exact provider PR identity")
    return value


def policy_checked(policy, revision_policy):
    target.policy_checked(revision_policy)
    if (
        not isinstance(policy, dict)
        or set(policy)
        != {"schema_version", "target_policy_digest", "probe", "creation_digest", "required_checks"}
        or policy["schema_version"] != "epic-target-probe-policy/v1"
        or policy["target_policy_digest"] != contract.identity(revision_policy)
    ):
        raise ValueError("A separate literal original-probe policy is required")
    pr_checked(policy["probe"])
    contract.sha(policy["creation_digest"], 64)
    checks = policy["required_checks"]
    if (
        not isinstance(checks, list)
        or not 1 <= len(checks) <= 50
        or any(
            not isinstance(c, dict)
            or set(c) != {"name", "app_slug"}
            or any(
                not isinstance(c[k], str) or not 1 <= len(c[k]) <= 200 for k in ("name", "app_slug")
            )
            for c in checks
        )
        or len({c["name"] for c in checks}) != len(checks)
    ):
        raise ValueError("Probe closure requires pinned CI checks and providers")
    return policy


def core_checked(core, policy, revision_policy, key):
    policy_checked(policy, revision_policy)
    if (
        not isinstance(core, dict)
        or set(core)
        != {"schema_version", "policy_digest", "target_core", "receipt", "head", "final_pr"}
        or core["schema_version"] != "epic-target-probe-close/v1"
        or core["policy_digest"] != contract.identity(policy)
    ):
        raise ValueError("Probe close intent differs from its separate capability")
    original = target.core_checked(core["target_core"], revision_policy)
    receipt = core["receipt"]
    if (
        not isinstance(receipt, dict)
        or set(receipt) != {"body", "mac"}
        or not isinstance(receipt["body"], dict)
    ):
        raise ValueError("Probe closure needs the original target receipt")
    tree = receipt["body"].get("tree")
    contract.sha(tree)
    if receipt != target.receipt(original, revision_policy, key, tree=tree):
        raise ValueError("Probe closure changed its original signed target receipt")
    if core["head"] != target.commit_identity(original, revision_policy, key, tree=tree):
        raise ValueError("Probe closure head is not the canonical adopted target commit")
    pr_checked(core["final_pr"])
    if core["final_pr"] == policy["probe"]:
        raise ValueError("The temporary probe cannot substitute for the final PR")
    return core


def request(core, policy, revision_policy, key, *, purpose, identity, issued_at, expires_at):
    core_checked(core, policy, revision_policy, key)
    value = contract.signed(
        {
            "schema_version": "epic-target-probe-authority/v1",
            "core": core,
            "purpose": purpose,
            "native_identity": identity,
            "issued_at": issued_at,
            "expires_at": expires_at,
        },
        key,
    )
    verified(value, policy, revision_policy, key)
    return value


def verified(proof, policy, revision_policy, key):
    if (
        not key
        or not isinstance(proof, dict)
        or set(proof) != {"body", "mac"}
        or not isinstance(proof["mac"], str)
        or not hmac.compare_digest(proof["mac"], contract.signed(proof["body"], key)["mac"])
    ):
        raise ValueError("Probe closure needs its signed original authority")
    body = proof["body"]
    if (
        not isinstance(body, dict)
        or set(body)
        != {"schema_version", "core", "purpose", "native_identity", "issued_at", "expires_at"}
        or body["schema_version"] != "epic-target-probe-authority/v1"
        or body["purpose"] not in {"write", "observe"}
    ):
        raise ValueError("Probe closure authority fields changed")
    core_checked(body["core"], policy, revision_policy, key)
    # Reuse canonical owner/time shape checks without granting target Git writes.
    target.request(
        body["core"]["target_core"],
        revision_policy,
        key,
        purpose=body["purpose"],
        native_identity=body["native_identity"],
        issued_at=body["issued_at"],
        expires_at=body["expires_at"],
    )
    return body


def apply(proof, policy, revision_policy, key, http, read, write, *, now=time.time):
    """Only PATCH the literal owned probe closed after exact final-PR green CI."""
    import epic_integration_broker as integration

    frame = verified(proof, policy, revision_policy, key)
    core = frame["core"]
    observing = frame["purpose"] == "observe"
    owner = {
        "core": core["target_core"],
        "purpose": frame["purpose"],
        "native_identity": frame["native_identity"],
    }
    authority.owner_checked(owner, revision_policy, http, allow_resume=True)
    scope = {
        k: revision_policy[k]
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
    scope.update(
        schema_version="epic-integration-policy/v2",
        child_refresh=False,
        ci_probe=True,
        required_checks=policy["required_checks"],
    )
    body = {
        "epic_id": revision_policy["root_id"],
        "action": {
            "kind": "probe",
            "operation": "close",
            "head": core["head"],
            "target_head": core["target_core"]["target_head"],
            "pr": policy["probe"],
            "final_pr": core["final_pr"],
        },
    }
    prefix = "/repos/" + revision_policy["repository"]
    attempted = False

    def checked_read(path):
        value = read(path)
        if path == prefix + "/pulls/" + str(policy["probe"]["number"]):
            if (
                any(value.get(k) != policy["probe"][k] for k in ("number", "node_id"))
                or value.get("head", {}).get("sha") != core["head"]
                or value.get("base", {}).get("sha")
                not in {revision_policy["admission_target"], core["target_core"]["target_head"]}
            ):
                raise ValueError("Original probe has not projected its exact adopted revision")
        return value

    def authorize():
        final_ref = (
            prefix + "/git/ref/heads/" + quote("collegium/" + revision_policy["root_id"], safe="")
        )
        if read(final_ref).get("object", {}).get("sha") != core["head"]:
            raise ValueError("Final publication ref changed before probe closure")
        authority.owner_checked(owner, revision_policy, http, allow_resume=True)
        if not frame["issued_at"] - 30 <= now() <= frame["expires_at"]:
            raise ValueError("Probe close authority expired before effect")

    def scoped_write(method, path, payload):
        nonlocal attempted
        if (
            observing
            or method != "PATCH"
            or path != prefix + "/pulls/" + str(policy["probe"]["number"])
            or payload != {"state": "closed"}
        ):
            raise ValueError("Only the literal original probe can be closed")
        attempted = True
        return write(method, path, payload)

    try:
        result = integration.probe(
            body,
            scope,
            checked_read,
            before_effect=authorize,
            observation_only=observing,
            write=scoped_write,
        )
        if result is not None and (result["state"] != "closed" or result["sha"] != core["head"]):
            raise ValueError("Original probe closure is not visible at its accepted head")
        return result
    except Exception as exc:
        if attempted:
            raise CloseOutcomeUnknown(
                "Probe close may have landed; observe original intent"
            ) from exc
        raise

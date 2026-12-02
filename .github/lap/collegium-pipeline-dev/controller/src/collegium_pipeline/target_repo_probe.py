"""Versioned repository probe effect with injected actual owner verification.

The literal v1 probe/helper closure stays byte-identical. All original ref,
provider CI, exact-probe, expiry and unknown-after-PATCH guards are retained.
"""

import time
from urllib.parse import quote

from . import epic_integration_contract as contract
from .target_probe import CloseOutcomeUnknown, verified


def apply(proof, policy, revision_policy, key, http, read, write, *, owner_check, now=time.time):
    """Only PATCH the literal owned probe closed after exact final-PR green CI."""
    import epic_integration_broker as integration

    frame = verified(proof, policy, revision_policy, key)
    core = frame["core"]
    observing = frame["purpose"] == "observe"
    owner_check()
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
            projected_base = value.get("base", {}).get("sha")
            closed_observation = observing and value.get("state") == "closed"
            if closed_observation:
                # GitHub can project a newer default-branch SHA after closure.
                # Identity/markers/refs/head still pass the common probe reader;
                # closure recovery is independent of current publication readiness.
                contract.sha(projected_base)
            if (
                any(value.get(k) != policy["probe"][k] for k in ("number", "node_id"))
                or value.get("head", {}).get("sha") != core["head"]
                or not closed_observation
                and projected_base
                not in {revision_policy["admission_target"], core["target_core"]["target_head"]}
            ):
                raise ValueError("Original probe has not projected its exact adopted revision")
        return value

    def final_authority():
        final_ref = (
            prefix + "/git/ref/heads/" + quote("collegium/" + revision_policy["root_id"], safe="")
        )
        if read(final_ref).get("object", {}).get("sha") != core["head"]:
            raise ValueError("Final publication ref changed before probe closure")
        owner_check()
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
            before_effect=final_authority,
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

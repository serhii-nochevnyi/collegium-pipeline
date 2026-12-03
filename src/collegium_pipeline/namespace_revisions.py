"""Keep a child's accepted model revision distinct from its live graph target."""

import json

from . import epic_integration_contract as contract
from .config import config_digest
from .domain import PolicyError, digest
from .namespace_publication import signed_checked


def parent(authority):
    return json.loads(
        authority.journal.connection.execute(
            "SELECT document FROM epics WHERE run_id=?", (authority.root,)
        ).fetchone()[0]
    )


def refresh_checked(authority, doc):
    receipt = doc.get("native_refresh")
    events = [
        e["data"]
        for e in authority.journal.events(authority.child)
        if e["kind"] == "native_base_refresh"
    ]
    root = parent(authority)
    selected = [k for k, n in root["nodes"].items() if n["run_id"] == authority.child]
    if (
        not receipt
        or not events
        or events[-1] != receipt
        or len(selected) != 1
        or root["nodes"][selected[0]].get("native_refresh") != receipt
    ):
        raise PolicyError("Changed model base lacks its canonical native refresh")
    prepared = [
        e["data"]["core"]
        for e in authority.journal.events(authority.root)
        if e["kind"] == "epic_integration_prepared"
        and e["data"]["core"]["action_id"] == receipt["action_id"]
    ]
    if len(prepared) != 1:
        raise PolicyError("Model refresh lacks its original integration action")
    core = prepared[0]
    action = core["action"]
    identity = digest(
        {
            "run": authority.root,
            "key": "integration:" + core["action_id"],
            "operation": "epic_integration",
            "payload": core,
        }
    )
    accepted = [
        e["data"]
        for e in authority.journal.events(authority.root)
        if e["kind"] == "broker_done" and e["data"]["key"] == "integration:" + core["action_id"]
    ]
    if (
        action.get("kind") != "refresh"
        or action.get("child_key") != selected[0]
        or action.get("head") != receipt["old_head"]
        or action.get("old_base") != receipt["old_base"]
        or action.get("integration_head") != receipt["new_base"]
        or doc["base"] != receipt["new_base"]
        or not accepted
        or accepted[-1]["identity"] != identity
        or accepted[-1]["result"].get("sha") != receipt["new_head"]
    ):
        raise PolicyError("Model refresh differs from its accepted integration result")
    return receipt


def model_base(authority, github, doc, live_base):
    if authority.target(github) != live_base:
        raise PolicyError("Live graph base changed during model revision selection")
    events = [
        e["data"]
        for e in authority.journal.events(authority.child)
        if e["kind"] == "namespace_model_base"
    ]
    binding = {
        "schema_version": "namespace-model-base/v1",
        "origin": authority.config["epic_origin"],
        "config_digest": config_digest(authority.config),
        "child_id": authority.child,
    }
    if not events:
        if doc is not None or authority.observation_only:
            raise PolicyError("Existing child model revision has no original base binding")
        value = {**binding, "base": contract.sha(live_base)}
        authority.journal.record(
            authority.child, "namespace_model_base", contract.signed(value, authority.key)
        )
    else:
        value = signed_checked(events[-1], authority.key)
        if {k: v for k, v in value.items() if k != "base"} != binding:
            raise PolicyError("Child model base belongs to another graph or frozen profile")
    original = contract.sha(value["base"])
    if doc is None or doc["base"] == original:
        return original
    return contract.sha(refresh_checked(authority, doc)["new_base"])


def head_owned(authority, doc, initial):
    if doc["head"] == initial:
        return
    if doc.get("native_refresh") and doc["head"] == refresh_checked(authority, doc)["new_head"]:
        return
    events = authority.journal.events(authority.child)
    accepted = [
        e["data"]
        for e in events
        if e["kind"] == "broker_done"
        and e["data"]["key"].startswith("commit:")
        and e["data"]["result"].get("head") == doc["head"]
    ]
    for value in accepted:
        attempts = [
            e["data"]["operation"]
            for e in events
            if e["kind"] == "effect_attempt" and e["data"]["operation"].get("key") == value["key"]
        ]
        intents = [
            e for e in events if e["kind"] == "broker_intent" and e["data"]["key"] == value["key"]
        ]
        if (
            not attempts
            or not intents
            or value["identity"]
            != digest(
                {
                    "run": authority.child,
                    "key": value["key"],
                    "operation": "commit",
                    "payload": attempts[-1]["payload"],
                }
            )
        ):
            continue
        authority.intent_checked(attempts[-1], intents[-1]["sequence"])
        proof = authority.witness(attempts[-1], intents[-1]["sequence"])
        if proof and proof["body"]["payload"]["revision"]["source_base"] == doc["base"]:
            return
    raise PolicyError("Changed PR candidate lacks its accepted publication or refresh provenance")


def integration_history(authority, root, live):
    from .epic_integration import action_id
    from .epic_profile import integration_policy

    context = authority.contexts_context()
    known = {context["target_head"], live}
    events = authority.journal.events(authority.root)
    cores = {
        e["data"]["core"]["action_id"]: e["data"]["core"]
        for e in events
        if e["kind"] == "epic_integration_prepared"
    }
    for event in events:
        if event["kind"] != "broker_done" or not event["data"]["key"].startswith("integration:"):
            continue
        done = event["data"]
        core = cores.get(done["key"].removeprefix("integration:"))
        if core is None or core["action"]["kind"] not in {"ensure", "merge"}:
            continue
        if (
            core["epic_id"] != authority.root
            or core["graph_digest"] != context["graph_digest"]
            or core["config_digest"] != config_digest(authority.config)
            or core["policy_digest"] != digest(integration_policy(authority.config))
            or core["bootstrap"] != root["epic_publication"]["bootstrap"]["action"]
            or core["action_id"] != action_id(core)
            or done["identity"]
            != digest(
                {
                    "run": authority.root,
                    "key": done["key"],
                    "operation": "epic_integration",
                    "payload": core,
                }
            )
            or done["result"].get("ref") != authority.config["base_branch"]
        ):
            raise PolicyError("Accepted integration snapshot belongs to another graph or action")
        known.add(contract.sha(done["result"]["sha"]))
    return known


def pr_base_observation(authority, github, doc, pr, base):
    live = authority.target(github)
    if model_base(authority, github, doc, live) != base or not doc.get("pr"):
        raise PolicyError("PR observation differs from the accepted model revision")
    events = authority.journal.events(authority.child)
    targets = [e["data"] for e in events if e["kind"] == "namespace_pr_target"]
    attempts = [
        e["data"]["operation"]
        for e in events
        if e["kind"] == "effect_attempt" and e["data"]["operation"].get("operation") == "pr"
    ]
    intents = [e for e in events if e["kind"] == "broker_intent" and e["data"]["key"] == "pr"]
    done = [e["data"] for e in events if e["kind"] == "broker_done" and e["data"]["key"] == "pr"]
    if not targets or not attempts or not intents or not done:
        raise PolicyError("Provisional child CI requires its original accepted PR publication")
    descriptor = attempts[-1]
    authority.intent_checked(descriptor, intents[-1]["sequence"])
    proof = authority.witness(descriptor, intents[-1]["sequence"])
    if proof is None:
        raise PolicyError("Provisional child CI lacks its immutable publication witness")
    target = signed_checked(targets[-1], authority.key)
    revision = proof["body"]["payload"]["revision"]
    expected_target = {
        "schema_version": "namespace-pr-target/v1",
        "origin": authority.config["epic_origin"],
        "config_digest": config_digest(authority.config),
        "child_id": authority.child,
        "branch": doc["branch"],
        "head": revision["head"],
        "source_base": revision["source_base"],
        "target_base": revision["base"],
    }
    identity = digest(
        {"run": authority.child, "key": "pr", "operation": "pr", "payload": descriptor["payload"]}
    )
    result = done[-1]["result"]
    if (
        target != expected_target
        or done[-1]["identity"] != identity
        or doc["pr"] != result
        or pr.get("number") != result["number"]
        or pr.get("node_id") != result["node_id"]
        or pr.get("state") != "open"
        or type(pr.get("draft")) is not bool
        or (
            pr["draft"]
            and not (
                authority.config.get("pr_draft") is True
                or authority.config.get("repair_pr_mode") == "draft"
            )
        )
        or not (pr.get("body") or "").startswith("<!-- collegium-run:" + authority.child + " -->")
        or pr.get("head", {}).get("ref") != doc["branch"]
        or pr.get("base", {}).get("ref") != authority.config["base_branch"]
        or any(
            pr.get(side, {}).get("repo", {}).get("id") != authority.config["repository_id"]
            for side in ("head", "base")
        )
        or pr["base"].get("sha")
        not in integration_history(authority, parent(authority), live) | {revision["base"]}
        or doc["state"] != "publishing"
        and pr["head"].get("sha") != doc["head"]
    ):
        raise PolicyError("Provisional CI PR identity or publication target changed")
    head_owned(authority, doc, revision["head"])
    # The normal CI path still checks the exact candidate head and its quality.
    # This evidence only explains the different cached PR base snapshot.
    observation = {
        "repository_id": authority.config["repository_id"],
        "ref": authority.config["base_branch"],
        "sha": base,
        "pr_snapshot_sha": pr["base"]["sha"],
        "live_target_sha": live,
        "publication_digest": digest(proof),
        "provisional_child_ci": True,
    }
    prior = [e["data"] for e in events if e["kind"] == "namespace_pr_base_observed"]
    if not prior or prior[-1] != observation:
        authority.journal.record(authority.child, "namespace_pr_base_observed", observation)
    return observation

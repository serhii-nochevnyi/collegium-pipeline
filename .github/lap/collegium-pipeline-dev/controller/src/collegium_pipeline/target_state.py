"""Authenticated target adoption alongside immutable admission and child history."""

import copy
import hmac
import re

from . import epic_integration_contract as contract
from . import target_client, target_revision
from .config import config_digest
from .domain import PolicyError

HISTORY = (
    "base",
    "integration_head",
    "native_head",
    "validation",
    "review",
    "integration_ci",
    "integration_ci_started_at",
    "state",
    "paused",
    "reason",
    "finalization_hold",
    "ci_probe",
    "nodes",
    "tokens",
    "integration_attempt",
)


def admission(doc):
    binding = doc["epic_publication"]
    bootstrap = binding["bootstrap"]
    return {
        **{
            k: binding[k]
            for k in (
                "profile_digest",
                "graph_digest",
                "integration_branch",
                "initial_head",
                "target_branch",
                "target_head",
            )
        },
        "bootstrap": {k: bootstrap[k] for k in ("action", "expected_head", "target_head")},
    }


def original(config, journal, root, key):
    from .epic_templates import config_origin_checked

    records = [e for e in journal.events(root) if e["kind"] == "epic_target_prepared"]
    if len(records) != 1:
        raise PolicyError("Target adoption needs its single original prepared witness")
    body = target_client.checked(records[0]["data"], config, root, key)
    origin = config_origin_checked(config)
    if origin["root_id"] != root or origin["template_digest"] != body["policy"]["origin_digest"]:
        raise PolicyError("Target adoption belongs to another admitted template")
    return records[0], body


def released(config, journal, root, key):
    prepared_event, body = original(config, journal, root, key)
    core, policy = body["prepared"]["core"], body["policy"]
    action_key = "target:" + contract.identity(core)
    descriptor = {
        "kind": "broker",
        "run_id": root,
        "key": action_key,
        "operation": "epic_target_revision",
        "payload": core,
    }
    identity = contract.identity(
        {"run": root, "key": action_key, "operation": descriptor["operation"], "payload": core}
    )
    events = journal.events(root)
    intents = [e for e in events if e["kind"] == "broker_intent" and e["data"]["key"] == action_key]
    attempts = [
        e for e in events if e["kind"] == "effect_attempt" and e["data"]["operation"] == descriptor
    ]
    done = [e for e in events if e["kind"] == "broker_done" and e["data"]["key"] == action_key]
    if (
        not intents
        or not attempts
        or not done
        or intents[-1]["sequence"] <= prepared_event["sequence"]
        or attempts[-1]["sequence"] <= intents[-1]["sequence"]
        or done[-1]["sequence"] <= attempts[-1]["sequence"]
        or intents[-1]["data"]
        != {"key": action_key, "identity": identity, "operation": "epic_target_revision"}
        or done[-1]["data"]["identity"] != identity
        or journal.effect_not_started(descriptor)
    ):
        raise PolicyError(
            "Target adoption needs the original attempted and reconciled broker effect"
        )
    result = done[-1]["data"]["result"]
    if (
        not isinstance(result, dict)
        or set(result)
        != {"sha", "ref", "receipt", "already_observed", "observed_target", "target_current"}
        or result["ref"] != policy["integration_branch"]
        or result["already_observed"] is not True
        or type(result["target_current"]) is not bool
    ):
        raise PolicyError("Target adoption lacks its complete original readback")
    proof = result["receipt"]
    tree = proof.get("body", {}).get("tree") if isinstance(proof, dict) else None
    if proof != target_revision.receipt(core, policy, key, tree=tree) or result[
        "sha"
    ] != target_revision.commit_identity(core, policy, key, tree=tree):
        raise PolicyError("Target adoption changed the exact released Git object")
    if result["observed_target"] is not None:
        contract.sha(result["observed_target"])
    return prepared_event, body, done[-1]


def children_checked(doc, prepared, policy):
    children = {c["key"]: c for c in prepared["children"]}
    if (
        doc["graph_digest"] != policy["graph_digest"]
        or contract.identity(doc["graph"]) != policy["graph_digest"]
        or {k: n["run_id"] for k, n in doc["nodes"].items()} != policy["children"]
    ):
        raise PolicyError("Target adoption changed the original graph or canonical children")
    for name, node in doc["nodes"].items():
        merge = node.get("native_merge") or {}
        accepted = node.get("merged")
        if (
            merge.get("sha") != children[name]["commit"]
            or merge.get("ref") != policy["integration_branch"]
            or accepted
            and accepted.get("head") != children[name]["head"]
        ):
            raise PolicyError("Target adoption replaced original accepted child history")


def probe_checked(config, journal, root, doc):
    probe = doc.get("ci_probe")
    if probe is None:
        return None
    from .epic_integration import action_id
    from .epic_profile import integration_policy

    core = probe["core"]
    key = "integration:" + action_id(core)
    identity = contract.identity(
        {"run": root, "key": key, "operation": "epic_integration", "payload": core}
    )
    events = journal.events(root)
    done = [e for e in events if e["kind"] == "broker_done" and e["data"]["key"] == key]
    if (
        core["epic_id"] != root
        or core["config_digest"] != config_digest(config)
        or core["graph_digest"] != doc["graph_digest"]
        or core["policy_digest"] != contract.identity(integration_policy(config))
        or core["bootstrap"] != doc["epic_publication"]["bootstrap"]["action"]
        or core["action_id"] != action_id(core)
        or core["action"]
        != {
            "kind": "probe",
            "operation": "ensure",
            "head": probe["sha"],
            "target_head": doc["epic_publication"]["target_head"],
        }
        or not any(
            e["kind"] == "epic_integration_prepared" and e["data"]["core"] == core for e in events
        )
        or not any(
            e["kind"] == "broker_intent"
            and e["data"] == {"key": key, "identity": identity, "operation": "epic_integration"}
            for e in events
        )
        or not done
        or done[-1]["data"]["identity"] != identity
    ):
        raise PolicyError("Target revision cannot substitute its original CI probe")
    result = done[-1]["data"]["result"]
    if (
        result.get("state") != "open"
        or result.get("pr") != probe.get("pr")
        or result.get("sha") != probe["sha"]
        or result.get("ref") != probe.get("ref")
        or probe["ref"] != config["base_branch"]
    ):
        raise PolicyError("Target probe differs from its original publication result")
    return {k: copy.deepcopy(probe[k]) for k in ("core", "pr", "sha", "ref")}


def validated(config, journal, root, doc, key, *, check_native=True):
    if "target_revision" not in doc:
        return None
    if journal is None or not key:
        raise PolicyError("Effective target requires its authenticated adoption ledger")
    envelope = doc["target_revision"]
    if (
        not isinstance(envelope, dict)
        or set(envelope) != {"body", "mac"}
        or not isinstance(envelope["mac"], str)
        or not hmac.compare_digest(envelope["mac"], contract.signed(envelope["body"], key)["mac"])
    ):
        raise PolicyError("Target adoption signature changed")
    value = envelope["body"]
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "schema_version",
            "root_id",
            "config_digest",
            "prepared_digest",
            "action_id",
            "broker_identity",
            "result",
            "admission",
            "previous",
            "stop_digest",
        }
        or value["schema_version"] != "epic-target-adoption/v1"
        or value["root_id"] != root
        or value["config_digest"] != config_digest(config)
    ):
        raise PolicyError("Target adoption belongs to another root or frozen configuration")
    prepared, body, done = released(config, journal, root, key)
    core, policy = body["prepared"]["core"], body["policy"]
    if (
        value["prepared_digest"] != contract.identity(prepared["data"])
        or value["action_id"] != contract.identity(core)
        or value["broker_identity"] != done["data"]["identity"]
        or value["result"] != done["data"]["result"]
        or value["admission"] != admission(doc)
        or doc["epic_publication"]["target_head"] != policy["admission_target"]
        or contract.identity(doc["epic_publication"]["bootstrap"]["action"])
        != policy["bootstrap_digest"]
    ):
        raise PolicyError("Effective target differs from its original release/admission witness")
    children_checked(doc, body["prepared"], policy)
    previous = value["previous"]
    if (
        set(previous) != set(HISTORY)
        or previous["base"] != policy["admission_target"]
        or previous["integration_head"] != core["expected_head"]
        or previous["native_head"] != core["expected_head"]
        or previous["paused"] is not True
    ):
        raise PolicyError("Target adoption lost its original quality/history snapshot")
    if value["stop_digest"] is None:
        if (
            previous["finalization_hold"] != body["prepared"]["settlement"]["hold"]
            or previous["state"] != "waiting_final_target_refresh"
        ):
            raise PolicyError("Target adoption changed its settled original hold")
    elif not any(
        e["kind"] == "manual_shutdown" and contract.identity(e["data"]) == value["stop_digest"]
        for e in journal.events(root)
    ):
        raise PolicyError("Target adoption fabricated its superseding manual stop")
    children_checked({**doc, "nodes": previous["nodes"]}, body["prepared"], policy)
    if probe_checked(config, journal, root, doc) != probe_checked(
        config, journal, root, {**doc, "ci_probe": previous["ci_probe"]}
    ):
        raise PolicyError("Target revision cannot replace its original probe identity")
    for field in ("tokens", "integration_attempt"):
        if (
            type(previous[field]) is not int
            or type(doc[field]) is not int
            or previous[field] < 0
            or doc[field] < previous[field]
        ):
            raise PolicyError("Target adoption cannot reset aggregate accounting or attempts")
    if (
        doc["base"] != core["target_head"]
        or doc["integration_head"] != value["result"]["sha"]
        or check_native
        and doc.get("native_head") != value["result"]["sha"]
    ):
        raise PolicyError("Effective target or integration head left its accepted revision")
    matching = [
        e
        for e in journal.events(root)
        if e["kind"] == "epic_target_adopted"
        and e["data"]
        == {
            "adoption_digest": contract.identity(envelope),
            "action_id": value["action_id"],
            "head": value["result"]["sha"],
            "base": core["target_head"],
        }
    ]
    if len(matching) != 1 or matching[0]["sequence"] <= done["sequence"]:
        raise PolicyError("Target adoption lacks its single committed transition")
    return {
        "head": value["result"]["sha"],
        "base": core["target_head"],
        "action_id": value["action_id"],
        "policy": policy,
        "previous": previous,
    }


def adopt(engine, root, result, *, continue_revalidation=False):
    """Keep the physical release even if cancellation or target drift now holds."""
    from .shutdown import requested

    if type(continue_revalidation) is not bool:
        raise PolicyError("Target continuation choice must be boolean")
    doc = engine.load(root)
    if "target_revision" in doc:
        accepted = validated(engine.config, engine.journal, root, doc, engine.control_key)
        if result != doc["target_revision"]["body"]["result"]:
            raise PolicyError("Target repeat changed the original release")
        engine.journal.checkpoint({"kind": "tick", "run_id": root})
        return {"run_id": root, **doc, "target_adoption": accepted["action_id"]}
    prepared, body, done = released(engine.config, engine.journal, root, engine.control_key)
    core, policy = body["prepared"]["core"], body["policy"]
    if continue_revalidation and body["schema_version"] != "epic-target-repo-prepared/v1":
        raise PolicyError("Automatic revalidation requires the admitted repository target policy")
    stopped = requested(engine.journal, root)
    if result != done["data"]["result"] or doc.get("final_pr"):
        raise PolicyError("Target adoption cannot replace an existing final publication")
    children_checked(doc, body["prepared"], policy)
    probe_checked(engine.config, engine.journal, root, doc)
    if (
        doc["integration_head"] != core["expected_head"]
        or doc.get("native_head") != core["expected_head"]
        or doc["base"] != policy["admission_target"]
        or not stopped
        and (
            doc.get("finalization_hold") != body["prepared"]["settlement"]["hold"]
            or doc["state"] != "waiting_final_target_refresh"
            or doc["paused"] is not True
        )
    ):
        raise PolicyError("Target adoption changed while the original effect was released")
    github = engine.github_factory(root)
    github.scope()
    live_head, live_target = (
        github.ref(policy["integration_branch"]),
        github.ref(policy["final_branch"]),
    )
    previous = {k: copy.deepcopy(doc.get(k)) for k in HISTORY}
    value = {
        "schema_version": "epic-target-adoption/v1",
        "root_id": root,
        "config_digest": config_digest(engine.config),
        "prepared_digest": contract.identity(prepared["data"]),
        "action_id": contract.identity(core),
        "broker_identity": done["data"]["identity"],
        "result": copy.deepcopy(result),
        "admission": admission(doc),
        "previous": previous,
        "stop_digest": contract.identity(stopped) if stopped else None,
    }
    envelope = contract.signed(value, engine.control_key)
    doc.update(
        target_revision=envelope,
        base=core["target_head"],
        integration_head=result["sha"],
        native_head=result["sha"],
        validation=None,
        review=None,
    )
    doc.pop("integration_ci", None)
    doc.pop("integration_ci_started_at", None)
    if not stopped:
        doc.update(
            state="waiting_integration_revalidation",
            paused=True,
            reason="Accepted target revision requires fresh combined validation/review and CI",
        )
        doc.pop("finalization_hold", None)
        if live_head != result["sha"]:
            doc.update(
                state="blocked",
                reason="Integration ref moved after target release; reconcile its history",
            )
        elif live_target != core["target_head"]:
            observed = (
                live_target
                if isinstance(live_target, str) and re.fullmatch(r"[a-f0-9]{40}", live_target)
                else None
            )
            doc.update(
                state="waiting_final_target_refresh",
                reason="Final target advanced after the accepted revision",
                finalization_hold={
                    "schema_version": "epic-finalization-hold/v1",
                    "code": "final_target_changed" if observed else "final_target_unavailable",
                    "expected_target": core["target_head"],
                    "observed_target": observed,
                    "source_head": result["sha"],
                    "required_action": "review_new_target_policy"
                    if observed
                    else "check_target_access",
                },
            )
    if continue_revalidation and not stopped and doc["state"] == "waiting_integration_revalidation":
        # Save the policy-owned continuation in the same adoption transaction and
        # independent checkpoint. A later explicit pause is never auto-undone.
        doc["paused"] = False
        doc.pop("target_policy_hold", None)
    with engine.journal.transaction():
        engine.journal.record(
            root,
            "epic_target_adopted",
            {
                "adoption_digest": contract.identity(envelope),
                "action_id": value["action_id"],
                "head": result["sha"],
                "base": core["target_head"],
            },
        )
        engine.save(root, doc)
    validated(engine.config, engine.journal, root, doc, engine.control_key)
    engine.journal.checkpoint({"kind": "tick", "run_id": root})
    return {"run_id": root, **doc, "target_adoption": value["action_id"]}

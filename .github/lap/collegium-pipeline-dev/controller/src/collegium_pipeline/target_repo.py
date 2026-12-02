"""Repository ceiling and signed original-admission target capabilities.

This contract selects no provider action. Its helper ceiling contains neither its
own code pin nor a completed template digest, so one separately pinned helper can
serve distinct immutable roots without circular template/code identities.
"""

import copy
import hmac
import re

from . import epic_integration_contract as contract
from . import epic_namespace as namespace
from . import target_probe, target_revision

ROLES = frozenset({"native_broker", "integration_broker", "final_broker"})


def binding_checked(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"automation_id", "approved_digest"}
        or not isinstance(value["automation_id"], str)
        or not re.fullmatch(r"aut_[a-f0-9]{32}", value["automation_id"])
    ):
        raise ValueError("Repository target binding needs an exact helper identity")
    contract.sha(value["approved_digest"], 64)
    return value


def policy_checked(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "namespace", "original_roles"}
        or value["schema_version"] != "epic-target-repo-policy/v1"
        or not isinstance(value["original_roles"], dict)
        or set(value["original_roles"]) != ROLES
    ):
        raise ValueError("Repository target requires its independently installed ceiling")
    ceiling = namespace.policy_checked(value["namespace"])
    if (
        ceiling["role"] != "child"
        or ceiling["server"] != "https://agentic-platform.infrateam-dev.xyz"
    ):
        raise ValueError("Repository target ceiling needs its canonical DEV namespace role")
    bindings = [binding_checked(binding) for binding in value["original_roles"].values()]
    ids = {binding["automation_id"] for binding in bindings}
    if len(ids) != 3 or ceiling["owner"] in ids:
        raise ValueError("Repository target must retain three separate original helper roles")
    return value


def grant_checked(value, policy=None):
    if (
        not isinstance(value, dict)
        or set(value)
        != {"schema_version", "mode", "max_advances", "ceiling_digest", "helper_binding"}
        or value["schema_version"] != "epic-target-grant/v1"
        or value["mode"] != "disjoint_once"
        or type(value["max_advances"]) is not int
        or value["max_advances"] != 1
    ):
        raise ValueError("Explicit target admission grants one disjoint advance only")
    contract.sha(value["ceiling_digest"], 64)
    binding = binding_checked(value["helper_binding"])
    if policy is not None:
        policy_checked(policy)
        if value["ceiling_digest"] != contract.identity(policy) or binding["automation_id"] in {
            policy["namespace"]["owner"],
            *[role["automation_id"] for role in policy["original_roles"].values()],
        }:
            raise ValueError("Target grant cannot replace its ceiling or borrow an original role")
    return value


def policy_for_config(config):
    from .namespace_client import namespace_policy

    return policy_checked(
        {
            "schema_version": "epic-target-repo-policy/v1",
            "namespace": namespace_policy(config, "child"),
            "original_roles": {
                role: copy.deepcopy(config["epic_delivery"][role]) for role in sorted(ROLES)
            },
        }
    )


def project_context(value, policy):
    value = namespace.context_checked(value, policy)
    reference, _ = namespace.packed_context(value, policy)
    return projection_checked(
        {
            "schema_version": "epic-target-repo-projection/v1",
            **reference,
            "children": copy.deepcopy(value["children"]),
            "allowed_paths": sorted(
                {p for node in value["graph"]["tickets"] for p in node["paths"]}
            ),
        },
        policy,
    )


def projection_checked(value, policy):
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != "epic-target-repo-projection/v1"
    ):
        raise ValueError("Target capability requires its signed compact original projection")
    reference = {
        k: v for k, v in value.items() if k not in {"schema_version", "children", "allowed_paths"}
    }
    namespace.ref_checked(reference, policy)
    children, paths = value.get("children"), value.get("allowed_paths")
    if (
        not isinstance(children, dict)
        or not 1 <= len(children) <= 100
        or any(
            not isinstance(k, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", k)
            for k in children
        )
        or len(set(children.values())) != len(children)
        or value["origin"]["root_id"] in children.values()
        or not isinstance(paths, list)
        or not paths
        or paths != sorted(set(paths))
    ):
        raise ValueError("Target projection changed original children or path union")
    for child in children.values():
        contract.uuid(child)
    contract.paths_checked(paths, policy["allowed_paths"])
    return value


def checked(proof, policy, key):
    policy_checked(policy)
    if (
        not isinstance(key, str)
        or not key
        or not isinstance(proof, dict)
        or set(proof) != {"body", "mac"}
        or not isinstance(proof["body"], dict)
        or not isinstance(proof["mac"], str)
        or len(contract.encoded(proof)) > namespace.RAW_LIMIT + 100_000
        or not hmac.compare_digest(proof["mac"], contract.signed(proof["body"], key)["mac"])
    ):
        raise ValueError("Repository target needs its bounded authenticated admission")
    body = proof["body"]
    if (
        set(body) != {"schema_version", "ceiling_digest", "grant", "context", "bootstrap", "probe"}
        or body["schema_version"] != "epic-target-repo-capability/v1"
        or body["ceiling_digest"] != contract.identity(policy)
    ):
        raise ValueError("Target capability leaves its installed repository ceiling")
    grant_checked(body["grant"], policy)
    context = projection_checked(body["context"], policy["namespace"])
    bootstrap = body["bootstrap"]
    if (
        not isinstance(bootstrap, dict)
        or set(bootstrap) != {"kind", "expected_head", "target_head", "previous_closed"}
        or bootstrap["kind"] != "ensure"
        or bootstrap["target_head"] != context["target_head"]
    ):
        raise ValueError("Target capability changed its original namespace bootstrap")
    if bootstrap["expected_head"] is not None:
        contract.sha(bootstrap["expected_head"])
    probe = body["probe"]
    if not isinstance(probe, dict) or set(probe) != {"core", "pr", "sha", "ref"}:
        raise ValueError("Target capability requires its exact original owned probe")
    target_probe.pr_checked(probe["pr"])
    contract.sha(probe["sha"])
    root = context["origin"]["root_id"]
    literal = namespace.literal_policy(policy["namespace"], root)
    expected = {
        "epic_id": root,
        "graph_digest": context["graph_digest"],
        "config_digest": context["config_digest"],
        "policy_digest": contract.identity(literal),
        "bootstrap": bootstrap,
        "action": {
            "kind": "probe",
            "operation": "ensure",
            "head": probe["sha"],
            "target_head": context["target_head"],
        },
    }
    expected["action_id"] = contract.identity(expected)
    if probe["ref"] != literal["integration_branch"] or probe["core"] != expected:
        raise ValueError("Target probe creation belongs to another original root or admission")
    return body


def literal_policies(proof, policy, key):
    body = checked(proof, policy, key)
    context, ceiling = body["context"], policy["namespace"]
    root = context["origin"]["root_id"]
    roles = policy["original_roles"]
    target = target_revision.policy_checked(
        {
            "schema_version": "epic-target-policy/v1",
            **{
                field: ceiling[field]
                for field in (
                    "server",
                    "project_id",
                    "owner",
                    "repository",
                    "repository_id",
                    "final_branch",
                )
            },
            "root_id": root,
            "integration_branch": namespace.NAMESPACE + root,
            "origin_digest": context["origin"]["template_digest"],
            "config_digest": context["config_digest"],
            "graph_digest": context["graph_digest"],
            "bootstrap_digest": contract.identity(body["bootstrap"]),
            "admission_target": context["target_head"],
            "children": copy.deepcopy(context["children"]),
            "allowed_paths": copy.deepcopy(context["allowed_paths"]),
            "original_helpers": sorted(role["automation_id"] for role in roles.values()),
            "original_helper_pins": {
                role["automation_id"]: role["approved_digest"] for role in roles.values()
            },
        }
    )
    probe = target_probe.policy_checked(
        {
            "schema_version": "epic-target-probe-policy/v1",
            "target_policy_digest": contract.identity(target),
            "probe": copy.deepcopy(body["probe"]["pr"]),
            "creation_digest": contract.identity(body["probe"]["core"]),
            "required_checks": copy.deepcopy(ceiling["required_checks"]),
        },
        target,
    )
    return target, probe


def create(engine, root, policy, key):
    """Controller-only projection: require the actual frozen profile and owned ledger."""
    from .namespace_client import context_value
    from .target_state import probe_checked

    if policy_for_config(engine.config) != policy:
        raise ValueError("Target capability cannot substitute an installed repository ceiling")
    grant = grant_checked(engine.config.get("epic_execution", {}).get("target_policy"), policy)
    doc = engine.load(root)
    probe = probe_checked(engine.config, engine.journal, root, doc)
    if probe is None:
        raise ValueError("Target capability cannot invent a missing owned CI probe")
    proof = contract.signed(
        {
            "schema_version": "epic-target-repo-capability/v1",
            "ceiling_digest": contract.identity(policy),
            "grant": copy.deepcopy(grant),
            "context": project_context(
                context_value(engine.config, engine.journal, root), policy["namespace"]
            ),
            "bootstrap": copy.deepcopy(doc["epic_publication"]["bootstrap"]["action"]),
            "probe": probe,
        },
        key,
    )
    checked(proof, policy, key)
    return proof

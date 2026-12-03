"""Standalone namespace contract and bounded, authenticated graph-context cache.

Each helper has one immutable role/ceiling. A context reference is a binding,
never a grant: only a domain-separated signed request from the current native
owner can populate its cache or authorize a repository action.
"""

import base64
import hashlib
import hmac
import json
import re
import time
import zlib

from . import epic_integration_contract as contract

NAMESPACE = "collegium-integration/"
RAW_LIMIT = 1_100_000
PACKED_LIMIT = 1_200_000
PART = 90_000
STATE_LIMIT = 4_000_000


def sha(data):
    return hashlib.sha256(data).hexdigest()


def policy_checked(policy):
    if (
        not isinstance(policy, dict)
        or set(policy)
        - ({"child_pr"} if policy.get("schema_version") == "epic-namespace-policy/v2" else set())
        != {
            "schema_version",
            "role",
            "server",
            "project_id",
            "owner",
            "repository",
            "repository_id",
            "integration_namespace",
            "final_branch",
            "allowed_paths",
            "required_checks",
        }
        or policy["schema_version"] not in {"epic-namespace-policy/v1", "epic-namespace-policy/v2"}
        or policy["role"] not in {"child", "integration"}
        or policy["integration_namespace"] != NAMESPACE
    ):
        raise ValueError("An explicit role-scoped namespace policy is required")
    if policy["schema_version"] == "epic-namespace-policy/v2":
        capability = policy.get("child_pr")
        if (
            not isinstance(capability, dict)
            or set(capability) != {"draft", "mode_changes"}
            or any(type(v) is not bool for v in capability.values())
        ):
            raise ValueError("Child PR capabilities must be explicit booleans")
    literal_policy(policy, "00000000-0000-4000-8000-000000000000")
    if len({r["name"] for r in policy["required_checks"]}) != len(policy["required_checks"]):
        raise ValueError("Namespace CI provider requirements must be unique")
    return policy


def literal_policy(policy, root):
    value = {
        **{
            k: policy[k]
            for k in (
                "server",
                "project_id",
                "owner",
                "repository",
                "repository_id",
                "final_branch",
                "allowed_paths",
                "required_checks",
            )
        },
        "schema_version": "epic-integration-policy/v2",
        "integration_branch": NAMESPACE + contract.uuid(root),
        "child_refresh": True,
        "ci_probe": True,
    }
    return contract.policy_checked(
        value,
        {
            "repository": value["repository"],
            "base_branch": value["integration_branch"],
            "allowed_paths": value["allowed_paths"],
        },
    )


def ceiling_digest(policy):
    policy_checked(policy)
    # Full template digests contain these helpers' code pins. Pinning them back
    # inside helper code would be circular; the HMAC binds that full origin to
    # this independently pinned ceiling instead.
    return contract.identity(
        {
            "domain": "epic-namespace-ceiling/v1",
            "scope": {k: v for k, v in policy.items() if k != "role"},
        }
    )


def origin_checked(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "template_digest", "root_id"}
        or value["schema_version"] != "epic-origin/v1"
    ):
        raise ValueError("Namespace context needs its exact template origin")
    contract.uuid(value["root_id"])
    contract.sha(value["template_digest"], 64)
    return value


def intake_checked(value):
    if value == {"source": "snapshot"}:
        return value
    if isinstance(value, dict) and value.get("source") == "decision":
        if set(value) != {
            "source",
            "approval_id",
            "investigation_owner",
            "investigation_run_id",
            "graph_digest",
        }:
            raise ValueError("Decision intake needs its exact approved graph identity")
        contract.sha(value["approval_id"], 64)
        contract.sha(value["graph_digest"], 64)
        contract.uuid(value["investigation_run_id"])
        if not isinstance(value["investigation_owner"], str) or not re.fullmatch(
            r"aut_[a-f0-9]{32}", value["investigation_owner"]
        ):
            raise ValueError("Decision intake needs its installed investigation owner")
        return value
    if (
        not isinstance(value, dict)
        or set(value) != {"source", "key", "issue_id"}
        or value["source"] != "jira"
        or not isinstance(value["key"], str)
        or len(value["key"]) > 100
        or not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", value["key"])
        or not isinstance(value["issue_id"], str)
        or not re.fullmatch(r"[1-9][0-9]{0,99}", value["issue_id"])
    ):
        raise ValueError("Namespace context needs a canonical intake binding")
    return value


def snapshot_task(task):
    return task["source"] == "text" and not task["source_id"].startswith("investigation-decision:")


def decision_graph(graph, intake):
    identity = graph["epic"]["source_id"]
    prefix = "investigation-decision:" + intake["investigation_run_id"] + ":"
    return (
        graph["epic"]["source"] == "text"
        and identity.startswith(prefix)
        and re.fullmatch(r"[0-9a-f]{64}", identity[len(prefix) :]) is not None
        and all(
            node["task"]["source"] == "text"
            and node["task"]["source_id"] == identity + ":" + node["key"]
            for node in graph["tickets"]
        )
    )


def context_checked(value, policy):
    policy_checked(policy)
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "schema_version",
            "origin",
            "config_digest",
            "graph_digest",
            "ceiling_digest",
            "target_head",
            "intake",
            "graph",
            "children",
        }
        or value["schema_version"] != "epic-context/v1"
        or value["ceiling_digest"] != ceiling_digest(policy)
    ):
        raise ValueError("Context differs from its installed namespace ceiling")
    origin = origin_checked(value["origin"])
    contract.sha(value["config_digest"], 64)
    contract.sha(value["target_head"])
    intake = intake_checked(value["intake"])
    graph = contract.normalized_graph(value["graph"], policy["allowed_paths"])
    contract.graph_checked(graph, value["children"], literal_policy(policy, origin["root_id"]))
    if origin["root_id"] in value["children"].values():
        raise ValueError("An epic root cannot also own a child publication alias")
    if contract.identity(graph) != value["graph_digest"]:
        raise ValueError("Context graph digest differs after path expansion")
    if intake["source"] == "snapshot" and any(
        not snapshot_task(task) for task in [graph["epic"], *[n["task"] for n in graph["tickets"]]]
    ):
        raise ValueError("Snapshot context cannot claim canonical Jira or decision task identities")
    if intake["source"] == "jira" and (
        graph["epic"]["source_id"] != intake["issue_id"]
        or any(
            t["source"] != "jira" for t in [graph["epic"], *[n["task"] for n in graph["tickets"]]]
        )
    ):
        raise ValueError("Context Jira intake differs from the accepted immutable epic")
    if intake["source"] == "decision" and (
        intake["graph_digest"] != value["graph_digest"] or not decision_graph(graph, intake)
    ):
        raise ValueError("Approved decision context differs from its sealed graph")
    return {**value, "graph": graph}


def compact_context(value, policy):
    value = context_checked(value, policy)
    # Normalization can repeat a large default path ceiling a hundred times.
    # Collapse precisely that expansion; no task/dependency evidence is omitted.
    graph = {
        **value["graph"],
        "tickets": [
            {**n, "paths": [] if n["paths"] == sorted(set(policy["allowed_paths"])) else n["paths"]}
            for n in value["graph"]["tickets"]
        ],
    }
    return {**value, "graph": graph}


def packed_context(value, policy):
    compact = compact_context(value, policy)
    raw = contract.encoded(compact)
    if len(raw) > RAW_LIMIT:
        raise ValueError("Accepted graph context exceeds the original input capacity")
    packed = zlib.compress(raw, 9)
    if len(packed) > PACKED_LIMIT:
        raise ValueError("Compressed graph context exceeds its transport bound")
    ref = {
        **{
            k: compact[k]
            for k in (
                "origin",
                "config_digest",
                "graph_digest",
                "ceiling_digest",
                "target_head",
                "intake",
            )
        },
        "context_digest": sha(raw),
        "packed_digest": sha(packed),
        "raw_size": len(raw),
        "packed_size": len(packed),
    }
    return ref, [
        base64.b64encode(packed[n : n + PART]).decode() for n in range(0, len(packed), PART)
    ]


def ref_checked(ref, policy):
    if not isinstance(ref, dict) or set(ref) != {
        "origin",
        "config_digest",
        "graph_digest",
        "ceiling_digest",
        "target_head",
        "intake",
        "context_digest",
        "packed_digest",
        "raw_size",
        "packed_size",
    }:
        raise ValueError("Invalid namespace context reference")
    origin_checked(ref["origin"])
    intake_checked(ref["intake"])
    for key in (
        "config_digest",
        "graph_digest",
        "ceiling_digest",
        "context_digest",
        "packed_digest",
    ):
        contract.sha(ref[key], 64)
    contract.sha(ref["target_head"])
    if ref["ceiling_digest"] != ceiling_digest(policy) or any(
        type(ref[k]) is not int or not 1 <= ref[k] <= limit
        for k, limit in (("raw_size", RAW_LIMIT), ("packed_size", PACKED_LIMIT))
    ):
        raise ValueError("Context reference leaves its namespace ceiling or byte bound")
    return ref


def decoded_context(packed, ref, policy):
    ref_checked(ref, policy)
    if len(packed) != ref["packed_size"] or sha(packed) != ref["packed_digest"]:
        raise ValueError("Context transfer content differs")
    decoder = zlib.decompressobj()
    raw = decoder.decompress(packed, RAW_LIMIT + 1)
    if (
        len(raw) != ref["raw_size"]
        or not decoder.eof
        or decoder.unused_data
        or decoder.unconsumed_tail
        or sha(raw) != ref["context_digest"]
    ):
        raise ValueError("Context expansion or immutable digest differs")
    value = context_checked(json.loads(raw), policy)
    if contract.encoded(compact_context(value, policy)) != raw or any(
        value[k] != ref[k]
        for k in (
            "origin",
            "config_digest",
            "graph_digest",
            "ceiling_digest",
            "target_head",
            "intake",
        )
    ):
        raise ValueError("Context reference differs from its canonical accepted graph")
    return value


def signed_request(
    policy, ref, operation, payload, identity, key, *, purpose, issued_at, expires_at
):
    return contract.signed(
        {
            "schema_version": "epic-namespace-rpc/v1",
            "role": policy["role"],
            "purpose": purpose,
            "ref": ref,
            "operation": operation,
            "payload": payload,
            "native_identity": identity,
            "issued_at": issued_at,
            "expires_at": expires_at,
        },
        key,
    )


def verified_request(proof, policy, key):
    policy_checked(policy)
    if (
        not key
        or not isinstance(proof, dict)
        or set(proof) != {"body", "mac"}
        or not isinstance(proof["body"], dict)
        or len(contract.encoded(proof)) > 250_000
        or not hmac.compare_digest(str(proof["mac"]), contract.signed(proof["body"], key)["mac"])
    ):
        raise ValueError("Namespace request authentication or wire bound differs")
    body = proof["body"]
    if (
        set(body)
        != {
            "schema_version",
            "role",
            "purpose",
            "ref",
            "operation",
            "payload",
            "native_identity",
            "issued_at",
            "expires_at",
        }
        or body["schema_version"] != "epic-namespace-rpc/v1"
        or body["role"] != policy["role"]
        or body["purpose"] not in {"observe", "context-write", "write"}
        or type(body["issued_at"]) is not int
        or type(body["expires_at"]) is not int
        or not 0 < body["expires_at"] - body["issued_at"] <= 7200
    ):
        raise ValueError("Namespace request role, purpose or lifetime differs")
    ref_checked(body["ref"], policy)
    caller = body["native_identity"]
    if (
        not isinstance(caller, dict)
        or set(caller) != {"automation_id", "run_id", "attempt_id"}
        or caller["automation_id"] != policy["owner"]
        or not re.fullmatch(r"run_[A-Za-z0-9]+", caller.get("run_id", ""))
        or not re.fullmatch(r"att_[A-Za-z0-9]+", caller.get("attempt_id", ""))
    ):
        raise ValueError("Namespace request belongs to another native owner")
    return body


def current_authority(body, *, now=time.time):
    if not body["issued_at"] - 30 <= now() <= body["expires_at"]:
        raise ValueError("Namespace write authority expired")


def receipt(body, key, *, complete, parts=None):
    return contract.signed(
        {
            "schema_version": "epic-context-receipt/v1",
            "request_digest": contract.identity(body),
            "role": body["role"],
            "context_digest": body["ref"]["context_digest"],
            "origin": body["ref"]["origin"],
            "complete": complete,
            "parts": parts or {},
        },
        key,
    )


def checked_receipt(value, body, key):
    if (
        not isinstance(value, dict)
        or set(value) != {"body", "mac"}
        or not isinstance(value["body"], dict)
    ):
        raise ValueError("Context response is not an authenticated receipt")
    complete = value["body"].get("complete")
    parts = value["body"].get("parts")
    count = (body["ref"]["packed_size"] + PART - 1) // PART
    if not isinstance(parts, dict) or any(
        not re.fullmatch(r"0|[1-9][0-9]*", k)
        or int(k) >= count
        or not isinstance(v, str)
        or not re.fullmatch(r"[a-f0-9]{64}", v)
        for k, v in parts.items()
    ):
        raise ValueError("Context receipt has an invalid part manifest")
    if type(complete) is not bool or value != receipt(body, key, complete=complete, parts=parts):
        raise ValueError("Context receipt belongs to another role, request or graph")
    return complete


def __getattr__(name):
    # Filesystem cache and native-owner reads run only in the signed helper.
    # Controller packing keeps the pure contract without these helper modules.
    if name in {"ContextCache", "parent_checked"}:
        from . import epic_namespace_cache

        return getattr(epic_namespace_cache, name)
    raise AttributeError(name)

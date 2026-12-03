"""Build-only closure for a distinct, literal-root target helper; never installs."""

import json
import re

from . import target_revision as target
from .domain import PolicyError
from .helper_source import retained_helper
from .native_broker import binding_digest


def files(source, policy, *, probe_policy=None):
    target.policy_checked(policy)
    result = {
        name: (
            retained_helper(source)
            if name == "native_github_broker.py"
            else (source / "scripts" / name).read_text()
        )
        for name in (
            "epic_target_entry.py",
            "epic_target_broker.py",
            "epic_integration_broker.py",
            "native_github_broker.py",
        )
    }
    result["collegium_pipeline/__init__.py"] = '"""Pinned target helper support."""\n'
    for name in (
        "epic_integration_contract",
        "target_revision",
        "target_authority",
        "target_probe",
        "transport",
    ):
        result["collegium_pipeline/" + name + ".py"] = (
            source / "src/collegium_pipeline" / (name + ".py")
        ).read_text()
    result["target_scope.json"] = json.dumps(policy, sort_keys=True)
    if probe_policy is not None:
        from .target_probe import policy_checked

        policy_checked(probe_policy, policy)
        result["target_probe_scope.json"] = json.dumps(probe_policy, sort_keys=True)
    result["broker_scope.json"] = json.dumps(
        {
            "repository": policy["repository"],
            "base_branch": policy["integration_branch"],
            "allowed_paths": policy["allowed_paths"],
        },
        sort_keys=True,
    )
    if sum(len(v.encode()) for v in result.values()) > 256000:
        raise PolicyError("Target helper closure exceeds its code.files limit")
    return {"epic-target/" + name: text for name, text in result.items()}


def automation(source, policy, connection, name, *, probe_policy=None):
    target.policy_checked(policy)
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"[a-z][a-z0-9-]{0,99}", name)
        or not isinstance(connection, str)
        or not re.fullmatch(r"ghc_[A-Za-z0-9_]+", connection)
    ):
        raise PolicyError("Target helper needs its explicit name and repository connection")
    return {
        "name": name,
        "project_id": policy["project_id"],
        "target_kind": "script",
        "executor": "aranarium",
        "environment_ref": "custom",
        "environment": "base",
        "size": "small",
        "command": "cd epic-target && python3 epic_target_entry.py",
        "code": {"files": files(source, policy, probe_policy=probe_policy)},
        "secrets": ["project/PIPELINE_CONTROL_KEY"],
        "repositories": [
            {
                "type": "github_repository",
                "url": "https://github.com/" + policy["repository"],
                "connection": connection,
                "access": "contributor",
            }
        ],
        "limits": {"attempt_seconds": 900},
        "triggers": [{"kind": "schedule", "cron": "0 0 1 1 *", "timezone": "UTC"}],
        "status": "paused",
        "notify": "none",
    }


def checked(row, code, body):
    expected = {
        **{
            k: body[k]
            for k in (
                "executor",
                "environment_ref",
                "environment",
                "size",
                "command",
                "secrets",
                "repositories",
            )
        },
        "kind": "script",
        "mcp_servers": [],
        "variables": [],
    }
    actual = row.get("target") or {}
    triggers = row.get("triggers") or []
    if (
        row.get("project_id") != body["project_id"]
        or row.get("name") != body["name"]
        or row.get("status") != "paused"
        or row.get("running_run_id")
        or row.get("limits", {}).get("attempt_seconds") != 900
        or row.get("notify") != "none"
        or any(actual.get(k) != v for k, v in expected.items())
        or actual.get("code", {}).get("source") != "files"
        or actual.get("network_policy_id") is not None
        or code.get("current", {}).get("files") != body["code"]["files"]
        or len(triggers) != 1
        or any(triggers[0].get(k) != v for k, v in body["triggers"][0].items())
        or triggers[0].get("filters") != {}
    ):
        raise PolicyError("Target helper differs from the exact separate reviewed closure")
    return {"automation_id": row["id"], "approved_digest": binding_digest(row, code)}


def add_to_bundle(source, config, registry, spec, manifest, claims, write, *, retained_profiles=()):
    """Claim the exact provisioned legacy helper, including every reviewed file."""
    from .domain import digest

    if (
        not isinstance(spec, dict)
        or set(spec) != {"schema_version", "resources"}
        or spec["schema_version"] != "epic-target-resources/v1"
        or not isinstance(spec["resources"], list)
        or len(spec["resources"]) != 1
        or len(registry.entries) != 1
    ):
        raise PolicyError("The legacy target bundle currently requires one literal helper")
    item = spec["resources"][0]
    if (
        not isinstance(item, dict)
        or set(item)
        != {"root_id", "name", "automation_id", "approved_digest", "files_digest", "provisioned"}
        or item["root_id"] not in registry.entries
        or item["automation_id"] in claims.values()
        or any(a["name"] == item["name"] for a in manifest["automations"])
    ):
        raise PolicyError("Target resource must be a distinct exact provision receipt")
    protected = set()
    for profile in (config, *retained_profiles):
        protected.add(profile["recovery_store"]["owner"])
        if profile.get("native_broker"):
            protected.add(profile["native_broker"]["automation_id"])
        protected.update(
            profile["epic_delivery"][role]["automation_id"]
            for role in ("native_broker", "integration_broker", "final_broker")
            if profile.get("epic_delivery", {}).get(role)
        )
    if item["automation_id"] in protected:
        raise PolicyError("Target helper cannot replace any retained owner or delivery role")
    entry = registry.entries[item["root_id"]]
    policy = entry["policy"]
    if (
        any(policy[k] != config[k] for k in ("server", "project_id", "repository", "repository_id"))
        or policy["owner"] != config["recovery_store"]["owner"]
        or {k: item[k] for k in ("automation_id", "approved_digest")} != entry["binding"]
    ):
        raise PolicyError("Target resource differs from its installed owner/repository capability")
    body = automation(
        source,
        policy,
        config["github_connection_id"],
        item["name"],
        probe_policy=entry["probe_policy"],
    )
    row = {**item["provisioned"], "id": item["automation_id"], "name": item["name"]}
    binding = checked(row, {"current": {"files": body["code"]["files"]}}, body)
    if binding != entry["binding"] or digest(body["code"]["files"]) != item["files_digest"]:
        raise PolicyError("Generated target helper differs from its exact provisioned closure")
    for path, text in body["code"]["files"].items():
        write(path, text)
    manifest["automations"].append(
        {
            "name": body["name"],
            "start": "paused",
            "schedule": "0 0 1 1 *",
            "notify": "none",
            "limits": body["limits"],
            "script": {
                **{
                    k: body[k]
                    for k in ("executor", "environment_ref", "environment", "size", "command")
                },
                "repositories": [
                    {k: v for k, v in repository.items() if k != "type"}
                    for repository in body["repositories"]
                ],
                "secrets": ["PIPELINE_CONTROL_KEY"],
                "files": list(body["code"]["files"]),
            },
        }
    )
    claims["automation/" + body["name"]] = item["automation_id"]

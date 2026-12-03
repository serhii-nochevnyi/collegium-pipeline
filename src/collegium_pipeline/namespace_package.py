"""Build-only exact file closure for role-scoped namespace helpers."""

import json
import re

from .credentials import DEV_SERVER
from .domain import PolicyError, digest
from .epic_templates import config_origin_checked
from .helper_source import namespace_v1_source, publication_helper
from .namespace_client import namespace_policy
from .native_broker import binding_digest


def files(source, config, role):
    config_origin_checked(config)
    if config["server"] != DEV_SERVER:
        raise PolicyError("Namespace helper activation currently requires DEV")
    policy = namespace_policy(config, role)
    values = {
        name: (
            publication_helper(source, config)
            if name == "native_github_broker.py"
            else (source / "scripts" / name).read_text()
        )
        for name in (
            "native_github_broker.py",
            "epic_integration_broker.py",
            "epic_namespace_broker.py",
        )
    }
    values["collegium_pipeline/__init__.py"] = '"""Pinned namespace helper support."""\n'
    for name in (
        "epic_integration_contract.py",
        "epic_namespace.py",
        "epic_namespace_cache.py",
        "transport.py",
    ):
        values["collegium_pipeline/" + name] = (
            source / "src/collegium_pipeline" / name
        ).read_text()
    if policy["schema_version"] == "epic-namespace-policy/v1":
        for name in ("epic_namespace_broker.py", "epic_namespace.py"):
            path = name if name.endswith("_broker.py") else "collegium_pipeline/" + name
            values[path] = namespace_v1_source(source, name)
    values["namespace_scope.json"] = json.dumps(policy, sort_keys=True)
    scope = {
        "repository": config["repository"],
        "base_branch": config["epic_delivery"]["final_branch"],
        "allowed_paths": config["allowed_paths"],
    }
    if config.get("pr_draft"):
        scope["pr_draft"] = True
    if config.get("repair_pr_mode") == "draft":
        scope["pr_mode_changes"] = True
    values["broker_scope.json"] = json.dumps(scope, sort_keys=True)
    if sum(len(text.encode()) for text in values.values()) > 256000:
        raise PolicyError("Namespace helper closure exceeds code.files budget")
    return {"epic-namespace/" + role + "/" + name: text for name, text in values.items()}


def automation(source, config, role, name):
    if config.get("broker_allow_paused_triggers") is not True:
        raise PolicyError("Namespace helper requires an explicit paused-trigger policy")
    return {
        "name": name,
        "project_id": config["project_id"],
        "target_kind": "script",
        "executor": "aranarium",
        "environment_ref": "custom",
        "environment": "base",
        "size": "small",
        "command": "cd epic-namespace/" + role + " && python3 epic_namespace_broker.py",
        "code": {"files": files(source, config, role)},
        "secrets": ["project/PIPELINE_CONTROL_KEY"],
        "repositories": [
            {
                "type": "github_repository",
                "url": "https://github.com/" + config["repository"],
                "connection": config["github_connection_id"],
                "access": "contributor",
            }
        ],
        "limits": {"attempt_seconds": 300},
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
            )
        },
        "kind": "script",
        "repositories": [{**r, "type": "github_repository"} for r in body["repositories"]],
        "mcp_servers": [],
        "variables": [],
    }
    target = row.get("target", {})
    triggers = row.get("triggers", [])
    if (
        row.get("project_id") != body["project_id"]
        or row.get("name") != body["name"]
        or row.get("status") != "paused"
        or row.get("running_run_id")
        or row.get("limits", {}).get("attempt_seconds") != body["limits"]["attempt_seconds"]
        or row.get("notify") != body["notify"]
        or any(target.get(k) != v for k, v in expected.items())
        or target.get("code", {}).get("source") != "files"
        or target.get("network_policy_id") is not None
        or code.get("current", {}).get("files") != body["code"]["files"]
        or len(triggers) != 1
        or any(triggers[0].get(k) != v for k, v in body["triggers"][0].items())
        or triggers[0].get("filters") != {}
    ):
        raise PolicyError("Existing namespace helper differs; use a separately reviewed version")
    return {
        "automation_id": row["id"],
        "approved_digest": binding_digest(row, code),
        "files_digest": digest(code["current"]["files"]),
        "provisioned": {
            k: row[k] for k in ("project_id", "target", "status", "triggers", "limits", "notify")
        },
    }


def add_to_bundle(source, config, spec, manifest, claims, write, *, retained_profiles=()):
    if (
        not isinstance(spec, dict)
        or set(spec) != {"schema_version", "roles"}
        or spec["schema_version"] != "epic-namespace-resources/v1"
        or not isinstance(spec["roles"], dict)
        or set(spec["roles"]) != {"child", "integration"}
    ):
        raise PolicyError("Both namespace helper resource roles must be explicit")
    existing = {row["name"] for row in manifest["automations"]}
    for role, binding_name in (("child", "native_broker"), ("integration", "integration_broker")):
        entry = spec["roles"][role]
        if (
            not isinstance(entry, dict)
            or set(entry)
            != {"name", "automation_id", "approved_digest", "files_digest", "provisioned"}
            or not isinstance(entry["name"], str)
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,99}", entry["name"])
            or entry["name"] in existing
            or entry["automation_id"] in claims.values()
            or {k: entry[k] for k in ("automation_id", "approved_digest")}
            != config["epic_delivery"][binding_name]
        ):
            raise PolicyError("Namespace helper differs from its installed current role binding")
        body = automation(source, config, role, entry["name"])
        row = {**entry["provisioned"], "id": entry["automation_id"], "name": entry["name"]}
        verified = checked(row, {"current": {"files": body["code"]["files"]}}, body)
        if any(verified[k] != entry[k] for k in verified):
            raise PolicyError("Generated namespace helper differs from its provision receipt")
        for previous in retained_profiles:
            delivery = previous["epic_delivery"]
            if delivery["final_broker"]["automation_id"] == entry["automation_id"]:
                raise PolicyError("Namespace resource aliases a retained final publication broker")
            for previous_role, previous_name in (
                ("child", "native_broker"),
                ("integration", "integration_broker"),
            ):
                binding = delivery[previous_name]
                if binding["automation_id"] == entry["automation_id"] and (
                    binding["approved_digest"] != entry["approved_digest"]
                    or namespace_policy(previous, previous_role) != namespace_policy(config, role)
                ):
                    raise PolicyError(
                        "Namespace resource would overwrite a retained helper version"
                    )
        for path, text in body["code"]["files"].items():
            write(path, text)
        manifest["automations"].append(
            {
                "name": entry["name"],
                "start": "paused",
                "schedule": "0 0 1 1 *",
                "notify": "none",
                "limits": body["limits"],
                "script": {
                    **{
                        k: body[k]
                        for k in (
                            "executor",
                            "environment_ref",
                            "environment",
                            "size",
                            "command",
                        )
                    },
                    "repositories": [
                        {k: v for k, v in r.items() if k != "type"} for r in body["repositories"]
                    ],
                    "secrets": ["PIPELINE_CONTROL_KEY"],
                    "files": list(body["code"]["files"]),
                },
            }
        )
        claims["automation/" + entry["name"]] = entry["automation_id"]
        existing.add(entry["name"])

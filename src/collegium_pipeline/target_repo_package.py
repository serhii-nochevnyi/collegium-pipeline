"""Build-only isolated repository target helper; no provider installation effects."""

import json
import re

from . import target_repo
from .domain import PolicyError
from .helper_source import namespace_v1_source, retained_helper


def files(source, policy):
    target_repo.policy_checked(policy)
    result = {
        name: (
            retained_helper(source)
            if name == "native_github_broker.py"
            else (source / "scripts" / name).read_text()
        )
        for name in (
            "epic_target_repo_entry.py",
            "epic_target_entry.py",
            "epic_target_broker.py",
            "epic_integration_broker.py",
            "native_github_broker.py",
        )
    }
    result["collegium_pipeline/__init__.py"] = '"""Pinned repository target support."""\n'
    for name in (
        "epic_integration_contract",
        "epic_namespace",
        "target_revision",
        "target_authority",
        "target_probe",
        "target_repo",
        "target_repo_authority",
        "target_repo_probe",
        "transport",
    ):
        result["collegium_pipeline/" + name + ".py"] = (
            source / "src/collegium_pipeline" / (name + ".py")
        ).read_text()
    if policy["namespace"]["schema_version"] == "epic-namespace-policy/v1":
        result["collegium_pipeline/epic_namespace.py"] = namespace_v1_source(
            source, "epic_namespace.py"
        )
    result["target_repo_scope.json"] = json.dumps(policy, sort_keys=True)
    if sum(len(v.encode()) for v in result.values()) > 256000:
        raise PolicyError("Repository target helper closure exceeds its code.files limit")
    return {"epic-target-repo/" + name: text for name, text in result.items()}


def automation(source, policy, connection, name):
    target_repo.policy_checked(policy)
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"[a-z][a-z0-9-]{0,99}", name)
        or not isinstance(connection, str)
        or not re.fullmatch(r"ghc_[A-Za-z0-9_]+", connection)
    ):
        raise PolicyError("Repository target helper needs its explicit name and connection")
    namespace = policy["namespace"]
    return {
        "name": name,
        "project_id": namespace["project_id"],
        "target_kind": "script",
        "executor": "aranarium",
        "environment_ref": "custom",
        "environment": "base",
        "size": "small",
        "command": "cd epic-target-repo && python3 epic_target_repo_entry.py",
        "code": {"files": files(source, policy)},
        "secrets": ["project/PIPELINE_CONTROL_KEY"],
        "repositories": [
            {
                "type": "github_repository",
                "url": "https://github.com/" + namespace["repository"],
                "connection": connection,
                "access": "contributor",
            }
        ],
        "limits": {"attempt_seconds": 900},
        "triggers": [{"kind": "schedule", "cron": "0 0 1 1 *", "timezone": "UTC"}],
        "status": "paused",
        "notify": "none",
    }


def add_to_bundle(source, config, templates, spec, manifest, claims, write):
    """Claim exact reviewed helpers required by frozen template grants, never provision."""
    from . import epic_integration_contract as contract
    from . import target_package
    from .epic_templates import VALIDATION_ROOT

    if (
        not isinstance(spec, dict)
        or set(spec) != {"schema_version", "resources"}
        or spec["schema_version"] != "epic-target-repo-resources/v1"
        or not isinstance(spec["resources"], list)
        or len(spec["resources"]) != 1
    ):
        raise PolicyError("Repository target resources need their exact provision receipts")
    grants, protected = {}, {config["recovery_store"]["owner"]}
    for template in templates:
        profile = template.profile(VALIDATION_ROOT)
        protected.update(
            profile["recovery_store"][field]
            for field in ("owner", "automation_id")
            if profile["recovery_store"].get(field)
        )
        if profile.get("native_broker"):
            protected.add(profile["native_broker"]["automation_id"])
        roles = profile["epic_delivery"]
        protected.update(roles[role]["automation_id"] for role in target_repo.ROLES)
        grant = profile["epic_execution"].get("target_policy")
        if grant is None:
            continue
        if profile.get("github_connection_id") != config["github_connection_id"]:
            raise PolicyError("Repository target grant differs from its frozen GitHub connection")
        ceiling = target_repo.policy_for_config(profile)
        target_repo.grant_checked(grant, ceiling)
        binding = grant["helper_binding"]
        prior = grants.setdefault(binding["automation_id"], (binding, ceiling))
        if prior != (binding, ceiling):
            raise PolicyError("Repository helper cannot replace any retained template grant")
    resources = spec["resources"]
    if {r.get("automation_id") for r in resources if isinstance(r, dict)} != set(grants) or len(
        resources
    ) != len(grants):
        raise PolicyError("Every repository target grant requires one exact managed resource")
    for item in resources:
        if (
            not isinstance(item, dict)
            or set(item)
            != {"name", "automation_id", "approved_digest", "files_digest", "policy", "provisioned"}
            or item["automation_id"] in protected
            or item["automation_id"] in claims.values()
            or any(a["name"] == item["name"] for a in manifest["automations"])
        ):
            raise PolicyError("Repository target helper cannot replace a retained delivery role")
        binding, ceiling = grants[item["automation_id"]]
        if (
            item["policy"] != ceiling
            or {k: item[k] for k in ("automation_id", "approved_digest")} != binding
            or any(
                ceiling["namespace"][k] != config[k]
                for k in ("server", "project_id", "repository", "repository_id")
            )
            or ceiling["namespace"]["owner"] != config["recovery_store"]["owner"]
        ):
            raise PolicyError("Repository target resource differs from its frozen ceiling or grant")
        body = automation(source, ceiling, config["github_connection_id"], item["name"])
        row = item["provisioned"]
        if (
            not isinstance(row, dict)
            or row.get("id") != item["automation_id"]
            or row.get("name") != item["name"]
        ):
            raise PolicyError("Repository target receipt belongs to another actual helper")
        actual = target_package.checked(row, {"current": {"files": body["code"]["files"]}}, body)
        if actual != binding or contract.identity(body["code"]["files"]) != item["files_digest"]:
            raise PolicyError("Repository target helper differs from the exact provisioned closure")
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

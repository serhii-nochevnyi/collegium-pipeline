"""Build-only closure for a distinct, literal-root target helper; never installs."""

import json
import re

from . import target_revision as target
from .domain import PolicyError
from .native_broker import binding_digest


def files(source, policy):
    target.policy_checked(policy)
    result = {
        name: (source / "scripts" / name).read_text()
        for name in (
            "epic_target_entry.py",
            "epic_target_broker.py",
            "epic_integration_broker.py",
            "native_github_broker.py",
        )
    }
    result["collegium_pipeline/__init__.py"] = '"""Pinned target helper support."""\n'
    for name in ("epic_integration_contract", "target_revision", "target_authority", "transport"):
        result["collegium_pipeline/" + name + ".py"] = (
            source / "src/collegium_pipeline" / (name + ".py")
        ).read_text()
    result["target_scope.json"] = json.dumps(policy, sort_keys=True)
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


def automation(source, policy, connection, name):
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
        "code": {"files": files(source, policy)},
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

"""Standalone provider component files; intentionally excluded from core runtime."""

import ast
import json
import re
from pathlib import Path

from . import epic_integration_contract as contract
from .domain import PolicyError, digest
from .provider_events import policy_checked

MODULES = (
    "provider_checkpoint",
    "provider_events",
    "provider_github",
    "provider_ingress",
    "provider_refetch",
    "provider_store_owner",
    "provider_store_rpc",
    "epic_integration_contract",
    "credentials",
    "domain",
    "store",
    "transport",
)


def files(root, policy, binding):
    """Prepare two closed source groups; this never provisions or grants anything."""
    root, policy = Path(root), policy_checked(policy)
    if (
        not isinstance(binding, dict)
        or set(binding) != {"automation_id", "approved_digest"}
        or not isinstance(binding["automation_id"], str)
        or not re.fullmatch(r"aut_[0-9a-f]{32}", binding["automation_id"])
        or binding["automation_id"] == policy["owner"]
    ):
        raise PolicyError("Provider owner and store need separate exact native identities")
    contract.sha(binding["approved_digest"], 64)
    shared = {
        name + ".py": (root / "src/collegium_pipeline" / (name + ".py")).read_text()
        for name in MODULES
    }
    shared["__init__.py"] = '"""Pinned standalone provider component."""\n'
    groups = {}
    for prefix, script in [
        ("provider-events", "provider_events_entry.py"),
        ("provider-store", "provider_store_entry.py"),
    ]:
        compiled = {
            prefix + "/collegium_pipeline/" + name: content for name, content in shared.items()
        }
        compiled[prefix + "/entry.py"] = (root / "scripts" / script).read_text()
        compiled[prefix + "/policy.json"] = json.dumps(policy, sort_keys=True)
        if prefix == "provider-events":
            compiled[prefix + "/store-binding.json"] = json.dumps(binding, sort_keys=True)
        if len(compiled) > 96 or sum(len(text.encode()) for text in compiled.values()) > 256000:
            raise PolicyError("Provider standalone component exceeds executor file bounds")
        for path, content in compiled.items():
            if path.endswith(".py"):
                ast.parse(content, filename=path)
        groups[prefix] = compiled
    return groups


def add_to_bundle(root, config, resources, manifest, claims, write):
    """Claim the exact already-reviewed paused pair; never provision or activate."""
    if (
        not isinstance(resources, dict)
        or set(resources) != {"schema_version", "policy", "binding", "owner", "store"}
        or resources["schema_version"] != "provider-component-resources/v1"
    ):
        raise PolicyError("Provider bundle needs its explicit versioned native resource receipts")
    policy, binding = resources["policy"], resources["binding"]
    policy_checked(policy)
    if policy["server"] != config["server"] or policy["project_id"] != config["project_id"]:
        raise PolicyError("Provider resources belong to another DEV project")
    groups = files(root, policy, binding)
    protected = set(claims.values()) | {config.get("recovery_store", {}).get("owner")}
    prepared = []
    for kind, prefix in (("owner", "provider-events"), ("store", "provider-store")):
        receipt = resources[kind]
        expected_id = policy["owner"] if kind == "owner" else binding["automation_id"]
        name = "pipeline-" + prefix + "-v1"
        compiled = groups[prefix]
        if isinstance(receipt, dict) and receipt.get("files_digest") != digest(compiled):
            # Shared controller modules may advance while this independent pair
            # stays pinned. Retain only the exact receipt-bound canonical files.
            retained = Path(root) / ".github/lap/collegium-pipeline-dev"
            try:
                previous = {path: (retained / path).read_text() for path in compiled}
            except OSError:
                previous = {}
            if digest(previous) == receipt.get("files_digest") and all(
                previous.get(path) == text
                for path, text in compiled.items()
                if not path.endswith(".py")
            ):
                compiled = previous
        if (
            not isinstance(receipt, dict)
            or set(receipt) != {"automation_id", "name", "files_digest"}
            or receipt["automation_id"] != expected_id
            or expected_id in protected
            or receipt["name"] != name
            or receipt["files_digest"] != digest(compiled)
            or any(row["name"] == name for row in manifest["automations"])
            or "automation/" + name in claims
        ):
            raise PolicyError("Provider bundle cannot rewrite a frozen native component")
        prepared.append((kind, prefix, name, expected_id, compiled))
    # Validate both resources and all ownership conflicts before emitting either
    # member of the pair. A partial build must never adopt an existing authority.
    for kind, prefix, name, expected_id, compiled in prepared:
        for path, content in compiled.items():
            write(path, content)
        script = {
            "executor": "aranarium",
            "environment_ref": "custom",
            "environment": "base",
            "size": "small",
            "command": "python3 " + prefix + "/entry.py",
            "secrets": ["PIPELINE_CONTROL_KEY"],
            "files": list(compiled),
        }
        if kind == "owner":
            script["repositories"] = [
                {
                    "url": "https://github.com/" + policy["repository"],
                    "connection": policy["connection_id"],
                    "access": "read",
                }
            ]
        manifest["automations"].append(
            {
                "name": name,
                "start": "paused",
                "schedule": "0 0 1 1 *",
                "notify": "none",
                "limits": {"attempt_seconds": 600 if kind == "owner" else 180},
                "script": script,
            }
        )
        claims["automation/" + name] = expected_id

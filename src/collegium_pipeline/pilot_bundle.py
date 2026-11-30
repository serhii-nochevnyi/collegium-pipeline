"""Build-time packaging for the separately owned manual MCP pilot."""

import json
from pathlib import Path

from .config import load_config
from .credentials import DEV_SERVER
from .domain import PolicyError


def add_pilot(root, profiles, output, manifest, claims, write, data, *, project_id=None):
    path = profiles / "mcp-pilot.json"
    if not path.exists():
        return
    config = load_config(path)
    if project_id is not None and config["project_id"] != project_id:
        return
    policy = json.loads((profiles / "mcp-pilot-policy.json").read_text())
    if config["server"] != DEV_SERVER or config["execution_enabled"] or config["broker_enabled"]:
        raise PolicyError("MCP pilot must be a disabled DEV-only profile")
    if (
        config["repository"] != "pdffiller/pdffiller-mcp"
        or config["allowed_paths"] != policy["allowed_paths"]
    ):
        raise PolicyError("MCP pilot scope differs")
    owner = config["recovery_store"]["owner"]
    write("controller/supervisor.py", (root / "scripts/start_supervisor.py").read_text())
    write("mcp-pilot/entry.py", (root / "scripts/mcp_pilot_entry.py").read_text())
    write("mcp-pilot/settings.json", json.dumps(config, sort_keys=True, separators=(",", ":")))
    data("mcp-pilot/policy.json", policy)
    common = {
        "executor": "aranarium",
        "environment_ref": "custom",
        "environment": "base",
        "size": "small",
    }

    def automation(name, aid, files, command, **extra):
        if sum((output / f).stat().st_size for f in files) > 256000:
            raise PolicyError("MCP pilot exceeds code.files budget")
        claims["automation/" + name] = aid
        manifest["automations"].append(
            {
                "name": name,
                **({"limits": {"attempt_seconds": 4200}} if aid == owner else {}),
                "start": "paused",
                "schedule": "0 0 1 1 *",
                "notify": "none",
                "script": {**common, "files": files, "command": command, **extra},
            }
        )

    automation(
        "pipeline-mcp-pilot-controller-v1",
        owner,
        [
            "controller/entry.py",
            "controller/runtime.b64",
            "controller/supervisor.py",
            "mcp-pilot/entry.py",
            "mcp-pilot/settings.json",
            "mcp-pilot/policy.json",
        ],
        "python3 controller/supervisor.py mcp-pilot/entry.py",
        secrets=["PIPELINE_CONTROL_KEY"],
    )
    prefix = "mcp-pilot-broker/"
    write(
        prefix + "native_github_broker.py", (root / "scripts/native_github_broker.py").read_text()
    )
    write(
        prefix + "broker_scope.json",
        json.dumps(
            {k: config[k] for k in ("repository", "base_branch", "allowed_paths")}, sort_keys=True
        ),
    )
    automation(
        "pipeline-native-broker-1198646080-v1",
        config["native_broker"]["automation_id"],
        [prefix + "native_github_broker.py", prefix + "broker_scope.json"],
        "cd mcp-pilot-broker && python3 native_github_broker.py",
        repositories=[
            {
                "url": "https://github.com/" + config["repository"],
                "connection": config["github_connection_id"],
                "access": "contributor",
            }
        ],
    )
    prefix = "mcp-pilot-recovery/"
    write(prefix + "recovery_store.py", (root / "scripts/recovery_store.py").read_text())
    write(
        prefix + "checkpoint_codec.py",
        (root / "src/collegium_pipeline/checkpoint_codec.py").read_text(),
    )
    write(prefix + "recovery_scope.json", json.dumps({"owner": owner}, sort_keys=True))
    automation(
        "pipeline-mcp-pilot-recovery-v1",
        config["recovery_store"]["automation_id"],
        [
            prefix + "recovery_store.py",
            prefix + "checkpoint_codec.py",
            prefix + "recovery_scope.json",
        ],
        "cd mcp-pilot-recovery && python3 recovery_store.py",
        secrets=["PIPELINE_CONTROL_KEY"],
    )
    for role, binding in config["workers"].items():
        name = "pipeline-mcp-pilot-" + role.replace(":", "-").replace("_", "-") + "-v1"
        prompt = "agents/mcp-pilot-" + role.replace(":", "-") + ".md"
        write(
            prompt,
            (root / "agents/claude-worker.md").read_text()
            + f"\nYour fixed role is {binding['selection']['role']}.\n",
        )
        claims["agent/" + name] = binding["agent_id"]
        manifest["agents"].append(
            {
                "name": name,
                "system_file": prompt,
                "harness": "claude-code",
                "model": binding["api_model"],
                "effort": binding["selection"]["effort"],
                "model_connection": config["model_connection"].split("/")[-1],
                "max_runtime_minutes": 5,
                "rules": ["pipeline-quality"],
                "repositories": [
                    {
                        "url": "https://github.com/" + config["repository"],
                        "connection": config["github_connection_id"],
                        "access": "read",
                    }
                ],
                "mcp_servers": [],
            }
        )


def standalone(root, profiles, base_bundle, output):
    """An independently installed project bundle; no shared controller/store ownership."""
    root, profiles, base_bundle, output = map(Path, (root, profiles, base_bundle, output))
    output.mkdir(parents=True, exist_ok=True)

    def write(path, value):
        target = output / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value)

    def data(path, value):
        write(path, json.dumps(value, indent=2) + "\n")

    for path in ["controller/entry.py", "controller/runtime.b64", "rules/quality.md"]:
        write(path, (base_bundle / path).read_text())
    manifest = {
        "apiVersion": "lap.airslate.com/v1alpha1",
        "kind": "Bundle",
        "metadata": {
            "name": "collegium-mcp-delivery",
            "description": "Manual MCP delivery; paused; no merge",
        },
        "agents": [],
        "automations": [],
        "rules": [{"name": "pipeline-quality", "file": "rules/quality.md"}],
        "model_connections": [{"name": "litellm", "description": "Shared platform/litellm on DEV"}],
        "secrets": [
            {
                "name": "PIPELINE_CONTROL_KEY",
                "delivery": "env",
                "description": "API key scoped to this DEV project; not an LLM key",
            }
        ],
    }
    claims = {}
    add_pilot(root, profiles, output, manifest, claims, write, data)
    from .control_bundle import add_control

    config = load_config(profiles / "mcp-pilot.json")
    add_control(
        root,
        profiles,
        output,
        manifest,
        claims,
        config["project_id"],
        config["recovery_store"]["owner"],
        "mcp-pilot",
    )
    data("lap.yaml", manifest)
    data("claims.json", claims)
    return {
        "agents": len(manifest["agents"]),
        "automations": len(manifest["automations"]),
        "claims": claims,
    }

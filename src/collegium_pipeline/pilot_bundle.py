"""Build-time packaging for the separately owned manual MCP pilot."""

import base64
import hashlib
import io
import json
import lzma
import zipfile
import zlib
from pathlib import Path

from .config import load_config
from .credentials import DEV_SERVER
from .domain import PolicyError
from .helper_source import publication_helper
from .native_broker import broker_scope


def frozen_checkpoint_codec(root):
    from .recovery import OPTIMIZED_CODEC_SHA

    source = (root / "scripts/compat/checkpoint_codec_xz_v2.py").read_text()
    if hashlib.sha256(source.encode()).hexdigest() != OPTIMIZED_CODEC_SHA:
        raise PolicyError("Legacy stores require their exact frozen XZ checkpoint codec")
    return source


def add_pilot(
    root, profiles, output, manifest, claims, write, data, *, project_id=None, namespace="mcp"
):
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
        config["repository"] not in {"pdffiller/pdffiller-mcp", "pdffiller/qa-pdffiller-tests"}
        or config["repository"] != policy.get("repository", "pdffiller/pdffiller-mcp")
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
        if (
            "controller/runtime.b64" not in files
            and sum((output / f).stat().st_size for f in files) > 256000
        ):
            raise PolicyError("MCP pilot exceeds code.files budget")
        claims["automation/" + name] = aid
        manifest["automations"].append(
            {
                "name": name,
                **({"limits": {"attempt_seconds": 4200}} if aid == owner else {}),
                "start": "paused",
                "schedule": "0 0 1 1 *",
                "notify": "none",
                "script": {
                    **common,
                    **({"size": "large"} if namespace == "qa" and aid == owner else {}),
                    "files": files,
                    "command": command,
                    **extra,
                },
            }
        )

    automation(
        f"pipeline-{namespace}-pilot-controller-v1",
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
    if (output / "controller/aggregate.b85").is_file():
        manifest["automations"][-1]["script"]["files"].append("controller/aggregate.b85")
    prefix = "mcp-pilot-broker/"
    write(prefix + "native_github_broker.py", publication_helper(root, config))
    write(
        prefix + "broker_scope.json",
        json.dumps(
            broker_scope(config),
            sort_keys=True,
        ),
    )
    automation(
        f"pipeline-native-broker-{config['repository_id']}-v1",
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
        frozen_checkpoint_codec(root),
    )
    write(prefix + "recovery_scope.json", json.dumps({"owner": owner}, sort_keys=True))
    automation(
        f"pipeline-{namespace}-pilot-recovery-v1",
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
        name = (
            "pipeline-" + namespace + "-pilot-" + role.replace(":", "-").replace("_", "-") + "-v1"
        )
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
                "max_runtime_minutes": 20 if namespace == "qa" else 5,
                "rules": ["pipeline-quality"],
                "repositories": [
                    {
                        "url": "https://github.com/" + config["repository"],
                        "connection": config["github_connection_id"],
                        "access": "read",
                    }
                ],
                "mcp_servers": [],
                **(
                    {"vault_keys": policy["worker_secrets"]} if policy.get("worker_secrets") else {}
                ),
            }
        )


def _standalone(
    root,
    profiles,
    base_bundle,
    output,
    *,
    namespace="mcp",
    retained_bundle=None,
    runtime_cutover=False,
):
    """An independently installed project bundle; no shared controller/store ownership."""
    root, profiles, base_bundle, output = map(Path, (root, profiles, base_bundle, output))
    output.mkdir(parents=True, exist_ok=True)

    def write(path, value):
        target = output / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value)

    from .runtime_package import require_retained_bundle, retained_generations

    require_retained_bundle(retained_bundle)
    retained_runtime = retained_generations(
        output,
        [base_bundle, *([retained_bundle] if retained_bundle is not None else []), output],
        write,
    )

    def data(path, value):
        write(path, json.dumps(value, indent=2) + "\n")

    for path in ["controller/entry.py", "controller/runtime.b64", "rules/quality.md"]:
        write(path, (base_bundle / path).read_text())
    aggregate = base_bundle / "controller/aggregate.b85"
    if aggregate.is_file():
        write("controller/aggregate.b85", aggregate.read_text())
    if namespace == "qa":
        entry = (output / "controller/entry.py").read_text()
        base85 = '_BUNDLE_RUNTIME_TEXT_ENCODING = "base85"' in entry
        decode = base64.b85decode if base85 else base64.b64decode
        encode = base64.b85encode if base85 else base64.b64encode
        old = decode((output / "controller/runtime.b64").read_text())
        unpacked = (
            lzma.decompress(old)
            if '_BUNDLE_RUNTIME_ENCODING = "xz-zip"' in entry
            else zlib.decompress(old)
        )
        archive = io.BytesIO()
        modules = {
            "candidate_artifacts.py",
            "candidate_recovery.py",
            "pilot_replan.py",
            "candidate_transfer.py",
            "input_recovery.py",
            "existing_pr.py",
        }
        # This manifest executes the pilot and mailbox entries, not the generic
        # controller or its service fixtures. Keep every migration/recovery guard.
        unused = {"bundle_main.py", "cloud_service.py", "working_service.py", "working_epic.py"}
        with (
            zipfile.ZipFile(io.BytesIO(unpacked)) as source,
            zipfile.ZipFile(archive, "w") as target,
        ):
            for info in source.infolist():
                if info.filename.rsplit("/", 1)[-1] not in modules | unused:
                    target.writestr(info, source.read(info.filename))
            for name in sorted(modules):
                info = zipfile.ZipInfo(
                    "collegium_pipeline/" + name, date_time=(1980, 1, 1, 0, 0, 0)
                )
                info.external_attr = 0o100600 << 16
                target.writestr(info, (root / "src/collegium_pipeline" / name).read_bytes())
            if len(target.infolist()) > 96:
                raise PolicyError("QA runtime exceeds the bounded loader module count")
        packed = lzma.compress(archive.getvalue(), preset=6)
        write("controller/runtime.b64", encode(packed).decode())
        entry = (output / "controller/entry.py").read_text()
        original = hashlib.sha256(old).hexdigest()
        if entry.count(original) != 1:
            raise PolicyError("QA runtime base digest is ambiguous")
        write(
            "controller/entry.py",
            entry.replace(original, hashlib.sha256(packed).hexdigest()).replace(
                '_BUNDLE_RUNTIME_ENCODING = "zlib-zip"', '_BUNDLE_RUNTIME_ENCODING = "xz-zip"', 1
            ),
        )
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
    add_pilot(root, profiles, output, manifest, claims, write, data, namespace=namespace)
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
        controller_name=f"pipeline-{namespace}-pilot-controller-v1",
    )
    if namespace != "mcp":
        manifest["metadata"]["name"] = "collegium-" + namespace + "-delivery"
        manifest["rules"][0]["name"] = "pipeline-" + namespace + "-quality"
        for agent in manifest["agents"]:
            agent["rules"] = [manifest["rules"][0]["name"]]
        for name in policy_secrets(profiles):
            manifest["secrets"].append(
                {
                    "name": name,
                    "hosts": ["artifactory.infrateam.xyz"],
                    "description": "Read-only private npm registry access for QA workers",
                }
            )
    if namespace == "qa":
        from .delivery_workers import validation_commands
        from .domain import digest

        checker_files = {
            "registry-check/entry.py": (root / "scripts/qa_registry_check.py").read_text(),
            "registry-check/candidate_artifacts.py": (
                root / "src/collegium_pipeline/candidate_artifacts.py"
            ).read_text(),
            "registry-check/scope.json": json.dumps(
                {
                    **{k: config[k] for k in ("repository", "base_branch", "allowed_paths")},
                    "validation_commands": validation_commands(config),
                },
                sort_keys=True,
            ),
        }
        for name, body in checker_files.items():
            write(name, body)
        policy_path = output / "mcp-pilot/policy.json"
        policy = json.loads(policy_path.read_text())
        policy["candidate_checker"] = {
            "automation_id": "aut_e4f0fe1bad1a43cf8d837e8fcb9659da",
            "files_digest": digest(checker_files),
        }
        data("mcp-pilot/policy.json", policy)
        manifest["automations"].append(
            {
                "name": "pipeline-qa-registry-check-v1",
                "start": "paused",
                "schedule": "0 0 1 1 *",
                "notify": "none",
                "limits": {"attempt_seconds": 1200},
                "script": {
                    "executor": "aranarium",
                    "environment_ref": "custom",
                    "environment": "base",
                    "size": "large",
                    "command": "python3 registry-check/entry.py",
                    "files": list(checker_files),
                    "secrets": ["NPM_TOKEN"],
                    "repositories": [
                        {
                            "url": "https://github.com/" + config["repository"],
                            "connection": config["github_connection_id"],
                            "access": "read",
                        }
                    ],
                },
            }
        )
    from .runtime_package import ensure_script_budget

    ensure_script_budget(
        root,
        output,
        manifest,
        write,
        project=config["project_id"],
        server=config["server"],
        retained=retained_runtime,
        allow_cutover=runtime_cutover,
    )
    for row in manifest["automations"]:
        if (
            "script" in row
            and sum((output / p).stat().st_size for p in row["script"]["files"]) > 256000
        ):
            raise PolicyError("Complete pilot script exceeds code.files budget")
    data("lap.yaml", manifest)
    data("claims.json", claims)
    return {
        "agents": len(manifest["agents"]),
        "automations": len(manifest["automations"]),
        "claims": claims,
    }


def standalone(
    root,
    profiles,
    base_bundle,
    output,
    *,
    namespace="mcp",
    retained_bundle=None,
    runtime_cutover=False,
):
    """A refused standalone build leaves its prior staged bundle unchanged."""
    from .runtime_package import staged_build

    return staged_build(
        output,
        lambda scratch: _standalone(
            root,
            profiles,
            base_bundle,
            scratch,
            namespace=namespace,
            retained_bundle=retained_bundle,
            runtime_cutover=runtime_cutover,
        ),
    )


def policy_secrets(profiles):
    return json.loads((profiles / "mcp-pilot-policy.json").read_text()).get("worker_secrets", [])

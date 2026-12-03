"""Package the isolated, paused DEV external-review service acceptance profile."""

import argparse
import json
import runpy
from pathlib import Path

from collegium_pipeline.config import load_config
from collegium_pipeline.credentials import DEV_SERVER
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.pilot_bundle import frozen_checkpoint_codec

ROOT = Path(__file__).resolve().parents[1]


def build(output):
    config = load_config(ROOT / "config/dev/review-gates-service.json")
    if (
        config["server"] != DEV_SERVER
        or config["repository"] != "serhii-nochevnyi/collegium-pipeline"
        or config["base_branch"] != "collegium/service-review-gates-v1"
        or config["allowed_paths"] != ["tests/test_review_gates_service.py"]
        or config["required_checks"] != ["quality", "service-review"]
        or config["external_action_checks"] != ["service-review"]
        or config["execution_enabled"]
        or config["broker_enabled"]
    ):
        raise PolicyError("Review-gate service requires its fixed disabled DEV scope")
    base = ROOT / ".local/review-gates-live/base-bundle"
    # Private archive producer only; the manifest below publishes its own inline closure.
    runpy.run_path(str(ROOT / "scripts/build_bundle.py"))["build"](
        ROOT / "config/dev/claude-service.json",
        ROOT / "config/dev/integrations.json",
        base,
        runtime_cutover=True,
    )
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)

    def write(path, text):
        target = output / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    for path in ["controller/entry.py", "controller/runtime.b64", "controller/supervisor.py"]:
        write(path, (base / path).read_text())
    for path in ["controller/settings.json", "controller/epic-settings.json"]:
        write(path, json.dumps(config, sort_keys=True, separators=(",", ":")))
    from collegium_pipeline.service_quality import FILE, profile

    write("controller/" + FILE, json.dumps(profile(config), sort_keys=True, separators=(",", ":")))
    write("controller/integrations.json", json.dumps({"status": [], "role_connections": {}}))
    write("native_github_broker.py", (ROOT / "scripts/native_github_broker.py").read_text())
    write(
        "broker_scope.json",
        json.dumps(
            {k: config[k] for k in ("repository", "base_branch", "allowed_paths")}, sort_keys=True
        ),
    )
    write("recovery_store.py", (ROOT / "scripts/recovery_store.py").read_text())
    write("checkpoint_codec.py", frozen_checkpoint_codec(ROOT))
    write(
        "recovery_scope.json",
        json.dumps({"owner": config["recovery_store"]["owner"]}, sort_keys=True),
    )
    names = [
        "pipeline-review-gates-controller-v1",
        "pipeline-review-gates-broker-v1",
        "pipeline-review-gates-recovery-v1",
    ]
    ids = [
        config["recovery_store"]["owner"],
        config["native_broker"]["automation_id"],
        config["recovery_store"]["automation_id"],
    ]
    files = [
        [
            "controller/entry.py",
            "controller/runtime.b64",
            "controller/supervisor.py",
            "controller/settings.json",
            "controller/epic-settings.json",
            "controller/integrations.json",
            "controller/" + FILE,
        ],
        ["native_github_broker.py", "broker_scope.json"],
        ["recovery_store.py", "checkpoint_codec.py", "recovery_scope.json"],
    ]
    commands = [
        "python3 controller/supervisor.py controller/entry.py",
        "python3 native_github_broker.py",
        "python3 recovery_store.py",
    ]
    automations = []
    for index, name in enumerate(names):
        if sum((output / f).stat().st_size for f in files[index]) > 256000:
            raise PolicyError("Service automation exceeds code.files budget")
        script = {
            "files": files[index],
            "command": commands[index],
            "executor": "aranarium",
            "environment_ref": "custom",
            "environment": "base",
            "size": "small",
        }
        if index == 1:
            script["repositories"] = [
                {
                    "url": "https://github.com/" + config["repository"],
                    "connection": config["github_connection_id"],
                    "access": "contributor",
                }
            ]
        else:
            script["secrets"] = ["PIPELINE_CONTROL_KEY"]
        automations.append(
            {
                "name": name,
                "start": "paused",
                "schedule": "0 0 1 1 *",
                "notify": "none",
                "script": script,
                **({"limits": {"attempt_seconds": 4200}} if index == 0 else {}),
            }
        )
    manifest = {
        "apiVersion": "lap.airslate.com/v1alpha1",
        "kind": "Bundle",
        "metadata": {
            "name": "collegium-review-gates-dev",
            "description": "Isolated DEV synthetic review gates and one-start service acceptance",
        },
        "secrets": [{"name": "PIPELINE_CONTROL_KEY", "delivery": "env"}],
        "automations": automations,
    }
    write("lap.yaml", json.dumps(manifest, indent=2) + "\n")
    claims = {"automation/" + name: aid for name, aid in zip(names, ids, strict=True)}
    write("claims.json", json.dumps(claims, indent=2) + "\n")
    return {
        "claims": claims,
        "automations": len(automations),
        "controller_bytes": sum((output / f).stat().st_size for f in files[0]),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", default=str(ROOT / ".github/lap/collegium-pipeline-dev/review-gates-project")
    )
    print(json.dumps(build(parser.parse_args().output)))

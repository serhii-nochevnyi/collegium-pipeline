"""Package the paused DEV PDF-16414 code-only pilot with a narrow repository scope."""

import argparse
import json
import runpy
from pathlib import Path

from collegium_pipeline.config import load_config
from collegium_pipeline.credentials import DEV_SERVER
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.pilot_bundle import frozen_checkpoint_codec

ROOT = Path(__file__).resolve().parents[1]


def _build(output, *, runtime_cutover=False):
    config = load_config(ROOT / "config/dev/pdf-16414-v3.json")
    if (
        config["server"] != DEV_SERVER
        or config["repository"] != "pdffiller/pdffiller-ai-assistant"
        or config["base_branch"] != "main"
        or config["allowed_paths"]
        != [
            "packages/ai-assistant-utils/src/abTower/sendExperimentAbMetrics.ts",
            "packages/ai-assistant-utils/src/abTower/__test__/sendExperimentAbMetrics.spec.ts",
        ]
        or config["required_checks"]
        != ["checks-required", "Lint & Format Check", "Build", "Tests", "pdf-review"]
        or config["external_action_checks"] != ["pdf-review"]
        or config["execution_enabled"]
        or config["broker_enabled"]
    ):
        raise PolicyError("Review-gate service requires its fixed disabled DEV scope")
    base = ROOT / ".local/pdf-16414-v3/base-bundle"
    # Build the private source closure; resource packaging below uses this project.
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
    if (base / "controller/aggregate.b85").is_file():
        write("controller/aggregate.b85", (base / "controller/aggregate.b85").read_text())
    for path in ["controller/settings.json", "controller/epic-settings.json"]:
        write(path, json.dumps(config, sort_keys=True, separators=(",", ":")))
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
        "pipeline-pdf16414-controller-v3",
        "pipeline-pdf16414-broker-v1",
        "pipeline-pdf16414-recovery-v3",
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
        if index == 1:  # Existing scoped broker remains owned by the v1 installation.
            continue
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
                **({"limits": {"attempt_seconds": 7200}} if index == 0 else {}),
            }
        )
    manifest = {
        "apiVersion": "lap.airslate.com/v1alpha1",
        "kind": "Bundle",
        "metadata": {
            "name": "collegium-pdf16414-v3-dev",
            "description": "DEV PDF-16414: code-only metrics warning pilot",
        },
        "secrets": [{"name": "PIPELINE_CONTROL_KEY", "delivery": "env"}],
        "automations": automations,
    }
    from collegium_pipeline.runtime_package import ensure_script_budget, retained_generations

    retained = retained_generations(output, [base, output], write)
    ensure_script_budget(
        ROOT,
        output,
        manifest,
        write,
        project=config["project_id"],
        server=config["server"],
        retained=retained,
        allow_cutover=runtime_cutover,
    )
    for row in automations:
        if sum((output / path).stat().st_size for path in row["script"]["files"]) > 256000:
            raise PolicyError("Service automation exceeds code.files budget")
    write("lap.yaml", json.dumps(manifest, indent=2) + "\n")
    claims = {
        "automation/" + name: aid for name, aid in zip(names, ids, strict=True) if name != names[1]
    }
    write("claims.json", json.dumps(claims, indent=2) + "\n")
    return {
        "claims": claims,
        "automations": len(automations),
        "controller_bytes": sum(
            (output / f).stat().st_size for f in automations[0]["script"]["files"]
        ),
    }


def build(output, *, runtime_cutover=False):
    from collegium_pipeline.runtime_package import staged_build

    return staged_build(output, lambda scratch: _build(scratch, runtime_cutover=runtime_cutover))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", default=str(ROOT / ".github/lap/collegium-pipeline-dev/pdf-16414-v3-project")
    )
    parser.add_argument(
        "--runtime-cutover",
        action="store_true",
        help="Explicit DEV runtime-resource cutover after native preflight",
    )
    args = parser.parse_args()
    print(json.dumps(build(args.output, runtime_cutover=args.runtime_cutover)))

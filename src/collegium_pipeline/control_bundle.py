"""Build-only independent-control packaging; no task configuration changes."""

import json

from .domain import digest


def add_control(
    root,
    profiles,
    output,
    manifest,
    claims,
    project,
    owner,
    controller_path,
    *,
    controller_name=None,
):
    path = profiles / "control-planes.json"
    if not path.exists():
        return
    binding = json.loads(path.read_text()).get(project)
    if not binding:
        return
    assert binding["owner"] == owner
    files = {
        "controller/entry.py": (output / "controller/entry.py").read_text(),
        "controller/runtime.b64": (output / "controller/runtime.b64").read_text(),
        "control/entry.py": (root / "scripts/control_entry.py").read_text(),
        "control/settings.json": json.dumps(
            {
                "owner": owner,
                "project_id": project,
                "server": "https://agentic-platform.infrateam-dev.xyz",
            },
            sort_keys=True,
        ),
    }
    for name, body in files.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
    sidecar = {**binding, "files_digest": digest(files)}
    target = output / controller_path / "control-plane.json"
    target.write_text(json.dumps(sidecar, sort_keys=True))
    controller = next(
        a
        for a in manifest["automations"]
        if a["name"]
        == (
            controller_name
            or (
                "pipeline-controller"
                if controller_path == "controller"
                else "pipeline-mcp-pilot-controller-v1"
            )
        )
    )
    controller["script"]["files"].append(controller_path + "/control-plane.json")
    manifest["automations"].append(
        {
            "name": binding["name"],
            "start": "paused",
            "schedule": "0 0 1 1 *",
            "notify": "none",
            "limits": {"attempt_seconds": 120},
            "script": {
                "executor": "aranarium",
                "environment_ref": "custom",
                "environment": "base",
                "size": "small",
                "command": "python3 control/entry.py",
                "files": list(files),
                "secrets": ["PIPELINE_CONTROL_KEY"],
            },
        }
    )
    claims["automation/" + binding["name"]] = binding["automation_id"]

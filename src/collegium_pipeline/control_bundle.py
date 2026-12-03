"""Build-only independent-control packaging; no task configuration changes."""

import ast
import json

from .domain import PolicyError, digest


def compact_script(text):
    """Keep the exact executable AST while removing formatting-only artifact bytes."""
    tree = ast.parse(text)
    compiled = ast.unparse(tree) + "\n"
    if ast.dump(ast.parse(compiled)) != ast.dump(tree):
        raise PolicyError("Compiled operations script differs from its reviewed source")
    return compiled


def control_loader(text):
    """Retain the exact shared loader/identity AST without the unused delivery entry."""
    source = ast.parse(text)
    names = {"activate_runtime", "cloud_identity"}
    constants = {
        "_BUNDLE_RUNTIME",
        "_BUNDLE_RUNTIME_SHA256",
        "_BUNDLE_RUNTIME_ENCODING",
        "_BUNDLE_RUNTIME_TEXT_ENCODING",
        "_BUNDLE_AGGREGATE_SHA256",
    }
    body = [
        node
        for node in source.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        or isinstance(node, ast.FunctionDef)
        and node.name in names
        or isinstance(node, ast.Assign)
        and any(isinstance(v, ast.Name) and v.id in constants for v in node.targets)
    ]
    if {n.name for n in body if isinstance(n, ast.FunctionDef)} != names:
        raise PolicyError("Shared control loader functions differ")
    compiled = ast.unparse(ast.Module(body=body, type_ignores=[])) + "\n"
    if ast.dump(ast.parse(compiled)) != ast.dump(ast.Module(body=body, type_ignores=[])):
        raise PolicyError("Shared control loader AST differs")
    return compiled


def operations_sources(output, project, owners):
    """Compile sources from reviewed profile objects, never from a run's input."""
    sources = {}

    def visit(value):
        if isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            binding = value.get("recovery_store")
            if (
                value.get("server") == "https://agentic-platform.infrateam-dev.xyz"
                and value.get("project_id") == project
                and isinstance(binding, dict)
                and binding.get("owner") in owners
            ):
                source = {"binding": binding, "namespace": "delivery"}
                key = binding["automation_id"]
                if key in sources and sources[key] != source:
                    raise PolicyError("Operations source has ambiguous frozen bindings")
                sources[key] = source
            for child in value.values():
                visit(child)

    folder = output / "controller"
    primary = folder / "settings.json"
    if primary.exists():
        visit(json.loads(primary.read_text()))
    for path in sorted(folder.glob("*.json")):
        visit(json.loads(path.read_text()))
    # The pilot has its own output prefix and recovery owner.
    for path in sorted((output / "mcp-pilot").glob("*.json")):
        visit(json.loads(path.read_text()))
    return list(sources.values())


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
    owners = [owner]
    investigation = claims.get("automation/pipeline-investigate")
    if controller_path == "controller" and investigation:
        owners.append(investigation)
    sources = operations_sources(output, project, owners)
    files = {
        "control/runtime.py": control_loader((output / "controller/entry.py").read_text()),
        "controller/runtime.b64": (output / "controller/runtime.b64").read_text(),
        "control/entry.py": (root / "scripts/control_entry.py").read_text(),
        "control/operations.py": compact_script(
            (root / "scripts/control_operations.py").read_text()
        ),
        "control/settings.json": json.dumps(
            {
                "owner": owner,
                "owners": owners,
                "sources": sources,
                "project_id": project,
                "server": "https://agentic-platform.infrateam-dev.xyz",
            },
            sort_keys=True,
        ),
    }
    aggregate = output / "controller/aggregate.b85"
    if aggregate.is_file():
        files["controller/aggregate.b85"] = aggregate.read_text()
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

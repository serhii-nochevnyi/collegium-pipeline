"""Build-only stateless runtime generations; no installation or native grants."""

import base64
import copy
import hashlib
import json
import re
from pathlib import Path

from .control_bundle import control_loader
from .domain import PolicyError, digest

DEV = "https://agentic-platform.infrateam-dev.xyz"
INERT_ENTRY = '"""Storage only; use the pinned native Viewer path."""\nraise SystemExit(0)\n'


def definition(sha):
    name = "runtime-" + base64.b32encode(bytes.fromhex(sha)).decode().rstrip("=").lower()
    prefix = "runtimes/" + sha + "/"
    return {
        "name": name,
        "start": "paused",
        "schedule": "0 0 1 1 *",
        "notify": "none",
        "limits": {"attempt_seconds": 60},
        "script": {
            "executor": "aranarium",
            "environment_ref": "custom",
            "environment": "base",
            "size": "small",
            "command": "python3 " + prefix + "entry.py",
            "files": [prefix + "entry.py", prefix + "runtime.b64"],
            "secrets": [],
            "variables": [],
            "repositories": [],
            "mcp_servers": [],
        },
    }


def prepare_generation(output, manifest, write, project):
    raw_text = (output / "controller/runtime.b64").read_bytes()
    raw = base64.b85decode(raw_text)
    if base64.b85encode(raw) != raw_text:
        raise PolicyError("Runtime carrier requires the canonical existing archive")
    sha = hashlib.sha256(raw).hexdigest()
    row = definition(sha)
    prefix = "runtimes/" + sha + "/"
    carrier_files = {prefix + "entry.py": INERT_ENTRY, prefix + "runtime.b64": raw_text.decode()}
    for path, text in carrier_files.items():
        target = output / path
        if target.exists() and target.read_text() != text:
            raise PolicyError("An existing digest runtime generation cannot be rewritten")
        write(path, text)
    existing = [a for a in manifest["automations"] if a["name"] == row["name"]]
    if existing:
        if existing != [row]:
            raise PolicyError("An existing runtime carrier declaration differs")
    else:
        manifest["automations"].append(row)
    if sum(len(x.encode()) for x in carrier_files.values()) > 256000:
        raise PolicyError("Shared runtime generation exceeds platform code.files budget")
    return {
        "schema_version": "runtime-source/v1",
        "server": DEV,
        "project_id": project,
        "name": row["name"],
        "archive_sha256": sha,
        "files_digest": digest(carrier_files),
    }


def staged_build(output, produce):
    """Validate in scratch first so a refused build preserves the prior artifact."""
    import shutil
    import tempfile

    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pipeline-build-", dir=output.parent) as temporary:
        scratch = Path(temporary) / "bundle"
        if output.exists():
            shutil.copytree(output, scratch)
        result = produce(scratch)
        shutil.copytree(scratch, output, dirs_exist_ok=True)
        return result


def require_retained_bundle(source):
    """An explicit release history is required input, never a best-effort hint."""
    if source is not None and not (Path(source) / "lap.yaml").is_file():
        raise PolicyError("Explicit retained bundle requires its reviewed lap.yaml")


def retained_generations(output, sources, write):
    """Seed clean staging from reviewed bundle sources, never only prior output."""
    rows = {}
    for source in sources:
        source = Path(source)
        manifest_path = source / "lap.yaml"
        if not manifest_path.exists():
            continue
        for row in json.loads(manifest_path.read_text()).get("automations", []):
            if not row.get("name", "").startswith("runtime-"):
                continue
            if row["name"] in rows and rows[row["name"]] != row:
                raise PolicyError("Retained runtime declarations conflict")
            for path in row.get("script", {}).get("files", []):
                if not re.fullmatch(r"runtimes/[0-9a-f]{64}/(?:entry.py|runtime.b64)", path):
                    raise PolicyError("Retained runtime path is invalid")
                text = (source / path).read_text()
                target = Path(output) / path
                if target.exists() and target.read_text() != text:
                    raise PolicyError("Retained runtime files conflict")
                write(path, text)
            rows[row["name"]] = copy.deepcopy(row)
    return list(rows.values())


def ensure_script_budget(
    root, output, manifest, write, *, project, server, retained=(), allow_cutover=False
):
    """Keep old generations and switch only archive-bearing parents when needed."""
    output = Path(output)
    for row in retained:
        if not re.fullmatch(r"runtime-[a-z2-7]{52}", row.get("name", "")):
            continue
        files = row.get("script", {}).get("files", [])
        archive = next((p for p in files if p.endswith("/runtime.b64")), None)
        if not archive:
            raise PolicyError("Retained runtime carrier has no immutable archive")
        data = (output / archive).read_bytes()
        raw = base64.b85decode(data)
        sha = hashlib.sha256(raw).hexdigest()
        if base64.b85encode(raw) != data or row != definition(sha):
            raise PolicyError("Retained runtime generation declaration changed")
        existing = [a for a in manifest["automations"] if a["name"] == row["name"]]
        if existing and existing != [row]:
            raise PolicyError("Retained runtime generation was replaced")
        if not existing:
            manifest["automations"].append(copy.deepcopy(row))
        expected_entry = "runtimes/" + sha + "/entry.py"
        if (output / expected_entry).read_text() != INERT_ENTRY:
            raise PolicyError("Retained runtime generation code changed")
        for path in files:
            write(path, (output / path).read_text())
    parents = [
        a
        for a in manifest["automations"]
        if "controller/runtime.b64" in a.get("script", {}).get("files", [])
    ]
    aggregate = output / "controller/aggregate.b85"
    if aggregate.is_file() and re.search(
        r'_BUNDLE_AGGREGATE_SHA256 = "[a-f0-9]{64}"',
        (output / "controller/entry.py").read_text(),
    ):
        for row in parents:
            if "controller/aggregate.b85" not in row["script"]["files"]:
                row["script"]["files"].append("controller/aggregate.b85")
    if not (output / "controller/runtime-source.json").exists() and not any(
        sum((output / p).stat().st_size for p in a["script"]["files"]) > 256000 for a in parents
    ):
        return None
    if server != DEV:
        raise PolicyError("Runtime carrier cutover is implemented for DEV only")
    if allow_cutover is not True:
        raise PolicyError("Runtime carrier requires explicit DEV cutover after native preflight")
    if "runtime-source.json" not in (output / "controller/entry.py").read_text():
        raise PolicyError("Thin runtime parents require the verified bootstrap entry")
    raw = base64.b85decode((output / "controller/runtime.b64").read_bytes())
    expected = hashlib.sha256(raw).hexdigest()
    entry = (output / "controller/entry.py").read_text()
    if f'_BUNDLE_RUNTIME_SHA256 = "{expected}"' not in entry:
        raise PolicyError("Runtime parent archive pin differs before carrier packaging")
    spec = prepare_generation(output, manifest, write, project)
    write("controller/runtime_source.py", (root / "scripts/runtime_source.py").read_text())
    write("controller/runtime-source.json", json.dumps(spec, sort_keys=True, separators=(",", ":")))
    for row in parents:
        row["script"]["files"] = [
            p for p in row["script"]["files"] if p != "controller/runtime.b64"
        ]
        row["script"]["files"].extend(
            ["controller/runtime_source.py", "controller/runtime-source.json"]
        )
    control = [a for a in parents if "control/runtime.py" in a["script"]["files"]]
    if control:
        write("control/runtime.py", control_loader((output / "controller/entry.py").read_text()))
        if len(control) != 1:
            raise PolicyError("Runtime source requires one separately pinned control plane")
        files = {p: (output / p).read_text() for p in control[0]["script"]["files"]}
        for path in output.glob("*/control-plane.json"):
            value = json.loads(path.read_text())
            if value.get("name") == control[0]["name"]:
                value["files_digest"] = digest(files)
                write(str(path.relative_to(output)), json.dumps(value, sort_keys=True))
    return spec

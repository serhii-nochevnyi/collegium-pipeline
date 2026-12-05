"""Read-only native parent-key probe; never dispatch or import core modules."""

import hashlib
import json
import os
import runpy
import sys
import zipfile
from pathlib import Path


def main():
    before = set(sys.modules)
    root = Path(__file__).resolve().parent.parent / "controller"
    activate = runpy.run_path(str(root / "entry.py"))["activate_runtime"]
    activate(root, environ=os.environ)
    runtime = activate.__globals__["_BUNDLE_RUNTIME"]
    archive = Path(runtime.name) / "runtime.zip"
    with zipfile.ZipFile(archive) as value:
        members = value.namelist()
    spec = json.loads((root / "runtime-source.json").read_text())
    carrier = (
        {
            "schema_version": "runtime-preflight/v2",
            "carriers": [part["name"] for part in spec["parts"]],
        }
        if spec["schema_version"] == "runtime-source/v2"
        else {"schema_version": "runtime-preflight/v1", "carrier": spec["name"]}
    )
    imported = any(
        name == "collegium_pipeline" or name.startswith("collegium_pipeline.")
        for name in set(sys.modules) - before
    )
    if imported:
        raise RuntimeError("Preflight loaded the delivery runtime")
    print(
        json.dumps(
            {
                **carrier,
                "outcome": "verified",
                "project_id": spec["project_id"],
                "archive_sha256": spec["archive_sha256"],
                "zip_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                "module_count": len(members),
                "core_imported": imported,
            }
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError, OSError) as exc:
        print(json.dumps({"outcome": "refused", "type": type(exc).__name__}), flush=True)
        raise SystemExit(75 if type(exc).__name__ == "RuntimeSourceUnavailable" else 2) from None

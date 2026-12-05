"""Separate short control mailbox, sharing the verified runtime only."""

import json
import os
import runpy
import sys
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    hooks = runpy.run_path(str(root / "runtime.py"))
    hooks["activate_runtime"](root.parent / "controller")
    from collegium_pipeline.control_plane import serve

    operations = runpy.run_path(str(root / "operations.py"))["overview"]
    hooks["overview"] = operations

    serve(json.loads(Path("/job/event.json").read_text())["data"], root, os.environ, hooks)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError, OSError) as exc:
        result = {"outcome": "refused", "type": type(exc).__name__}
        if type(exc).__name__ == "ControlSnapshotRequired":
            result["required_action"] = (
                "Publish the current controller snapshot, then reissue the control request"
            )
        print(json.dumps(result), file=sys.stderr)
        raise SystemExit(75 if type(exc).__name__ == "RuntimeSourceUnavailable" else 2) from None

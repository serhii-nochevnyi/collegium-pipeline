"""Installed manual pilot; use the same verified runtime and native fence hooks."""

import json
import os
import runpy
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    hooks = runpy.run_path(str(root.parent / "controller/entry.py"))
    hooks["activate_runtime"](root.parent / "controller")
    from collegium_pipeline.pilot_cloud import run

    return run(json.loads(Path("/job/event.json").read_text())["data"], root, os.environ, hooks)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError) as exc:
        from collegium_pipeline.automatic_recovery import temporary_failure

        temporary = temporary_failure(exc)
        raise SystemExit(75 if temporary else 2) from None

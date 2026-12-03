"""Installed manual pilot; use the same verified runtime and native fence hooks."""

import json
import os
import runpy
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    hooks = runpy.run_path(str(root.parent / "controller/entry.py"))
    try:
        hooks["activate_runtime"](root.parent / "controller", environ=os.environ)
    except (RuntimeError, ValueError, OSError) as exc:
        temporary = type(exc).__name__ == "RuntimeSourceUnavailable"
        print(
            "COLLEGIUM_PILOT_ERROR="
            + json.dumps(
                {
                    "type": type(exc).__name__,
                    "temporary": temporary,
                    "message": "Runtime bootstrap failed",
                }
            ),
            flush=True,
        )
        raise SystemExit(75 if temporary else 2) from None
    from collegium_pipeline.pilot_cloud import run

    return run(json.loads(Path("/job/event.json").read_text())["data"], root, os.environ, hooks)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError) as exc:
        from collegium_pipeline.automatic_recovery import temporary_failure
        from collegium_pipeline.domain import PolicyError

        temporary = temporary_failure(exc)
        print(
            "COLLEGIUM_PILOT_ERROR="
            + json.dumps(
                {
                    "type": type(exc).__name__,
                    "message": str(exc)
                    if isinstance(exc, PolicyError)
                    else "Runtime request failed",
                    "temporary": temporary,
                }
            ),
            flush=True,
        )
        raise SystemExit(75 if temporary else 2) from None

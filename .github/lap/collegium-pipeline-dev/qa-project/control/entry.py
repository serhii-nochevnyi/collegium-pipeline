"""Separate short control mailbox, sharing the verified runtime only."""

import json
import os
import runpy
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    hooks = runpy.run_path(str(root.parent / "controller/entry.py"))
    hooks["activate_runtime"](root.parent / "controller")
    from collegium_pipeline.control_plane import serve

    serve(json.loads(Path("/job/event.json").read_text())["data"], root, os.environ, hooks)


if __name__ == "__main__":
    main()

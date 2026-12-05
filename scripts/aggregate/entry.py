"""Dedicated paused DEV authority entry; stdout is never a native grant."""

import json
import os
import sys
from pathlib import Path


def main(root=None, environ=None, http=None, event_path="/job/event.json"):
    root = Path(root or Path(__file__).resolve().parent)
    environ = os.environ if environ is None else environ
    key = environ.get("PIPELINE_CONTROL_KEY")
    if not isinstance(key, str) or not key:
        raise ValueError("Authority needs its project control key")
    sys.path.insert(0, str(root.parent))
    from aggregate import actor, origin, sources
    from aggregate.transport import JsonHttp

    config = json.loads((root / "settings.json").read_text())
    writer = {"project_id": config["project_id"]}
    for field, variable in (
        ("automation_id", "LAP_AUTOMATION_ID"),
        ("run_id", "LAP_RUN_ID"),
        ("attempt_id", "LAP_ATTEMPT_ID"),
    ):
        writer[field] = environ.get(variable)
    http = http or JsonHttp(origin.DEV, {"X-Api-Key": key}, timeout=3)
    with Path(event_path).open("rb") as handle:
        data = handle.read(16_385)
    if len(data) > 16_384:
        raise ValueError("Authority event exceeds its bounded envelope")
    envelope = json.loads(data)
    if not isinstance(envelope, dict) or not isinstance(envelope.get("data"), dict):
        raise ValueError("Authority event requires an object data envelope")
    event = envelope["data"]
    directory = Path(environ["ARANARIUM_STATE_DIR"])
    if event == {"action": "aggregate", "operation": "upgrade"}:
        plan = json.loads((root / "upgrade.json").read_text())
        return actor.upgrade_exchange(directory, config, writer, event, http, key, plan)
    return actor.exchange(
        directory,
        config,
        writer,
        event,
        http,
        key,
        lambda source, **options: sources.read_snapshot(source, http, **options),
    )


if __name__ == "__main__":
    try:
        print(json.dumps(main()))
    except (ValueError, OSError, RuntimeError, KeyError) as error:
        print(
            json.dumps(
                {"error": type(error).__name__, "outcome": "inspect_original_authority_run"}
            ),
            file=sys.stderr,
        )
        raise SystemExit(2) from None

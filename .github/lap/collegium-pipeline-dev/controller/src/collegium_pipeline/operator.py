"""Remote-only manual client. All state changes run in the installed DEV bundle."""

import argparse
import json
import time
from pathlib import Path

from .credentials import DEV_SERVER, local_platform
from .domain import PolicyError

PROJECT = "prj_9b04bbed49c94de99377ca21d628799f"
CONTROLLER = "aut_cd5c949c35584609b8b286ef01da9946"
INVESTIGATE = "aut_3195601070a74fa087f40cb1177c322f"


def event_for(command, lane, *, payload=None, root=None, jira=None):
    if command == "start":
        if jira and lane in {"ticket", "epic"} and payload is None:
            return {"action": lane, "operation": "import-jira", "key": jira}
        if payload is None or jira:
            raise PolicyError("Start needs one snapshot file or a Jira key")
        return {
            "action": lane,
            "operation": "prepare",
            {"ticket": "task", "epic": "graph", "investigate": "intake"}[lane]: payload,
        }
    if command == "preview":
        if lane not in {"ticket", "epic"} or not jira or payload is not None:
            raise PolicyError("Jira preview needs a ticket/epic key")
        return {"action": lane, "operation": "preview-jira", "key": jira}
    if command not in {"status", "pause", "resume"} or not root or jira or payload is not None:
        raise PolicyError("Control needs only an existing run ID")
    return {"action": lane, "operation": command, "run_id": root}


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def submit(http, path, lane, event):
    # An existing receipt always means observe the original request. Never POST again.
    path.parent.mkdir(parents=True, exist_ok=True)
    owner = INVESTIGATE if lane == "investigate" else CONTROLLER
    row, _ = http.request("GET", "/api/automations/" + owner)
    if row["status"] != "paused" or row["project_id"] != PROJECT:
        raise PolicyError("Manual operator requires its paused DEV project automation")
    record = {"automation_id": owner, "event": event, "status": "submission_pending"}
    with path.open("x") as out:
        out.write(json.dumps(record, indent=2))
    try:
        ack, _ = http.request("POST", "/api/automations/" + owner + "/run", {"data": event})
    except Exception:
        record["status"] = "unknown"
        save(path, record)
        raise
    record["ack"] = ack
    record["remote_run"] = (ack.get("run") or {}).get("id")
    item = ack.get("item")
    record["item_id"] = item.get("id") if isinstance(item, dict) else item
    record["status"] = "queued"
    save(path, record)
    return record


def observe(http, path):
    record = json.loads(path.read_text())
    base = "/api/automations/" + record["automation_id"] + "/runs"
    if not record.get("remote_run"):
        if not record.get("item_id"):
            raise PolicyError(
                "Submission acknowledgment is unknown; reconcile before another start"
            )
        rows, _ = http.request("GET", base + "?limit=100")
        matches = [r for r in rows["runs"] if r.get("item_id") == record["item_id"]]
        if len(matches) > 1:
            raise PolicyError("Multiple native runs for one item")
        if not matches:
            return record
        record["remote_run"] = matches[0]["id"]
    row, _ = http.request("GET", base + "/" + record["remote_run"])
    record["status"] = row["status"]
    record["code_ref"] = row.get("code_ref")
    record["output_cut"] = row.get("output_cut", False)
    for line in (row.get("output_tail") or "").splitlines():
        if line.startswith(
            (
                "COLLEGIUM_TICKET_RESULT=",
                "COLLEGIUM_EPIC_RESULT=",
                "COLLEGIUM_INVESTIGATION_RESULT=",
            )
        ):
            record["result"] = json.loads(line.split("=", 1)[1])
    if row["status"] == "failed":
        record["error"] = row.get("error")
    save(path, record)
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=["start", "preview", "status", "pause", "resume", "observe"]
    )
    parser.add_argument("--lane", choices=["ticket", "epic", "investigate"])
    parser.add_argument("--input", type=Path)
    parser.add_argument("--jira")
    parser.add_argument("--profile", choices=["working"])
    parser.add_argument("--run-id")
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--wait", type=int, choices=range(0, 46), default=0, metavar="0..45")
    args = parser.parse_args(argv)
    http = local_platform(server=DEV_SERVER, timeout=45)
    if args.command != "observe":
        if not args.lane:
            parser.error("--lane is required")
        payload = json.loads(args.input.read_text()) if args.input else None
        event = event_for(
            args.command, args.lane, payload=payload, root=args.run_id, jira=args.jira
        )
        if args.profile:
            if args.lane not in {"ticket", "epic"}:
                parser.error("--profile working applies only to ticket/epic")
            event["profile"] = args.profile
        record = submit(http, args.receipt, args.lane, event)
    else:
        record = observe(http, args.receipt)
    end = time.monotonic() + args.wait
    while args.wait and record["status"] in {"queued", "running", "waiting"}:
        record = observe(http, args.receipt)
        if time.monotonic() >= end:
            break
        if record["status"] in {"queued", "running", "waiting"}:
            time.sleep(2)
    print(json.dumps(record))
    return (
        1
        if (
            record["status"] in {"failed", "cancelled"}
            or record.get("output_cut")
            or record.get("result", {}).get("valid") is False
        )
        else 0
    )


if __name__ == "__main__":
    raise SystemExit(main())

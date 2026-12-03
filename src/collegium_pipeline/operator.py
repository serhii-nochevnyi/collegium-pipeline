"""Remote-only manual client. All state changes run in the installed DEV bundle."""

import argparse
import copy
import json
import time
from pathlib import Path

from .credentials import DEV_SERVER, local_platform
from .domain import PolicyError

PROJECT = "prj_9b04bbed49c94de99377ca21d628799f"
CONTROLLER = "aut_cd5c949c35584609b8b286ef01da9946"
INVESTIGATE = "aut_3195601070a74fa087f40cb1177c322f"
QUALITY_STAGES = ("validation", "review")
PROGRESS_MARKER = "COLLEGIUM_DELIVERY_PROGRESS="
PROGRESS_FIELDS = ("run_id", "state", "head", "cycle")
RESULT_FIELDS = ("run_id", "state", "head", "base", "cycle", "tokens", "reason")
REVISION_MATCH = (("head", "head"), ("base", "base"), ("admission_config_digest", "config_digest"))


def event_for(command, lane, *, payload=None, root=None, jira=None, profile=None, source_id=None):
    if lane not in {"ticket", "epic", "investigate"}:
        raise PolicyError("Choose a ticket, epic or investigate lane")
    if profile is not None and not (
        profile == "working"
        and lane in {"ticket", "epic"}
        or profile in {"epic-integration", "epic-execution", "epic-native", "epic-template"}
        and lane == "epic"
        or profile in ("service-quality", "working-quality", "working-artifacts")
        and lane == "ticket"
    ):
        raise PolicyError("Selected delivery profile is not available for this lane")
    if command == "overview":
        if any(v is not None for v in (payload, root, jira, profile, source_id)):
            raise PolicyError("Overview accepts no task, profile or run input")
        return {"action": "delivery-control", "operation": "overview"}
    if command == "refresh-base":
        if (
            lane != "ticket"
            or not root
            or jira
            or source_id
            or not isinstance(payload, dict)
            or set(payload) != {"old_base", "head", "new_base"}
        ):
            raise PolicyError("Base refresh needs a ticket root and exact old_base/head/new_base")
        event = {"action": lane, "operation": command, "run_id": root, **payload}
    elif command == "review-findings":
        if (
            lane != "ticket"
            or not root
            or jira
            or source_id
            or not isinstance(payload, dict)
            or set(payload) != {"head", "check", "report", "accepted_ids"}
            or not isinstance(payload["accepted_ids"], list)
            or not payload["accepted_ids"]
        ):
            raise PolicyError(
                "Review repair needs a ticket root, exact head, report and selected IDs"
            )
        event = {"action": lane, "operation": command, "run_id": root, **payload}
    elif command in {"decision-preview", "approve-decision"}:
        if lane != "investigate" or not root or jira or source_id:
            raise PolicyError("Decision control requires an investigate run")
        if (command == "decision-preview" and payload is not None) or (
            command == "approve-decision" and payload is None
        ):
            raise PolicyError("Approval needs an exact decision request; preview needs no input")
        event = {"action": lane, "operation": command, "run_id": root}
        if payload is not None:
            event["decision"] = payload
    elif command in {"export-preview", "export-jira", "reconcile-jira"}:
        if lane != "epic" or profile != "working" or not root or jira or source_id:
            raise PolicyError("Jira export requires a working epic root")
        event = {"action": lane, "operation": command, "run_id": root}
        if command in {"export-jira", "reconcile-jira"}:
            fields = (
                {"plan_digest", "denied_run"} if command == "reconcile-jira" else {"plan_digest"}
            )
            if not isinstance(payload, dict) or set(payload) != fields:
                raise PolicyError("Export needs the exact preview plan digest")
            event.update(payload)
        elif payload is not None:
            raise PolicyError("Export preview accepts no payload")
    elif command in {"preview-final-target", "refresh-final-target"}:
        if lane != "epic" or profile != "epic-template" or not root or jira or source_id:
            raise PolicyError("Target refresh needs only its existing installed template epic")
        event = {"action": "epic", "operation": command, "profile": profile, "run_id": root}
        if command == "preview-final-target":
            if payload is not None:
                raise PolicyError("Target preview accepts no caller-supplied policy")
        else:
            if isinstance(payload, dict) and payload.get("status") == "succeeded":
                payload = payload.get("result")
            if isinstance(payload, dict) and "event" in payload:
                payload = payload["event"]
            if (
                not isinstance(payload, dict)
                or set(payload) != set(event) | {"hold_digest", "source_head", "target_head"}
                or any(payload[k] != v for k, v in event.items())
            ):
                raise PolicyError("Target refresh input must be its exact succeeded preview event")
            from .epic_integration_contract import sha

            sha(payload["hold_digest"], 64)
            sha(payload["source_head"])
            sha(payload["target_head"])
            event = dict(payload)
    elif command == "final-pr":
        if (
            lane != "epic"
            or profile not in {"working", "epic-integration", "epic-native", "epic-template"}
            or not root
            or payload
            or jira
            or source_id
        ):
            raise PolicyError("Final PR needs only an integrated working epic root")
        event = {"action": lane, "operation": command, "run_id": root}
    elif command == "handoff":
        if (
            lane != "epic"
            or profile not in {"working", "epic-template"}
            or payload is None
            or root
            or jira
            or source_id
        ):
            raise PolicyError("Handoff requires a signed approval and the working epic lane")
        if isinstance(payload, dict) and payload.get("status") == "succeeded":
            payload = payload.get("result", {}).get("approval")
        if not isinstance(payload, dict) or set(payload) != {"body", "approval_id", "signature"}:
            raise PolicyError("Handoff input is a sealed approval or its succeeded receipt")
        event = {"action": "epic", "operation": "import-decision", "decision": payload}
    elif command in {"preflight", "mcp-preflight"}:
        if payload is not None or root or jira or source_id:
            raise PolicyError("Preflight accepts no task, run or source input")
        if command == "mcp-preflight" and lane != "investigate":
            raise PolicyError("MCP preflight belongs to investigate")
        if lane == "ticket":
            if profile != "working":
                raise PolicyError("Ticket preflight requires --profile working")
            return {"action": "working-preflight"}
        event = {"action": lane, "operation": command}
    elif command == "evidence":
        if lane != "investigate" or not root or not source_id or payload is not None or jira:
            raise PolicyError("Evidence needs an investigate run and source ID")
        event = {"action": lane, "operation": command, "run_id": root, "source_id": source_id}
    elif command in {"projection-apply", "projection-reconcile"}:
        if (
            lane != "ticket"
            or not root
            or jira
            or source_id
            or not isinstance(payload, dict)
            or set(payload) != {"plan_digest"}
        ):
            raise PolicyError(
                "Projection control needs an existing ticket and exact plan_digest input"
            )
        event = {"action": lane, "operation": command, "run_id": root, **payload}
    elif command == "projection-preview":
        if lane != "ticket" or not root or payload is not None or jira or source_id:
            raise PolicyError("Projection preview needs only an existing ticket run")
        event = {"action": lane, "operation": command, "run_id": root}
    elif source_id:
        raise PolicyError("Source ID applies only to evidence")
    elif command in {"start", "prepare"}:
        if jira and lane in {"ticket", "epic"} and payload is None:
            event = {
                "action": lane,
                "operation": "start-jira"
                if command == "start"
                and (
                    lane == "ticket"
                    or profile in {"epic-execution", "epic-native", "epic-template"}
                )
                else "import-jira",
                "key": jira,
            }
        else:
            if payload is None or jira or root:
                raise PolicyError("Start needs one snapshot file or a Jira key")
            event = {
                "action": lane,
                "operation": "start"
                if command == "start"
                and (
                    lane == "ticket"
                    or profile in {"epic-execution", "epic-native", "epic-template"}
                )
                else "prepare",
                {"ticket": "task", "epic": "graph", "investigate": "intake"}[lane]: payload,
            }
    elif command == "preview":
        if lane not in {"ticket", "epic"} or not jira or payload is not None:
            raise PolicyError("Jira preview needs a ticket/epic key")
        event = {"action": lane, "operation": "preview-jira", "key": jira}
    else:
        if (
            command not in {"status", "pause", "resume", "cancel", "drain"}
            or not root
            or jira
            or payload is not None
        ):
            raise PolicyError("Control needs only an existing run ID")
        if command in {"cancel", "drain"} and lane == "investigate":
            raise PolicyError("Cancel/drain currently applies to ticket and epic")
        event = {"action": lane, "operation": command, "run_id": root}
    return event | ({"profile": profile} if profile else {})


def _quality(entry, result):
    if not isinstance(entry, dict):
        return None
    revision = entry.get("revision")
    current = isinstance(revision, dict) and all(
        isinstance(result.get(admitted), str)
        and result[admitted]
        and revision.get(evidence) == result[admitted]
        for admitted, evidence in REVISION_MATCH
    )
    return {
        "verdict": entry.get("verdict"),
        "revision": copy.deepcopy(revision),
        "session_id": entry.get("session_id"),
        "current": current,
    }


def _progress(value):
    """Whitelisted advisory snapshot of a native progress marker, or None if not an object."""
    if not isinstance(value, dict):
        return None
    pr = value.get("pr")
    return {key: value.get(key) for key in PROGRESS_FIELDS} | {
        "pr": {"number": pr.get("number"), "url": pr.get("url")} if isinstance(pr, dict) else None
    }


def summarize(record):
    """Compact display view. `current` is revision equality only, not acceptance or a gate.

    `progress` is an advisory snapshot, never a result, quality receipt, CI verdict or authority.
    """
    result = record.get("result")
    result = result if isinstance(result, dict) else {}
    if result.get("schema_version") == "operations-overview/v1":
        return {
            "status": record.get("status"),
            **{
                k: result.get(k)
                for k in (
                    "schema_version",
                    "project_id",
                    "coverage",
                    "complete",
                    "sources",
                    "unavailable",
                    "canonical_runs",
                    "state_counts",
                    "accounted_tokens",
                    "unknown_token_runs",
                    "billed_usd",
                    "billed_usd_state",
                    "captured_at",
                    "acceptance_authority",
                )
            },
            "visible_rows": len(result.get("rows", [])),
            "visible_workers": len(result.get("workers", [])),
            "omitted_rows": result.get("omitted_rows"),
            "omitted_workers": result.get("omitted_workers"),
        }
    quality = result.get("quality")
    quality = quality if isinstance(quality, dict) else {}
    final = result.get("final_pr")
    final = final if isinstance(final, dict) else {}
    pr, ci = result.get("pr", final.get("pr")), result.get("ci", final.get("ci"))
    return {
        "automation_id": record.get("automation_id"),
        "remote_run": record.get("remote_run"),
        "status": record.get("status"),
        **{key: result.get(key) for key in RESULT_FIELDS},
        "head": result.get("head", result.get("integration_head")),
        "pr": {"number": pr.get("number"), "url": pr.get("url")} if isinstance(pr, dict) else None,
        "ci": (
            {key: copy.deepcopy(ci.get(key)) for key in ("state", "head", "external_actions")}
            if isinstance(ci, dict)
            else None
        ),
        "quality": {stage: _quality(quality.get(stage), result) for stage in QUALITY_STAGES},
        "progress": _progress(record.get("progress")),
        **(
            {
                "finalization_hold": {
                    key: copy.deepcopy(result["finalization_hold"].get(key))
                    for key in (
                        "code",
                        "state",
                        "superseded_by",
                        "expected_target",
                        "observed_target",
                        "source_head",
                        "required_action",
                    )
                }
            }
            if isinstance(result.get("finalization_hold"), dict)
            else {}
        ),
        **(
            {
                "observation_window": {
                    key: copy.deepcopy(result["observation_window"].get(key))
                    for key in ("state", "native_run", "deadline", "required_action")
                }
            }
            if isinstance(result.get("observation_window"), dict)
            else {}
        ),
    }


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def submit(http, path, lane, event, *, config=None):
    # An existing receipt always means observe the original request. Never POST again.
    if event.get("operation") == "overview" and (config is not None or lane != "ticket"):
        raise PolicyError("Overview uses only its fixed project control channel")
    path.parent.mkdir(parents=True, exist_ok=True)
    owner = INVESTIGATE if lane == "investigate" else CONTROLLER
    project = PROJECT
    if config is not None:
        from .config import config_digest
        from .recovery import intended_execution

        if lane not in {"ticket", "epic"} or config["server"] != DEV_SERVER:
            raise PolicyError("Explicit delivery configuration must target DEV ticket/epic")
        if config["execution_enabled"] or config["broker_enabled"]:
            raise PolicyError("Remote operator needs a disabled installed profile")
        owner, project = config["recovery_store"]["owner"], config["project_id"]
        code, _ = http.request("GET", "/api/automations/" + owner + "/code")
        from .profile_bundle import installed_file

        settings = "controller/" + {
            "working": "working-settings.json",
            "epic-integration": "epic-integration-settings.json",
            "service-quality": "service-quality-settings.json",
            "working-quality": "working-quality-settings.json",
            "working-artifacts": "working-artifacts-settings.json",
        }.get(event.get("profile"), "settings.json")
        if event.get("profile") == "epic-template":
            from .template_catalog import Catalog

            installed = json.loads(
                installed_file(
                    code["current"]["files"], "controller/working-artifacts-settings.json"
                )
            )
            Catalog(
                json.loads(
                    installed_file(code["current"]["files"], "controller/epic-templates.json")
                ),
                {"working-artifacts": installed},
            )
        elif event.get("profile") in {"epic-execution", "epic-native"}:
            from .epic_drive import settings as execution_settings

            installed = execution_settings(
                json.loads(
                    installed_file(
                        code["current"]["files"], "controller/working-artifacts-settings.json"
                    )
                ),
                json.loads(
                    code["current"]["files"][
                        "controller/epic-native.json"
                        if event.get("profile") == "epic-native"
                        else "controller/epic-delivery.json"
                    ]
                ),
                json.loads(code["current"]["files"]["controller/epic-execution.json"]),
            )
        elif event.get("profile") == "epic-integration":
            from .epic_profile import settings as epic_profile_settings

            installed = epic_profile_settings(
                json.loads(
                    installed_file(code["current"]["files"], "controller/working-settings.json")
                ),
                json.loads(code["current"]["files"]["controller/epic-delivery.json"]),
            )
        else:
            installed = json.loads(installed_file(code["current"]["files"], settings))
        if config_digest(intended_execution(installed)) != config_digest(
            intended_execution(config)
        ):
            raise PolicyError("Explicit profile differs from installed controller settings")
    row, _ = http.request("GET", "/api/automations/" + owner)
    if row["status"] != "paused" or row["project_id"] != project:
        raise PolicyError("Manual operator requires its paused DEV project automation")
    if (
        event.get("operation") == "overview"
        or (
            lane == "ticket"
            or lane == "epic"
            and event.get("profile") in {"epic-execution", "epic-native", "epic-template"}
        )
        and event.get("operation") in {"status", "cancel", "drain"}
        and row.get("running_run_id")
    ):
        mapping = Path(__file__).resolve().parents[2] / "config/dev/control-planes.json"
        bindings = json.loads(mapping.read_text()) if mapping.exists() else {}
        binding = bindings.get(project)
        if not binding or binding["owner"] != owner:
            raise PolicyError("Running start needs an installed independent control channel")
        owner = binding["automation_id"]
        control, _ = http.request("GET", "/api/automations/" + owner)
        if control["status"] != "paused" or control["project_id"] != project:
            raise PolicyError("Independent control must remain paused in the same project")
        event = {
            "action": "delivery-control",
            "operation": event["operation"],
            **({"run_id": event["run_id"]} if event.get("run_id") else {}),
        }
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
    progress = None
    for line in (row.get("output_tail") or "").splitlines():
        if line.startswith(PROGRESS_MARKER):
            try:
                progress = _progress(json.loads(line[len(PROGRESS_MARKER) :])) or progress
            except ValueError:
                pass
        elif line.startswith(
            (
                "COLLEGIUM_TICKET_RESULT=",
                "COLLEGIUM_EPIC_RESULT=",
                "COLLEGIUM_INVESTIGATION_RESULT=",
                "COLLEGIUM_WORKING_PREFLIGHT=",
                "COLLEGIUM_EPIC_PREFLIGHT=",
                "COLLEGIUM_INVESTIGATION_PREFLIGHT=",
            )
        ):
            record["result"] = json.loads(line.split("=", 1)[1])
    if progress:
        record["progress"] = progress
    if row["status"] == "failed":
        record["error"] = row.get("error")
    save(path, record)
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=[
            "start",
            "prepare",
            "preview",
            "projection-preview",
            "projection-apply",
            "projection-reconcile",
            "status",
            "pause",
            "resume",
            "refresh-base",
            "preview-final-target",
            "refresh-final-target",
            "cancel",
            "drain",
            "observe",
            "overview",
            "preflight",
            "mcp-preflight",
            "evidence",
            "decision-preview",
            "approve-decision",
            "handoff",
            "final-pr",
            "export-preview",
            "export-jira",
            "reconcile-jira",
            "review-findings",
        ],
    )
    parser.add_argument("--lane", choices=["ticket", "epic", "investigate"])
    parser.add_argument("--input", type=Path)
    parser.add_argument("--jira")
    parser.add_argument(
        "--profile",
        choices=[
            "working",
            "epic-integration",
            "epic-execution",
            "epic-native",
            "epic-template",
            "service-quality",
            "working-quality",
            "working-artifacts",
        ],
    )
    parser.add_argument("--run-id")
    parser.add_argument("--source-id")
    parser.add_argument("--config", type=Path, help="Pinned installed DEV delivery settings")
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Print a compact view-only summary; the receipt keeps the full record",
    )
    parser.add_argument("--wait", type=int, choices=range(0, 46), default=0, metavar="0..45")
    args = parser.parse_args(argv)
    http = local_platform(server=DEV_SERVER, timeout=45)
    if args.command != "observe":
        if not args.lane and args.command != "overview":
            parser.error("--lane is required")
        if args.command == "overview" and (args.config or args.lane):
            parser.error("overview uses its installed project sources without lane/config")
        lane = args.lane or "ticket"
        payload = json.loads(args.input.read_text()) if args.input else None
        event = event_for(
            args.command,
            lane,
            payload=payload,
            root=args.run_id,
            jira=args.jira,
            profile=args.profile,
            source_id=args.source_id,
        )
        if args.config:
            from .config import load_config

            record = submit(http, args.receipt, lane, event, config=load_config(args.config))
        else:
            record = submit(http, args.receipt, lane, event)
    else:
        record = observe(http, args.receipt)
    end = time.monotonic() + args.wait
    while args.wait and record["status"] in {"queued", "running", "waiting"}:
        record = observe(http, args.receipt)
        if time.monotonic() >= end:
            break
        if record["status"] in {"queued", "running", "waiting"}:
            time.sleep(2)
    print(json.dumps(summarize(record) if args.summary else record))
    return (
        1
        if (
            record["status"] in {"failed", "cancelled"}
            or record.get("output_cut")
            or record.get("result", {}).get("valid") is False
            or (record["status"] == "succeeded" and "result" not in record)
        )
        else 0
    )


if __name__ == "__main__":
    raise SystemExit(main())

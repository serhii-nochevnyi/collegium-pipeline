import hmac
import json
import time
from pathlib import Path
from uuid import UUID

from .credentials import DEV_SERVER
from .decision_handoff import person_run
from .domain import PolicyError, digest
from .recovery import Checkpoints, mac
from .ticket_cloud import status
from .transport import RemoteError

TERMINAL = {"ready_for_acceptance", "blocked", "failed", "cancelled", "drained"}


class ControlSnapshotRequired(PolicyError):
    pass


def workers(journal, root):
    result = []
    for row in journal.connection.execute(
        "SELECT id FROM runs WHERE source_id LIKE ?", (root + ":%",)
    ).fetchall():
        events = journal.events(row[0])
        requests = [e["data"]["request"] for e in events if e["kind"] == "dispatch_request"]
        for e in events:
            if e["kind"] == "launched":
                result.append(
                    {
                        **e["data"],
                        "job": row[0],
                        "pending": bool(journal.get(row[0])["pending_intent"]),
                        **{k: requests[0]["binding"][k] for k in ("agent_id", "project_id")},
                    }
                )
    return result


class Channel(Checkpoints):
    def __init__(self, binding, config, http, key, identity):
        super().__init__({"recovery_store": binding}, http, key)
        self.project = config["project_id"]
        self.source_config = {
            "project_id": self.project,
            "recovery_store": {"owner": binding["owner"]},
        }
        self.identity = identity
        if config["server"] != DEV_SERVER or identity["automation_id"] != binding["owner"]:
            raise PolicyError("Control channel belongs to another DEV owner")

    def scope(self):
        if self.checked:
            return
        a, _ = self.http.request("GET", self.path)
        c, _ = self.http.request("GET", self.path + "/code")
        t = a["target"]
        if (
            a["project_id"] != self.project
            or a["status"] != "paused"
            or t.get("kind") != "script"
            or t.get("command") != "python3 control/entry.py"
            or t.get("secrets") != ["project/PIPELINE_CONTROL_KEY"]
            or any(t.get(k) for k in ("repositories", "mcp_servers", "variables"))
            or digest(c["current"]["files"]) != self.binding["files_digest"]
        ):
            raise PolicyError("Independent control script scope/code differs")
        self.checked = True

    def exchange(self, journal, root):
        snapshotter = getattr(self, "snapshotter", None)
        snapshot = (
            snapshotter()
            if snapshotter
            else {
                **status(journal, root, self.config_for_status),
                "workers": workers(journal, root),
            }
        )
        reply = self.call(
            "publish", run_id=root, native_run=self.identity["run_id"], snapshot=snapshot
        )
        mode = reply.get("mode")
        if mode and not reply.get("request_identity"):
            raise PolicyError("Control request lacks native identity; reissue it")
        if mode and reply.get("request_identity"):
            from .aggregate_recovery import _shutdown_request, original_shutdown_binding
            from .shutdown import record_request

            source = reply.get("request_source_identity")
            if not source:
                raise PolicyError("Control request lacks original publisher identity; reissue it")
            event = {"action": "delivery-control", "operation": mode, "run_id": root}
            binding = original_shutdown_binding(
                self.source_config,
                self.http,
                source,
                reply["request_identity"],
                event,
                self.binding["automation_id"],
            )
            document = {
                "root": root,
                "mode": mode,
                "identity": reply["request_identity"],
                "event": event,
                "binding": binding,
                "source_identity": source,
            }
            if not _shutdown_request(self.source_config, self.http, document, root):
                raise PolicyError("Control request lacks its original native binding; reissue it")
            record_request(
                journal,
                root,
                mode,
                reply["request_identity"],
                event,
                binding=binding,
                source_identity=source,
            )
        return mode


def channel(path, config, http, key, identity):
    if not path.exists():
        return None
    value = Channel(json.loads(path.read_text()), config, http, key, identity)
    value.config_for_status = config
    return value


def handle(event, directory, scope, key, http, identity):
    root = event.get("run_id", "")
    if str(UUID(root)) != root:
        raise PolicyError("Control needs an exact task root")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / (root + ".json")
    record = json.loads(path.read_text()) if path.exists() else None
    internal = event.get("action") in {"publish", "fault"}
    owner = scope["owner"]
    if internal:
        signed = dict(event)
        signature = signed.pop("mac", "")
        if (
            not hmac.compare_digest(mac(signed, key), str(signature))
            or signed.get("owner") != owner
            or signed.get("namespace") != "delivery"
            or set(signed)
            != (
                {"action", "owner", "namespace", "request_id", "run_id", "native_run"}
                | ({"snapshot"} if event["action"] == "publish" else {"point"})
            )
        ):
            raise PolicyError("Control publication authentication refused")
        native, _ = http.request(
            "GET", "/api/automations/" + owner + "/runs/" + event["native_run"]
        )
        attempts = native.get("attempts", [])
        data = native.get("item", {}).get("event", {}).get("data", {})
        refresh = (
            data.get("action") == "epic"
            and data.get("profile") == "epic-template"
            and data.get("operation") == "refresh-final-target"
            and data.get("run_id") == root
            and set(data)
            == {
                "action",
                "operation",
                "profile",
                "run_id",
                "hold_digest",
                "source_head",
                "target_head",
            }
        )
        if refresh:
            from .epic_integration_contract import sha

            sha(data["hold_digest"], 64)
            sha(data["source_head"])
            sha(data["target_head"])
        if (
            len(attempts) not in {1, 2}
            or data.get("action") not in {"ticket", "mcp-pilot", "epic"}
            or not (
                refresh
                or data.get("operation") in {"start", "start-jira", "review-findings"}
                or data.get("action") == "epic"
                and data.get("profile") in {"epic-execution", "epic-native", "epic-template"}
                and data.get("operation") == "resume"
                or data.get("action") == "mcp-pilot"
                and data.get("operation")
                in {
                    "resume",
                    "recover-candidate",
                    "replan",
                    "recover-input",
                    "recover-checked-export",
                }
            )
        ):
            raise PolicyError("Control publication requires a manual start")
        person_run(
            http,
            {"automation_id": owner, "run_id": native["id"], "attempt_id": attempts[-1]["id"]},
            data,
            recoverable=True,
        )
        if record and record["native_run"] != native["id"]:
            previous, _ = http.request(
                "GET", "/api/automations/" + owner + "/runs/" + record["native_run"]
            )
            if previous["status"] in {"running", "queued", "waiting"}:
                raise PolicyError("Another native writer still owns this root")
        if event["action"] == "fault":
            from .automatic_service import allowed

            if (
                not record
                or not allowed(data, scope)
                or event.get("point") not in {"worker", "commit", "pr"}
            ):
                raise PolicyError("Only the pinned recovery service can inject a controller loss")
            faults = record.setdefault("faults", {})
            first = event["point"] not in faults
            if first:
                faults[event["point"]] = {"native_run": native["id"], "at": time.time()}
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(record, sort_keys=True))
            temporary.replace(path)
            return {k: event[k] for k in ("owner", "namespace", "request_id")} | {"first": first}
        snap = event["snapshot"]
        if snap.get("run_id") != root or len(json.dumps(snap).encode()) > 24000:
            raise PolicyError("Control snapshot identity or size differs")
        record = {
            **(record or {}),
            "native_run": native["id"],
            "source_identity": {
                "automation_id": owner,
                "run_id": native["id"],
                "attempt_id": attempts[-1]["id"],
            },
            "snapshot": snap,
            "updated_at": time.time(),
        }
    else:
        if (
            set(event) != {"action", "operation", "run_id"}
            or event.get("action") != "delivery-control"
            or event.get("operation") not in {"status", "cancel", "drain"}
        ):
            raise PolicyError("Unknown independent control command")
        person_run(http, identity, event)
        if not record:
            raise PolicyError(
                "No long-start snapshot for this root; use the legacy idle controller"
            )
        mode = event["operation"]
        resource_pending = (record["snapshot"].get("resources") or {}).get("state") in {
            "held",
            "denied",
        }
        reissue = mode == record.get("mode") and (
            not record.get("request_identity") or not record.get("request_source_identity")
        )
        if mode != "status" and (
            record["snapshot"]["state"] not in TERMINAL or resource_pending or reissue
        ):
            chosen = "cancel" if mode == "cancel" or record.get("mode") == "cancel" else "drain"
            if (
                chosen != record.get("mode")
                or mode == chosen
                and (
                    record.get("request_identity") != identity
                    or not record.get("request_source_identity")
                )
            ):
                from .aggregate_recovery import original_shutdown_binding

                try:
                    original_shutdown_binding(
                        {**scope, "recovery_store": {"owner": owner}},
                        http,
                        record.get("source_identity"),
                        identity,
                        event,
                        identity["automation_id"],
                    )
                except (PolicyError, RemoteError) as error:
                    if isinstance(error, RemoteError) and error.status != 404:
                        raise
                    raise ControlSnapshotRequired(
                        "Publish the current controller snapshot, then reissue the control request"
                    ) from error
                record.update(
                    mode=chosen,
                    requested_at=time.time(),
                    request_run=identity["run_id"],
                    request_identity=dict(identity),
                    request_source_identity=record.get("source_identity"),
                )
    encoded = json.dumps(record, sort_keys=True)
    if (
        sum(p.stat().st_size for p in directory.glob("*.json") if p != path) + len(encoded.encode())
        > 4_000_000
    ):
        raise PolicyError("Independent control snapshot storage limit reached")
    temporary = path.with_suffix(".tmp")
    temporary.write_text(encoded)
    temporary.replace(path)
    if internal:
        return {k: event[k] for k in ("owner", "namespace", "request_id")} | {
            "mode": record.get("mode"),
            **(
                {
                    "request_identity": record["request_identity"],
                    **(
                        {"request_source_identity": record["request_source_identity"]}
                        if record.get("request_source_identity")
                        else {}
                    ),
                }
                if record.get("request_identity")
                else {}
            ),
        }
    result = dict(record["snapshot"])
    live = []
    for worker in result.get("workers", []):
        turn, _ = http.request(
            "GET", "/session/" + worker["session_id"] + "/turns/" + worker["turn_id"]
        )
        session, _ = http.request("GET", "/session/" + worker["session_id"])
        if (
            turn.get("session_id") != worker["session_id"]
            or turn.get("id") != worker["turn_id"]
            or session.get("agent_id") != worker["agent_id"]
            or session.get("project_id") != scope["project_id"]
        ):
            raise PolicyError("Control worker observation differs")
        live.append(
            {**worker, "turn_status": turn["status"], "finished_at": turn.get("finished_at")}
        )
    native, _ = http.request("GET", "/api/automations/" + owner + "/runs/" + record["native_run"])
    return {
        **result,
        "workers": live,
        "native_run": record["native_run"],
        "native_status": native["status"],
        "snapshot_at": record["updated_at"],
        "snapshot_age_seconds": max(0, time.time() - record["updated_at"]),
        "requested_mode": record.get("mode"),
        "request_run": record.get("request_run"),
        "request_applied": bool(
            result.get("shutdown") and result["shutdown"]["mode"] == record.get("mode")
        ),
        "control_automation": identity["automation_id"],
    }


def serve(event, root, environ, hooks, http=None):
    from .transport import JsonHttp

    scope = json.loads((root / "settings.json").read_text())
    if scope["server"] != DEV_SERVER:
        raise PolicyError("Independent controls are DEV only")
    key = environ["PIPELINE_CONTROL_KEY"]
    http = http or JsonHttp(scope["server"], {"X-Api-Key": key})
    if event == {"action": "delivery-control", "operation": "overview"} and isinstance(
        http, JsonHttp
    ):
        http.timeout = 3
    identity = hooks["cloud_identity"](environ)
    a, _ = http.request("GET", "/api/automations/" + identity["automation_id"])
    parent, _ = http.request("GET", "/api/automations/" + scope["owner"])
    if (
        a["status"] != "paused"
        or parent["status"] != "paused"
        or a["project_id"] != scope["project_id"]
        or parent["project_id"] != scope["project_id"]
    ):
        raise PolicyError("Control and owner must remain paused in the same DEV project")
    if event == {"action": "delivery-control", "operation": "overview"}:
        person_run(http, identity, event)
        result = hooks["overview"](scope, http)
    else:
        result = handle(
            event, Path(environ["ARANARIUM_STATE_DIR"]) / "controls", scope, key, http, identity
        )
    print(
        json.dumps({**result, "mac": mac(result, key)})
        if event.get("action") in {"publish", "fault"}
        else "COLLEGIUM_TICKET_RESULT=" + json.dumps(result),
        flush=True,
    )

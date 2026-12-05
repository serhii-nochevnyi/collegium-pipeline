"""One serialized native command preparation. Results are not native grants."""

import json
import re

from . import acks, commands, native_execution, origin, outbox, state_file
from .ledger import Denied, digest, encoded


def operator_stop(http, execution):
    writer = execution["writer"]
    path = "/api/automations/" + writer["automation_id"] + "/runs/" + writer["run_id"]
    run, _ = http.request("GET", path)
    actor = run.get("started_by") or {}
    if (
        run.get("id") != writer["run_id"]
        or run.get("automation_id") != writer["automation_id"]
        or actor.get("kind") != "person"
        or not isinstance(actor.get("id"), str)
        or not re.fullmatch(r"usr_[a-f0-9]{32}", actor["id"])
    ):
        raise Denied("authority_stop_requires_native_person")


def upgrade_exchange(directory, config, writer, event, http, key, plan):
    """Prepare only a same-policy authority producer transition, never a grant."""
    if event != {"action": "aggregate", "operation": "upgrade"}:
        raise Denied("authority_upgrade_event_differ")
    config, writer, plan = (json.loads(encoded(x)) for x in (config, writer, plan))
    execution = native_execution.current(http, config, writer, event)
    operator_stop(http, execution)
    owner = {k: writer[k] for k in ("project_id", "automation_id")}
    previous = state_file.load(directory, config["policy"], owner, key)
    baseline = native_execution.upgrade_base(http, execution, previous, config["policy"], key, plan)
    command = {"operation": "status", "arguments": {}, "origin": writer}
    following = state_file.prepare(previous, config["policy"], owner, writer, key, command)
    before = state_file.decode(previous, config["policy"], owner, key)
    after = state_file.decode(following, config["policy"], owner, key)
    if (
        json.loads(before["checkpoint"])["body"]["snapshot"]
        != json.loads(after["checkpoint"])["body"]["snapshot"]
        or before["registry"] != after["registry"]
        or before["responses"] != after["responses"]
    ):
        raise Denied("authority_upgrade_changed_obligations")
    native_execution.unchanged(
        baseline,
        native_execution.upgrade_base(http, execution, previous, config["policy"], key, plan),
    )
    native_execution.unchanged(execution, native_execution.current(http, config, writer, event))
    state_file.write(directory, following, config["policy"], owner, key)
    return {
        "state": "prepared",
        "upgrade": baseline["upgrade"],
        "capture_digest": digest(plan),
        "file_sha256": state_file.sha(following),
        "producer": writer,
        "requires_native_commit": True,
        "native_grant": False,
    }


def _refusal(previous, config, owner, writer, key, request, denied, http, read_snapshot, binding):
    """Only a verified still-unobserved source hold may occupy a denial slot."""
    if request is not None:
        try:
            scope = origin.authorize(
                request["command"],
                config["policy"],
                config["sources"],
                http,
                read_snapshot,
                binding,
                request=request,
                denial_only=True,
            )
            if scope.get("denial_only") is not True:
                raise Denied("authority_denial_scope_differ")
            following = state_file.prepare(
                previous,
                config["policy"],
                owner,
                writer,
                key,
                request["command"],
                request=request,
                denial_code=denied,
            )
            return following, scope
        except (Denied, RuntimeError, OSError):
            pass
    command = {"operation": "status", "arguments": {}, "origin": writer}
    return state_file.prepare(previous, config["policy"], owner, writer, key, command), None


def exchange(directory, config, writer, event, http, key, read_snapshot):
    config, writer, event = (json.loads(encoded(x)) for x in (config, writer, event))
    execution = native_execution.current(http, config, writer, event)
    owner = {k: writer[k] for k in ("project_id", "automation_id")}
    previous = state_file.load(directory, config["policy"], owner, key)
    baseline = native_execution.loaded_base(http, execution, previous, config["policy"], key)
    denied = None
    authorization = None
    request = None
    ack = None
    verified_acks = []
    refusal_scope = None
    try:
        if event == {"action": "aggregate", "operation": "stop"}:
            operator_stop(http, execution)
            command = {"operation": "stop", "arguments": {}, "origin": writer}
        elif (
            isinstance(event, dict)
            and set(event) == {"action", "operation", "ack"}
            and event["action"] == "aggregate"
            and event["operation"] == "ack"
        ):
            ack = acks.checked(event["ack"])
            try:
                authorization = origin.authorize_ack(
                    ack,
                    config["policy"],
                    config["sources"],
                    http,
                    read_snapshot,
                    execution["binding"],
                )
            except (RuntimeError, OSError) as error:
                raise Denied("source_evidence_unavailable") from error
            verified_acks = [acks.removal(ack)]
            command = {"operation": "status", "arguments": {}, "origin": writer}
        elif (
            isinstance(event, dict)
            and set(event) == {"action", "operation", "request"}
            and event["action"] == "aggregate"
            and event["operation"] == "command"
        ):
            request = outbox.request_checked(event["request"])
            command = commands.command_checked(request["command"])
            try:
                authorization = origin.authorize(
                    command,
                    config["policy"],
                    config["sources"],
                    http,
                    read_snapshot,
                    execution["binding"],
                    request=request,
                )
                if authorization.get("denial_only"):
                    raise Denied("authority_denial_scope_not_grant")
            except (RuntimeError, OSError) as error:
                raise Denied("source_evidence_unavailable") from error
        else:
            raise Denied("authority_event_schema_differ")
        following = state_file.prepare(
            previous,
            config["policy"],
            owner,
            writer,
            key,
            command,
            request=request,
            verified_acks=verified_acks,
        )
    except Denied as error:
        text = str(error)
        denied = text if re.fullmatch(r"[a-z_]{1,100}", text) else "authority_request_denied"
        following, refusal_scope = _refusal(
            previous,
            config,
            owner,
            writer,
            key,
            request,
            denied,
            http,
            read_snapshot,
            execution["binding"],
        )
    native_execution.unchanged(
        baseline, native_execution.loaded_base(http, execution, previous, config["policy"], key)
    )
    if authorization and authorization.get("requires_current_source_head") and not denied:
        try:
            origin.fence(authorization, config["policy"], config["sources"], http, read_snapshot)
        except (Denied, RuntimeError, OSError) as error:
            text = str(error)
            denied = (
                text
                if isinstance(error, Denied) and re.fullmatch(r"[a-z_]{1,100}", text)
                else "source_evidence_unavailable"
            )
            following, refusal_scope = _refusal(
                previous,
                config,
                owner,
                writer,
                key,
                request,
                denied,
                http,
                read_snapshot,
                execution["binding"],
            )
    if refusal_scope is not None:
        try:
            latest = origin.authorize(
                request["command"],
                config["policy"],
                config["sources"],
                http,
                read_snapshot,
                execution["binding"],
                request=request,
                denial_only=True,
            )
            if latest.get("denial_only") is not True or any(
                latest[k] != refusal_scope[k]
                for k in ("root", "request_digest", "policy_digest", "command", "authority_binding")
            ):
                raise Denied("authority_denial_scope_changed")
        except (Denied, RuntimeError, OSError):
            refusal_scope = None
            command = {"operation": "status", "arguments": {}, "origin": writer}
            following = state_file.prepare(previous, config["policy"], owner, writer, key, command)
    native_execution.unchanged(execution, native_execution.current(http, config, writer, event))
    state_file.write(directory, following, config["policy"], owner, key)
    result = state_file.decode(following, config["policy"], owner, key)
    body = commands.receipt_checked(
        result["receipt"], result["checkpoint"], config["policy"], writer, key, result["command"]
    )
    response = next(
        (
            r
            for r in result["responses"]
            if request is not None
            and r["request"] == request
            and (
                not denied
                or refusal_scope is not None
                and json.loads(r["receipt"])["body"]["result"]["status"] == "denied"
            )
        ),
        None,
    )
    command_result = (
        json.loads(response["receipt"])["body"]["result"] if response else body["result"]
    )
    if command_result["status"] == "denied":
        denied = command_result["code"]
    return {
        "state": "denied" if denied else "prepared",
        "denial": denied,
        "event_digest": digest(event),
        "file_sha256": state_file.sha(following),
        "command_result": command_result,
        "response_id": response["request"]["id"] if response else None,
        "ack_id": ack["id"] if ack is not None and not denied else None,
        "producer": writer,
        "native_grant": False,
        "requires_successful_native_commit": True,
    }

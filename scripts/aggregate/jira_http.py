"""One-use semantic Jira write at the reviewed native lap_mcp HTTP boundary."""

import hashlib
import importlib
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from collegium_pipeline.config import config_digest

from . import bindings, consumption, jira_plan, native_reply, origin
from .ledger import Denied, digest, encoded
from .transport import JsonHttp

SDK_SHA256 = "f7edf1f12fbb95c5da391d91166542445a44b93f1dab65d5fcbd63928a7a19d4"
TOOLS = {
    "jira_export_create": "createJiraIssue",
    "jira_export_link": "createJiraIssueLink",
    "jira_projection_transition": "transitionJiraIssue",
}


MCP_NAME = "atlassian-rovo"
MCP_TOOLS = sorted(["getJiraIssue", "searchJiraIssuesUsingJql", "executeWrite"])


def current_mcp(context, access=None):
    access = context.flow.access if access is None else access
    writer = context.client.writer
    path = "/api/automations/" + writer["automation_id"]
    code = origin.current_source(access, path, context.source_pin, writer)
    row, _ = access.request("GET", path)
    if origin.binding_digest(row, {"current": code}) != context.source_pin["approved_digest"]:
        raise Denied("jira_mcp_source_changed")
    entries = row.get("target", {}).get("mcp_servers", [])
    if not isinstance(entries, list):
        raise Denied("jira_mcp_native_reference_missing")
    matches = [
        entry for entry in entries if isinstance(entry, dict) and entry.get("name") == MCP_NAME
    ]
    if len(matches) != 1:
        raise Denied("jira_mcp_native_reference_missing")
    entry = matches[0]
    tools = entry.get("tools")
    if (
        entry.get("level") != "project"
        or not isinstance(entry.get("connection"), str)
        or not re.fullmatch(r"mcpc_[a-f0-9]{32}", entry["connection"])
        or not isinstance(tools, list)
        or any(not isinstance(tool, str) for tool in tools)
        or sorted(tools) != MCP_TOOLS
    ):
        raise Denied("jira_mcp_native_write_scope_differ")
    return {
        "schema_version": "jira-source-mcp/v1",
        "project_id": writer["project_id"],
        "automation_id": writer["automation_id"],
        "name": MCP_NAME,
        "level": "project",
        "connection": entry["connection"],
        "tools": MCP_TOOLS.copy(),
    }


def check_mcp(context, export, operation, *, access=None):
    binding = export.record.get("metered_mcp")
    if (
        not isinstance(binding, dict)
        or operation["payload"].get("mcp_binding_digest") != digest(binding)
        or current_mcp(context, access) != binding
    ):
        raise Denied("jira_mcp_original_reference_differ")


def require_retirement(context):
    """Check registration before reserving a fresh Jira write."""
    from .controller import SOURCE_VARIABLE

    return bindings.preflight(
        context.config,
        {
            bindings.VARIABLE: encoded(context.client.binding).decode(),
            SOURCE_VARIABLE: encoded(context.source_pin).decode(),
        },
        context.http,
        require_write_retirement=True,
    )


def connection(context, operation, wanted, *, export=None, projection=None, sdk=None):
    from .controller import Controller

    if type(context) is not Controller:
        raise Denied("jira_http_requires_verified_controller")
    if (
        not isinstance(operation, dict)
        or not isinstance(wanted, str)
        or not re.fullmatch(r"[a-f0-9]{64}", wanted)
    ):
        raise Denied("jira_http_descriptor_differ")
    operation = json.loads(encoded(operation))
    payload = operation.get("payload")
    if (
        operation.get("kind") != "broker"
        or operation.get("operation") not in TOOLS
        or not isinstance(payload, dict)
        or set(payload)
        != {"connection", "arguments", "plan_digest", "policy_digest", "mcp_binding_digest"}
        or payload["connection"] != "atlassian-rovo"
        or any(
            not isinstance(payload.get(k), str) or not re.fullmatch(r"[a-f0-9]{64}", payload[k])
            for k in ("plan_digest", "policy_digest", "mcp_binding_digest")
        )
        or not isinstance(payload["arguments"], dict)
        or set(payload["arguments"]) != {"cloudId", "name", "inputs"}
        or payload["arguments"]["name"] != TOOLS[operation["operation"]]
        or not isinstance(payload["arguments"]["cloudId"], str)
        or not payload["arguments"]["cloudId"]
        or not isinstance(payload["arguments"]["inputs"], dict)
        or len(encoded(operation)) > 128000
    ):
        raise Denied("jira_http_descriptor_differ")
    if projection is not None:
        from .jira_projection import Projection

        if (
            export is not None
            or type(projection) is not Projection
            or operation["operation"] != "jira_projection_transition"
        ):
            raise Denied("jira_http_projection_target_differ")
        export = projection

    def check_target():
        if projection is None:
            jira_plan.check(context, export, operation)
        else:
            projection.check(context, operation)

    check_target()
    check_mcp(context, export, operation)
    sdk = importlib.import_module("lap_mcp") if sdk is None else sdk
    if hashlib.sha256(Path(sdk.__file__).read_bytes()).hexdigest() != SDK_SHA256:
        raise Denied("jira_http_sdk_source_not_reviewed")
    client, journal = context.client, context.client.journal
    root = operation["run_id"]
    writer = client.writer
    if any(
        os.environ.get("LAP_" + key.upper()) != writer[key]
        for key in ("automation_id", "run_id", "attempt_id")
    ) or not os.environ.get("LAP_ATTEMPT_KEY"):
        raise Denied("jira_http_requires_native_attempt_key")
    endpoint = sdk.Connection(payload["connection"])._endpoint()
    url, key = endpoint
    if (
        url.scheme != "https"
        or url.hostname != "agentic-platform.infrateam-dev.xyz"
        or url.port not in (None, 443)
        or url.username
        or url.password
        or url.query
        or url.fragment
        or url.path != "/atlassian-rovo/mcp"
    ):
        raise Denied("jira_http_endpoint_leaves_dev")
    scope = getattr(journal, "aggregate_broker_scope", None)

    def scoped():
        check_target()
        if (
            not isinstance(scope, dict)
            or scope.get("context") is not context
            or getattr(journal, "aggregate_broker_scope", None) is not scope
            or scope.get("operation") != operation
            or scope.get("wanted") != wanted
            or journal.get(root)["config_digest"] != config_digest(context.config)
            or context.config.get("project_id") != writer["project_id"]
        ):
            raise Denied("jira_http_requires_exact_write_scope")

    scoped()
    identity = consumption._broker_identity(operation)

    class Guarded(sdk.Connection):
        def _endpoint(self):
            return endpoint

        def _http(self, verb, body, timeout):
            scoped()
            if verb != "POST" or not isinstance(body, bytes) or not 0 < timeout <= 120:
                raise Denied("jira_http_uncovered_transport")
            wire = json.loads(body)
            if not isinstance(wire, dict) or wire.get("jsonrpc") != "2.0":
                raise Denied("jira_http_rpc_envelope_differ")
            if wire.get("method") == "initialize":
                if (
                    set(wire) != {"jsonrpc", "id", "method", "params"}
                    or type(wire.get("id")) is not int
                    or wire["id"] <= 0
                    or wire.get("params")
                    != {
                        "protocolVersion": sdk.PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "lap_mcp", "version": "1"},
                    }
                ):
                    raise Denied("jira_http_initialization_differ")
            elif wire.get("method") == "notifications/initialized":
                if set(wire) != {"jsonrpc", "method"}:
                    raise Denied("jira_http_notification_differ")
            else:
                if (
                    set(wire) != {"jsonrpc", "id", "method", "params"}
                    or wire["jsonrpc"] != "2.0"
                    or type(wire["id"]) is not int
                    or wire["id"] <= 0
                    or wire["method"] != "tools/call"
                    or wire["params"] != {"name": "executeWrite", "arguments": payload["arguments"]}
                ):
                    raise Denied("jira_http_actual_rpc_differ")
                from .writes import guard as permanent_guard

                permanent_guard(journal, root, identity)
                if projection is not None:
                    projection.preflight()
                with journal.transaction():
                    if any(
                        e["kind"] == "jira_http_intent" and e["data"].get("identity") == identity
                        for e in journal.events(root)
                    ):
                        raise Denied("jira_http_original_submission_requires_reconciliation")
                    journal.record(
                        root,
                        "jira_http_intent",
                        {
                            "identity": identity,
                            "wire_digest": digest(wire),
                            "rpc_id": wire["id"],
                            "endpoint_digest": digest(url.geturl()),
                            "sdk_source_sha256": SDK_SHA256,
                            "source": writer,
                            "source_pin": context.source_pin,
                        },
                    )
                    intent_sequence = journal.events(root)[-1]["sequence"]
                access = JsonHttp(
                    context.flow.access.origin, context.flow.access.headers, timeout=30
                )
                try:
                    claimed = client.consume_permit(root, wanted, operation, access)
                    if claimed["claimed"] is not True:
                        raise Denied("jira_http_consumed_write_requires_reconciliation")
                    check_mcp(context, export, operation, access=access)
                    document, observed = consumption._observed(client, root, wanted)
                    action = document["request"]["command"]["arguments"]["identity"]
                    stored = json.loads(
                        journal.connection.execute(
                            "SELECT document FROM aggregate_permit_consumptions "
                            "WHERE kind='submit_write' AND identity=?",
                            (action,),
                        ).fetchone()[0]
                    )
                    native_reply.current_permit(
                        client.binding,
                        client.policy,
                        client.binding["authority"]["project_id"],
                        access,
                        document["request"],
                        observed["receipt"],
                        stored["native"]["native"]["version"],
                    )
                    with journal.transaction():
                        latest, _ = consumption._observed(client, root, wanted)
                        kind, action, events = consumption._scope(client, root, latest, operation)
                        consumption._first_attempt(
                            client, kind, action, events, operation, stored["attempt_sequence"]
                        )
                        scoped()
                    guard = getattr(journal, "aggregate_rpc_guard", None)
                    if guard is not None:
                        guard(root)
                except Exception:
                    journal.record(
                        root,
                        "jira_http_prepost_refused",
                        {
                            "identity": identity,
                            "descriptor_digest": digest(operation),
                            "intent_sequence": intent_sequence,
                            "wire_digest": digest(wire),
                            "endpoint": url.geturl(),
                            "sdk_source_sha256": SDK_SHA256,
                            "source": writer,
                            "source_pin": context.source_pin,
                        },
                    )
                    bindings.durable_tick(journal, root, client.native)
                    raise
                journal.record(
                    root,
                    "jira_http_submitted",
                    {
                        "identity": identity,
                        "wire_digest": digest(wire),
                    },
                )
            return super()._http(verb, encoded(wire), timeout)

        def _post(self, wire, want_id, timeout):
            reply = super()._post(wire, want_id, timeout)
            if wire.get("method") == "tools/call":
                original = [
                    e["data"]
                    for e in journal.events(root)
                    if e["kind"] == "jira_http_intent" and e["data"].get("identity") == identity
                ]
                if (
                    len(original) != 1
                    or original[0]["wire_digest"] != digest(wire)
                    or not isinstance(reply, dict)
                    or reply.get("id") != original[0]["rpc_id"]
                ):
                    raise Denied("jira_http_original_reply_differ")
                if len(encoded(reply)) > 128000:
                    raise Denied("jira_http_reply_exceeds_receipt_bound")
                journal.record(
                    root,
                    "jira_http_reply",
                    {
                        "identity": identity,
                        "wire_digest": digest(wire),
                        "response": reply,
                        "source": writer,
                    },
                )
                bindings.durable_tick(journal, root, client.native)
            return reply

    return Guarded(payload["connection"])


def reconcile_refusals(config, journal, http, root):
    """Verify only positive refusal identities, not unrelated later Jira replies."""
    from . import writes
    from .writes import identity

    history = journal.events(root)
    refused = {
        e["data"].get("identity") for e in history if e["kind"] == "jira_http_prepost_refused"
    }
    results = []
    for original in refused:
        if any(
            e["kind"] in {"jira_http_submitted", "jira_http_reply"}
            and e["data"].get("identity") == original
            for e in history
        ):
            raise Denied("jira_requires_positive_before_socket_refusal")
        operations = [
            e["data"]["operation"]
            for e in history
            if e["kind"] == "effect_attempt"
            and e["data"].get("operation", {}).get("kind") == "broker"
            and identity(root, e["data"]["operation"]) == original
        ]
        if len(operations) != 1:
            raise Denied("jira_refusal_original_operation_missing")
        operation = operations[0]
        retired = writes.retirement(journal.connection, root, original)
        if (
            journal.effect_not_started(operation)
            and retired
            and retired.get("root") == root
            and retired.get("identity") == original
            and retired.get("descriptor") == operation
            and retired.get("config_digest") == journal.get(root)["config_digest"]
        ):
            results.append({"key": operation["key"], "not_started": True})
        else:
            results.append(refusal(config, journal, http, operation, None, None))
    return results


def reconcile_refusal(config, journal, operation, http):
    """Recovery uses positive proof before requiring a success receipt or Jira read."""
    from .writes import identity

    original = identity(operation["run_id"], operation)
    if not any(
        e["kind"] == "jira_http_prepost_refused" and e["data"].get("identity") == original
        for e in journal.events(operation["run_id"])
    ):
        return None
    if http is None:
        raise Denied("jira_refusal_recovery_requires_explicit_platform_http")
    return refusal(config, journal, http, operation, None, None)


def _absence_acknowledged(context, operation):
    from . import writes

    journal, root = context.client.journal, operation["run_id"]
    original = writes.identity(root, operation)
    retired = writes.retirement(journal.connection, root, original)
    row = journal.connection.execute(
        "SELECT document FROM aggregate_admission_steps WHERE root=? AND key=?",
        (root, "write-settle:" + original),
    ).fetchone()
    settled = json.loads(row[0]) if row else None
    if retired and retired["descriptor"] == operation and settled:
        try:
            _, observed = consumption._observed(context.client, root, settled["request_digest"])
            command = observed["request"]["command"]
            if (
                command["operation"] == "settle_write"
                and command["arguments"]
                == {
                    "action": origin.budget_action(context.client.policy["epoch"], root, original),
                    "outcome": "absent",
                }
                and json.loads(observed["receipt"])["body"]["result"]["status"] == "prepared"
            ):
                return True
        except Denied:
            pass
    return False


def settle_refused(context, operation):
    """Public repeat settles a proven cutpoint, never resends its Jira operation."""
    from collegium_pipeline.domain import AdmissionHeld

    from . import writes

    journal, root = context.client.journal, operation["run_id"]
    original = writes.identity(root, operation)
    if not any(
        e["kind"] == "jira_http_prepost_refused" and e["data"].get("identity") == original
        for e in journal.events(root)
    ):
        return False
    if _absence_acknowledged(context, operation):
        return True
    state = writes.flush(context.flow, root)
    if _absence_acknowledged(context, operation):
        return True
    raise AdmissionHeld(state.get("reason", "jira_refusal_settlement_pending"))


def refusal(config, journal, http, operation, key, artifacts):
    """Positive reviewed-source pre-socket proof, never an HTTP/MCP error inference."""
    from . import native_state, writes
    from .controller import settings_checked

    root = operation["run_id"]
    original = writes.identity(root, operation)
    if operation["operation"] not in TOOLS or journal.get(root)["config_digest"] != config_digest(
        config
    ):
        raise Denied("jira_refusal_frozen_descriptor_differ")
    history = journal.events(root)
    intents = [
        e
        for e in history
        if e["kind"] == "jira_http_intent" and e["data"].get("identity") == original
    ]
    refused = [
        e
        for e in history
        if e["kind"] == "jira_http_prepost_refused" and e["data"].get("identity") == original
    ]
    if (
        len(intents) != 1
        or len(refused) != 1
        or any(
            e["kind"] in {"jira_http_submitted", "jira_http_reply"}
            and e["data"].get("identity") == original
            for e in history
        )
    ):
        raise Denied("jira_requires_positive_before_socket_refusal")
    intent, proof = intents[0], refused[0]
    data, fact = intent["data"], proof["data"]
    if not isinstance(fact.get("endpoint"), str) or len(fact["endpoint"]) > 512:
        raise Denied("jira_before_socket_endpoint_differ")
    try:
        endpoint = urlsplit(fact["endpoint"])
        port = endpoint.port
    except ValueError:
        raise Denied("jira_before_socket_endpoint_differ") from None
    if (
        endpoint.scheme != "https"
        or endpoint.hostname != "agentic-platform.infrateam-dev.xyz"
        or port not in (None, 443)
        or endpoint.username
        or endpoint.password
        or endpoint.query
        or endpoint.fragment
        or endpoint.path != "/atlassian-rovo/mcp"
    ):
        raise Denied("jira_before_socket_endpoint_differ")
    if (
        set(fact)
        != {
            "identity",
            "descriptor_digest",
            "intent_sequence",
            "wire_digest",
            "endpoint",
            "sdk_source_sha256",
            "source",
            "source_pin",
        }
        or type(fact["intent_sequence"]) is not int
        or fact["intent_sequence"] != intent["sequence"]
        or intent["sequence"] >= proof["sequence"]
        or fact["descriptor_digest"] != digest(operation)
        or fact["sdk_source_sha256"] != SDK_SHA256
        or data.get("sdk_source_sha256") != SDK_SHA256
        or type(data.get("rpc_id")) is not int
        or data["rpc_id"] <= 0
        or data.get("endpoint_digest") != digest(fact["endpoint"])
        or fact["source"] != data.get("source")
        or fact["source_pin"] != data.get("source_pin")
        or not isinstance(data.get("wire_digest"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", data["wire_digest"])
        or fact["wire_digest"] != data.get("wire_digest")
        or data["wire_digest"]
        != digest(
            {
                "jsonrpc": "2.0",
                "id": data["rpc_id"],
                "method": "tools/call",
                "params": {"name": "executeWrite", "arguments": operation["payload"]["arguments"]},
            }
        )
    ):
        raise Denied("jira_before_socket_proof_differ")
    pin, writer = fact["source_pin"], fact["source"]
    settings = settings_checked(config)
    if (
        not isinstance(pin, dict)
        or set(pin)
        != {"schema_version", "project_id", "automation_id", "approved_digest", "policy_digest"}
        or pin["schema_version"] != "aggregate-source-pin/v1"
        or pin["project_id"] != config["project_id"]
        or pin["automation_id"] != config["recovery_store"]["owner"]
        or pin["policy_digest"] != digest(settings["policy"])
        or not isinstance(writer, dict)
        or set(writer) != {"project_id", "automation_id", "run_id", "attempt_id"}
        or any(writer[k] != pin[k] for k in ("project_id", "automation_id"))
        or any(
            not native_state.identity(writer[k], prefix)
            for k, prefix in (
                ("project_id", "prj"),
                ("automation_id", "aut"),
                ("run_id", "run"),
                ("attempt_id", "att"),
            )
        )
    ):
        raise Denied("jira_before_socket_source_differ")
    source = {k: pin[k] for k in ("project_id", "automation_id", "approved_digest")}
    historical = bindings.has_client_history(journal.connection) and bindings.source_event_history(
        journal, http, settings["policy"], settings["authority_project"], pin, writer, root, proof
    )
    if not historical:
        native_state.owner_checked(http, source)
        origin.current_source(
            http, "/api/automations/" + writer["automation_id"], source, writer, allow_inactive=True
        )
    return {
        "key": operation["key"],
        "not_started": True,
        "evidence": {
            "kind": "source_jira_before_socket_refusal",
            "sequence": proof["sequence"],
            "intent_sequence": intent["sequence"],
            "wire_digest": data["wire_digest"],
            "sdk_source_sha256": SDK_SHA256,
            "approved_digest": pin["approved_digest"],
            "source": writer,
        },
    }

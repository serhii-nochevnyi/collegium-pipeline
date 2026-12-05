"""Read-only causal Jira response verification against the original consumed grant."""

import json
from types import SimpleNamespace

from collegium_pipeline.config import config_digest
from collegium_pipeline.jira_export import response_object

from . import bindings, consumption, jira_http, jira_plan, origin, writes
from .ledger import Denied, digest


def single(rows):
    if len(rows) != 1:
        raise Denied("jira_original_receipt_requires_reconciliation")
    return rows[0]


def verify(config, export, operation, *, http=None):
    from .controller import settings_checked

    settings = settings_checked(config)
    journal, root = export.engine.journal, export.root
    if journal.get(root)["config_digest"] != config_digest(config):
        raise Denied("jira_receipt_frozen_config_differ")
    if operation.get("operation") == "jira_projection_transition":
        from .jira_projection import Projection

        if type(export) is not Projection:
            raise Denied("jira_receipt_projection_target_differ")
        expected = export.operation()
    else:
        expected = jira_plan.operation(export, operation["key"])
    if expected != operation:
        raise Denied("jira_receipt_graph_differ")
    binding_identity = export.record.get("metered_mcp")
    if not isinstance(binding_identity, dict) or operation["payload"].get(
        "mcp_binding_digest"
    ) != digest(binding_identity):
        raise Denied("jira_receipt_mcp_binding_differ")
    original = writes.identity(root, operation)
    db = journal.connection
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"aggregate_client_binding", "aggregate_permit_consumptions"} <= tables:
        raise Denied("jira_receipt_has_no_consumed_permit")
    binding = json.loads(
        db.execute("SELECT document FROM aggregate_client_binding WHERE id=1").fetchone()[0]
    )
    if (
        binding["policy_digest"] != digest(settings["policy"])
        or binding["epoch"] != settings["policy"]["epoch"]
        or binding["authority"]["project_id"] != settings["authority_project"]
    ):
        raise Denied("jira_receipt_policy_binding_differ")
    action = origin.budget_action(binding["epoch"], root, original)
    row = db.execute(
        "SELECT document FROM aggregate_permit_consumptions "
        "WHERE kind='submit_write' AND identity=?",
        (action,),
    ).fetchone()
    if row is None:
        raise Denied("jira_receipt_has_no_consumed_permit")
    claim = json.loads(row[0])
    if any(binding_identity.get(k) != claim["source"][k] for k in ("project_id", "automation_id")):
        raise Denied("jira_receipt_mcp_source_differ")
    bound = claim["binding"]
    reader = SimpleNamespace(
        journal=journal, binding=binding, writer=claim["source"], policy=settings["policy"]
    )
    bindings.reader_history(reader, http)
    if (
        bound["root"] != root
        or bound["operation_digest"] != digest(operation)
        or bound["binding_digest"]
        != digest(bindings.binding_for_request(reader, root, bound["request_digest"]))
    ):
        raise Denied("jira_receipt_consumption_differ")
    request, receipt = consumption._observed(reader, root, bound["request_digest"])
    if (
        request["action_digest"] != original
        or receipt["request"]["command"]["operation"] != "submit_write"
        or receipt["request"]["command"]["arguments"] != {"identity": action}
    ):
        raise Denied("jira_receipt_original_request_differ")
    events = journal.events(root)
    intent = single(
        [
            e
            for e in events
            if e["kind"] == "jira_http_intent" and e["data"].get("identity") == original
        ]
    )
    reply = single(
        [
            e
            for e in events
            if e["kind"] == "jira_http_reply" and e["data"].get("identity") == original
        ]
    )
    consumed = single(
        [e for e in events if e["kind"] == "aggregate_permit_consumed" and e["data"] == claim]
    )
    attempted = single([e for e in events if e["sequence"] == claim["attempt_sequence"]])
    broker = single(
        [
            e
            for e in events
            if e["kind"] == "broker_intent" and e["data"].get("identity") == original
        ]
    )
    wire = {
        "jsonrpc": "2.0",
        "id": intent["data"]["rpc_id"],
        "method": "tools/call",
        "params": {"name": "executeWrite", "arguments": operation["payload"]["arguments"]},
    }
    response = reply["data"]["response"]
    if (
        not broker["sequence"]
        < attempted["sequence"]
        < intent["sequence"]
        < consumed["sequence"]
        < reply["sequence"]
        or broker["data"].get("key") != operation["key"]
        or broker["data"].get("operation") != operation["operation"]
        or attempted["kind"] != "effect_attempt"
        or attempted["data"].get("operation") != operation
        or intent["data"].get("sdk_source_sha256") != jira_http.SDK_SHA256
        or intent["data"].get("wire_digest") != digest(wire)
        or reply["data"].get("wire_digest") != digest(wire)
        or reply["data"].get("source") != claim["source"]
        or not isinstance(response, dict)
        or response.get("id") != wire["id"]
        or "error" in response
        or not isinstance(response.get("result"), dict)
        or response["result"].get("isError")
    ):
        raise Denied("jira_receipt_original_response_differ")
    result = response["result"]
    return response_object(
        "executeWrite",
        result["structuredContent"]
        if result.get("structuredContent") is not None
        else result.get("content", []),
    )

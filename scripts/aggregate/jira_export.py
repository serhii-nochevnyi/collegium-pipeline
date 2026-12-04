"""Opt-in metered Jira writer; unknown outcomes never replay or adopt markers."""

import json

from collegium_pipeline.domain import AdmissionHeld

from . import jira_http, jira_plan, jira_receipts, writes
from .ledger import Denied, encoded


def retired(export, operation):
    bucket, key = (
        ("issues", operation["key"].removeprefix("jira:create:"))
        if operation["operation"] == "jira_export_create"
        else ("links", operation["key"].removeprefix("jira:link:"))
    )
    reason = "jira_write_retired_before_socket"
    state = export.record[bucket][key]
    state.update(state="not_started", reason=reason)
    export.record["state"] = "not_started"
    export.save()
    raise AdmissionHeld(reason)


class Writer:
    def __init__(self, context, *, sdk=None):
        from .controller import Controller

        if type(context) is not Controller:
            raise Denied("jira_export_requires_verified_controller")
        self.context, self.sdk = context, sdk

    def write(self, export, key, *, start):
        context = self.context
        operation = jira_plan.operation(export, key)
        jira_plan.check(context, export, operation)
        journal, root = export.engine.journal, export.root
        original = writes.identity(root, operation)
        prior = [
            e
            for e in journal.events(root)
            if e["kind"] == "broker_intent" and e["data"].get("identity") == original
        ]
        if not prior:
            jira_http.require_retirement(context)
            wanted = context.prepare_broker(operation)
            with context.broker_scope(operation, wanted):
                journal.record(
                    root,
                    "broker_intent",
                    {"key": key, "identity": original, "operation": operation["operation"]},
                )
                start()
                export.save()
                journal.checkpoint(operation)
                conn = jira_http.connection(context, operation, wanted, export=export, sdk=self.sdk)
                try:
                    conn.call("executeWrite", **operation["payload"]["arguments"])
                finally:
                    conn.close()
        if not any(
            e["kind"] == "jira_http_reply" and e["data"].get("identity") == original
            for e in journal.events(root)
        ):
            if jira_http.settle_refused(context, operation):
                retired(export, operation)
            raise AdmissionHeld("jira_original_response_requires_reconciliation")
        return operation, jira_receipts.verify(context.config, export, operation)

    def done(self, export, operation, result):
        journal, root = export.engine.journal, export.root
        original = writes.identity(root, operation)
        previous = [
            e["data"]
            for e in journal.events(root)
            if e["kind"] == "broker_done" and e["data"].get("key") == operation["key"]
        ]
        fact = {
            "key": operation["key"],
            "identity": original,
            "operation": operation["operation"],
            "result": result,
        }
        if previous and previous != [fact]:
            raise Denied("jira_export_original_done_differ")
        if not previous:
            journal.record(root, "broker_done", fact)
        export.save()

    def create(self, export, spec, parent):
        state = export.record["issues"].get(spec["node"], {})
        key = "jira:create:" + spec["node"]
        operation = jira_plan.operation(export, key)
        original = writes.identity(export.root, operation)
        prior = any(
            e["kind"] == "broker_intent" and e["data"].get("identity") == original
            for e in export.engine.journal.events(export.root)
        )
        if not prior and (state or export.search(spec)):
            raise AdmissionHeld("jira_existing_issue_has_no_original_receipt")

        def start():
            export.record["issues"][spec["node"]] = {"state": "creating", "marker": spec["marker"]}

        operation, created = self.write(export, key, start=start)
        if (
            not isinstance(created.get("id"), (str, int))
            or not str(created["id"]).isdigit()
            or not isinstance(created.get("key"), str)
        ):
            raise Denied("jira_export_typed_create_reply_missing")
        found = {"id": str(created["id"]), "key": created["key"]}
        if export.verify(export.issue(found["key"]), spec, parent) != found:
            raise Denied("jira_export_readback_identity_differ")
        export.record["issues"][spec["node"]] = {
            **found,
            "marker": spec["marker"],
            "state": "verified",
        }
        self.done(export, operation, found)
        return found["key"]

    def link(self, export, spec):
        from .ledger import digest

        marker = digest(spec)
        source = export.record["issues"][spec["from"]]["key"]
        target = export.record["issues"][spec["to"]]["key"]
        operation = jira_plan.operation(export, "jira:link:" + marker)
        original = writes.identity(export.root, operation)
        prior = any(
            e["kind"] == "broker_intent" and e["data"].get("identity") == original
            for e in export.engine.journal.events(export.root)
        )
        if not prior and (marker in export.record["links"] or export.linked(source, target)):
            raise AdmissionHeld("jira_existing_link_has_no_original_receipt")

        def start():
            export.record["links"][marker] = {**spec, "state": "creating"}

        operation, _ = self.write(export, operation["key"], start=start)
        if not export.linked(source, target):
            raise AdmissionHeld("jira_original_link_readback_pending")
        export.record["links"][marker] = {**spec, "state": "verified"}
        self.done(export, operation, {"from": source, "to": target, "type": spec["type"]})

    def finish(self, export):
        result = writes.flush(self.context.flow, export.root)
        if result["state"] != "ready":
            raise AdmissionHeld(result.get("reason", "jira_write_settlement_pending"))


def run(export, context, *, sdk=None):
    policy = json.loads(encoded(export.policy))
    previous = export.record.get("metered_policy")
    if previous is not None and previous != policy:
        raise Denied("jira_export_original_policy_differ")
    binding = jira_http.current_mcp(context)
    if export.record.get("metered_mcp", binding) != binding:
        raise Denied("jira_export_original_mcp_reference_differ")
    export.record["metered_mcp"] = binding
    export.record["metered_policy"] = policy
    export.guard = Writer(context, sdk=sdk)
    export.save()
    # Settle an original positive refusal before traversing earlier successful
    # issues/links, whose present readback is irrelevant to that no-write proof.
    history = context.client.journal.events(export.root)
    refused = {
        e["data"].get("identity") for e in history if e["kind"] == "jira_http_prepost_refused"
    }
    for event in history:
        operation = event["data"].get("operation")
        if (
            event["kind"] == "effect_attempt"
            and isinstance(operation, dict)
            and operation.get("operation") in {"jira_export_create", "jira_export_link"}
            and writes.identity(export.root, operation) in refused
        ):
            jira_plan.check(context, export, operation)
            if jira_http.settle_refused(context, operation):
                retired(export, operation)
    return export.run()


def reconcile(config, journal, operation, *, connection=None, http=None):
    """Pure recovery: original journal receipt and read-only Jira observations only."""
    from collegium_pipeline.jira_export import Export

    from .ledger import digest

    root = operation["run_id"]
    refused = jira_http.reconcile_refusal(config, journal, operation, http)
    if refused is not None:
        return refused

    class View:
        def __init__(self):
            self.journal = journal

        def load(self, selected):
            if selected != root:
                raise Denied("jira_recovery_root_differ")
            row = journal.connection.execute(
                "SELECT document FROM epics WHERE run_id=?", (root,)
            ).fetchone()
            if row is None:
                raise Denied("jira_recovery_export_missing")
            return json.loads(row[0])

    view = View()
    record = view.load(root).get("jira_export", {})
    policy = record.get("metered_policy")
    if not isinstance(policy, dict) or digest(policy) != operation["payload"]["policy_digest"]:
        raise Denied("jira_recovery_policy_differ")
    # Check receipt before opening MCP; a visible marker cannot replace causality.
    export = Export(view, root, policy, None)
    created = jira_receipts.verify(config, export, operation)
    if connection is None:
        from lap_mcp import connection as native_connection

        connection = native_connection("atlassian-rovo")

    class Reads:
        def call(self, tool, **args):
            if tool != "getJiraIssue":
                raise Denied("jira_recovery_write_forbidden")
            return connection.call(tool, **args)

    export.connection = Reads()
    if operation["operation"] == "jira_export_create":
        node = operation["key"].removeprefix("jira:create:")
        spec = next(spec for spec in export.plan["issues"] if spec["node"] == node)
        parent = None if node == "epic" else record["issues"]["epic"]["key"]
        if not str(created.get("id", "")).isdigit() or not isinstance(created.get("key"), str):
            raise Denied("jira_recovery_typed_reply_missing")
        result = {"id": str(created["id"]), "key": created["key"]}
        if export.verify(export.issue(result["key"]), spec, parent) != result:
            raise Denied("jira_recovery_issue_identity_differ")
    elif operation["operation"] == "jira_export_link":
        spec = next(
            spec for spec in export.plan["links"] if operation["key"] == "jira:link:" + digest(spec)
        )
        source, target = record["issues"][spec["from"]]["key"], record["issues"][spec["to"]]["key"]
        if not export.linked(source, target):
            raise AdmissionHeld("jira_original_link_readback_pending")
        result = {"from": source, "to": target, "type": spec["type"]}
    else:
        raise Denied("jira_recovery_unknown_operation")
    return {"kind": "original_jira_export", "operation_digest": digest(operation), "result": result}

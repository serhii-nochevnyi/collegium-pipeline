"""One original Jira transition, causal observation and positive settlement."""

import json
from types import SimpleNamespace

from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import AdmissionHeld
from collegium_pipeline.jira_projection import policy_checked
from collegium_pipeline.jira_projection_apply import (
    completed,
    intents,
    issue_read,
    operation_checked,
    prepare,
    write_policy_checked,
)

from . import jira_http, jira_receipts, writes
from .ledger import Denied, digest, encoded


def documents(journal, root, key):
    return [
        e["data"]
        for e in journal.events(root)
        if e["kind"] == "jira_projection_metered"
        and e["data"].get("operation", {}).get("key") == key
    ]


class Projection:
    def __init__(self, config, journal, document, connection, *, verify_target=None):
        self.config, self.engine, self.connection = (
            config,
            SimpleNamespace(journal=journal),
            connection,
        )
        self.document = json.loads(encoded(document))
        self.root = self.document["operation"]["run_id"]
        self.record = {"metered_mcp": self.document["mcp"]}
        self.verify_target = verify_target

    def operation(self):
        doc, journal = self.document, self.engine.journal
        core = doc["operation"]
        task, plan = operation_checked(journal, core)
        policy, permission = (
            policy_checked(doc["policy"]),
            write_policy_checked(doc["write_policy"]),
        )
        mapped = policy["projects"].get(plan["issue"]["project_id"], {}).get(plan["state"], {})
        if (
            documents(journal, self.root, core["key"]) != [doc]
            or doc["config_digest"] != config_digest(self.config)
            or journal.get(self.root)["config_digest"] != doc["config_digest"]
            or not permission["enabled"]
            or task.source_id not in permission["issue_ids"]
            or policy["repository"] != task.repository
            or plan["policy_digest"] != digest(policy)
            or plan["cloud_id"] != policy["cloud_id"]
            or mapped.get("status_id") != plan["target_status_id"]
            or mapped.get("transition_id") != plan["transition"]["id"]
            or plan["expected"]["status_id"] not in mapped.get("from_status_ids", [])
        ):
            raise Denied("projection_original_plan_differ")
        return {
            "kind": "broker",
            "run_id": self.root,
            "key": "jira:projection:" + core["key"],
            "operation": "jira_projection_transition",
            "payload": {
                "connection": "atlassian-rovo",
                "plan_digest": digest(plan),
                "policy_digest": digest({"policy": policy, "write_policy": permission}),
                "mcp_binding_digest": digest(doc["mcp"]),
                "arguments": {
                    "cloudId": plan["cloud_id"],
                    "name": "transitionJiraIssue",
                    "inputs": {
                        "issueIdOrKey": task.source_id,
                        "transitionId": plan["transition"]["id"],
                        "historyMetadata": {
                            "type": "collegium-projection",
                            "extraData": {"collegium_action": core["key"], "run_id": self.root},
                        },
                    },
                },
            },
        }

    def current_run(self):
        row = self.engine.journal.connection.execute(
            "SELECT document FROM deliveries WHERE run_id=?", (self.root,)
        ).fetchone()
        if row is None:
            raise Denied("projection_delivery_missing")
        return {**json.loads(row[0]), "run_id": self.root}

    def check(self, context, operation):
        if (
            self.engine.journal is not context.client.journal
            or self.config != context.config
            or self.operation() != operation
        ):
            raise Denied("projection_actual_write_differ")
        current, plan = self.current_run(), self.document["operation"]["plan"]
        if any(current.get(k) != plan.get(k) for k in ("state", "head")):
            raise Denied("projection_delivery_revision_changed")

    def preflight(self):
        plan = self.document["operation"]["plan"]
        fresh = prepare(
            self.engine.journal,
            self.current_run(),
            self.document["policy"],
            self.document["write_policy"],
            digest(plan),
            self.connection,
            verify_target=self.verify_target,
        )
        if fresh != plan:
            raise Denied("projection_fresh_plan_changed")

    def observe(self, *, http=None):
        journal, core = self.engine.journal, self.document["operation"]
        operation, plan = self.operation(), core["plan"]
        original = writes.identity(self.root, operation)
        if not any(
            e["kind"] == "jira_http_reply" and e["data"].get("identity") == original
            for e in journal.events(self.root)
        ):
            return {
                "kind": "jira_projection",
                "action_id": core["key"],
                "plan_digest": digest(plan),
                "status": "reconciling",
                "reason": "projection_original_response_requires_reconciliation",
                "attribution": "unproven",
                "reconciliation_writes": 0,
            }
        jira_receipts.verify(self.config, self, operation, http=http)
        if self.connection is None:
            from lap_mcp import connection

            self.connection = connection("atlassian-rovo")
        issue = issue_read(self.connection, plan["cloud_id"], plan["issue"]["id"])
        fields = issue.get("fields", {})
        if fields.get("project", {}).get("id") != plan["issue"]["project_id"]:
            raise Denied("projection_readback_project_differ")
        observed = {
            "status_id": fields.get("status", {}).get("id"),
            "updated": fields.get("updated"),
        }
        if not isinstance(observed["updated"], str) or not observed["updated"]:
            raise Denied("projection_readback_update_missing")
        done = completed(journal, core)
        return {
            "kind": "jira_projection",
            "action_id": core["key"],
            "plan_digest": digest(plan),
            "observed": observed,
            "attribution": "original_response_and_readback",
            "reconciliation_writes": 0,
            "status": ("already_projected" if done else "projected")
            if observed["status_id"] == plan["target_status_id"]
            else ("conflict" if done else "reconciling"),
        }

    def execute(self, context, *, sdk=None):
        journal, root, core = self.engine.journal, self.root, self.document["operation"]
        operation = self.operation()
        original = writes.identity(root, operation)
        prior = [
            e
            for e in journal.events(root)
            if e["kind"] == "broker_intent" and e["data"].get("identity") == original
        ]
        attempted = False
        if not prior:
            jira_http.require_retirement(context)
            wanted = context.prepare_broker(operation)
            self.check(context, operation)
            self.preflight()
            with context.broker_scope(operation, wanted):
                journal.record(
                    root,
                    "broker_intent",
                    {
                        "key": operation["key"],
                        "identity": original,
                        "operation": operation["operation"],
                    },
                )
                journal.checkpoint(operation)
                conn = jira_http.connection(context, operation, wanted, projection=self, sdk=sdk)
                try:
                    conn.call("executeWrite", **operation["payload"]["arguments"])
                    attempted = True
                finally:
                    conn.close()
        if not any(
            e["kind"] == "jira_http_reply" and e["data"].get("identity") == original
            for e in journal.events(root)
        ):
            if jira_http.settle_refused(context, operation):
                return {
                    "kind": "jira_projection",
                    "action_id": core["key"],
                    "plan_digest": digest(core["plan"]),
                    "status": "not_started",
                    "not_started": True,
                    "reason": "jira_write_retired_before_socket",
                    "transition_dispatch_attempted": False,
                }
            raise AdmissionHeld("projection_original_response_requires_reconciliation")
        observed = self.observe(http=context.flow.access)
        if observed["status"] not in {"projected", "already_projected"}:
            return {**observed, "transition_dispatch_attempted": attempted}
        fact = {
            "key": operation["key"],
            "identity": original,
            "operation": operation["operation"],
            "result": {
                "issue_id": core["plan"]["issue"]["id"],
                "status_id": core["plan"]["target_status_id"],
                "transition_id": core["plan"]["transition"]["id"],
            },
        }
        done = [
            e["data"]
            for e in journal.events(root)
            if e["kind"] == "broker_done" and e["data"].get("key") == operation["key"]
        ]
        if done and done != [fact]:
            raise Denied("projection_original_done_differ")
        if not done:
            journal.record(root, "broker_done", fact)
            journal.checkpoint({"kind": "tick", "run_id": root})
        settled = writes.flush(context.flow, root)
        if settled["state"] != "ready":
            raise AdmissionHeld(settled.get("reason", "projection_settlement_pending"))
        if not completed(journal, core):
            journal.record(
                root,
                "jira_projection_done",
                {
                    "key": core["key"],
                    "observed": observed["observed"],
                    "attribution": "original_response_and_readback",
                },
            )
            journal.checkpoint({"kind": "tick", "run_id": root})
        return {**observed, "transition_dispatch_attempted": attempted}


def apply(
    context,
    run,
    policy,
    write_policy,
    requested_digest,
    connection,
    *,
    verify_target=None,
    sdk=None,
):
    journal, root = context.client.journal, run["run_id"]
    key = digest({"root": root, "plan_digest": requested_digest})
    saved = documents(journal, root, key)
    if len(saved) > 1:
        raise Denied("projection_original_document_ambiguous")
    if saved:
        doc = saved[0]
        if doc["policy"] != policy or doc["write_policy"] != write_policy:
            raise Denied("projection_original_policy_differ")
    else:
        if any(op["key"] == key for op in intents(journal, root)):
            raise Denied("projection_legacy_action_requires_migration")
        plan = prepare(
            journal,
            run,
            policy,
            write_policy,
            requested_digest,
            connection,
            verify_target=verify_target,
        )
        if plan["status"] == "already_at_target":
            return {
                "kind": "jira_projection",
                "status": "already_at_target",
                "plan_digest": requested_digest,
                "transition_dispatch_attempted": False,
            }
        core = {"kind": "jira_projection", "run_id": root, "key": key, "plan": plan}
        doc = {
            "operation": core,
            "policy": policy,
            "write_policy": write_policy,
            "mcp": jira_http.current_mcp(context),
            "config_digest": config_digest(context.config),
        }
        with journal.transaction():
            journal._event(root, "jira_projection_intent", {"operation": core})
            journal._event(root, "jira_projection_metered", doc)
        journal.checkpoint({"kind": "tick", "run_id": root})
    return Projection(
        context.config, journal, doc, connection, verify_target=verify_target
    ).execute(context, sdk=sdk)


def not_started(journal, operation):
    metered = [
        e["data"]
        for e in journal.events(operation["run_id"])
        if e["kind"] == "jira_projection_metered" and e["data"].get("operation") == operation
    ]
    if metered:
        if len(metered) != 1:
            raise Denied("Ambiguous metered Jira projection")
        key = "jira:projection:" + operation["key"]
        history = journal.events(operation["run_id"])
        if not any(e["kind"] == "broker_intent" and e["data"].get("key") == key for e in history):
            return True
        attempts = [
            e["data"]["operation"]
            for e in history
            if e["kind"] == "effect_attempt"
            and e["data"].get("operation", {}).get("kind") == "broker"
            and e["data"]["operation"].get("key") == key
        ]
        if len(attempts) != 1:
            return False
        semantic = attempts[0]
        return (
            semantic.get("run_id") == operation["run_id"]
            and semantic.get("operation") == "jira_projection_transition"
            and semantic.get("payload", {}).get("plan_digest") == digest(operation["plan"])
            and journal.effect_not_started(semantic)
        )
    raise Denied("Metered Jira projection document missing")


def reconcile(config, journal, operation, connection=None, *, http=None):
    if not isinstance(config, dict):
        raise Denied("projection_recovery_requires_frozen_config")
    key = (
        operation["key"].removeprefix("jira:projection:")
        if operation["kind"] == "broker"
        else operation["key"]
    )
    saved = documents(journal, operation["run_id"], key)
    if len(saved) != 1:
        raise Denied("projection_original_document_missing")
    target = Projection(config, journal, saved[0], connection)
    if operation not in (target.document["operation"], target.operation()):
        raise Denied("projection_recovery_operation_differ")
    refused = jira_http.reconcile_refusal(config, journal, target.operation(), http)
    if refused is not None and operation["kind"] == "jira_projection":
        return {
            "kind": "jira_projection",
            "action_id": operation["key"],
            "plan_digest": digest(operation["plan"]),
            "status": "not_started",
            "not_started": True,
            "evidence": refused["evidence"],
            "reconciliation_writes": 0,
        }
    return refused if refused is not None else target.observe(http=http)

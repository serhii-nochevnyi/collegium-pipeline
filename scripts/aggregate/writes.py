"""Bounded broker admission, observed effects and permanent positive-absence settlement."""

import json

from . import client_hold, consumption, origin, settlements
from .ledger import Denied, digest, encoded, root_id


def identity(root, operation):
    if (
        not isinstance(operation, dict)
        or set(operation) != {"kind", "run_id", "key", "operation", "payload"}
        or operation["kind"] != "broker"
        or operation["run_id"] != root
        or not root_id(root)
    ):
        raise Denied("write_descriptor_differ")
    return consumption._broker_identity(operation)


def documents(flow, root):
    db = flow.client.journal.connection
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_steps'"
    ).fetchone():
        return {}
    rows = db.execute(
        "SELECT key,document FROM aggregate_admission_steps WHERE root=?", (root,)
    ).fetchall()
    if len(rows) > 400:
        raise Denied("write_phase_scan_limit")
    return {key: json.loads(value) for key, value in rows}


def prepare(flow, root, operation):
    original = identity(root, operation)
    db = flow.client.journal.connection
    row = db.execute(
        "SELECT document FROM aggregate_admission_roots WHERE root=?", (root,)
    ).fetchone()
    if row is None:
        raise Denied("write_root_not_registered")
    plan = json.loads(row[0])
    if plan["binding"] != flow.client.binding or any(
        plan[k] != flow.client.journal.get(root)[k] for k in ("config_digest", "repository")
    ):
        raise Denied("write_root_policy_differ")
    action = origin.budget_action(flow.client.policy["epoch"], root, original)
    for key, command, bound in (
        ("reserve", flow._command("reserve", request=plan["reservation"]), None),
        (
            "write-prepare:" + original,
            flow._command("prepare_write", root=root, action=action),
            original,
        ),
        ("write-submit:" + original, flow._command("submit_write", identity=action), original),
    ):
        result = flow._step(root, key, command, action_digest=bound)
        if result["state"] != "ready":
            return result
    if result["result"]["value"] != {"status": 2, "may_submit": True, "must_reconcile": False}:
        return flow._held("existing_write_requires_reconciliation")
    return result


def flush(flow, root, *, exclude=None):
    """Settle one original positive write; no timeout/missing result proves absence."""
    phases = documents(flow, root)
    pending = client_hold.pending(flow.client.journal, root)
    matching = [
        key
        for key, value in phases.items()
        if pending and value["request_digest"] == pending["document"]["request_digest"]
    ]
    if pending and (len(matching) != 1 or not matching[0].startswith("write-settle:")):
        if len(matching) == 1 and (
            not matching[0].startswith("write-")
            or exclude is not None
            and matching[0] in {"write-prepare:" + exclude, "write-submit:" + exclude}
        ):
            return {"state": "ready", "native_grant": False}
        return flow._held("write_waits_for_original_root_command")
    prepared = {
        key.removeprefix("write-prepare:") for key in phases if key.startswith("write-prepare:")
    }
    for original in sorted(
        prepared, key=lambda value: (matching != ["write-settle:" + value], value)
    ):
        if original == exclude:
            continue
        submit = phases.get("write-submit:" + original)
        settled = phases.get("write-settle:" + original)
        if settled:
            try:
                _, receipt = consumption._observed(flow.client, root, settled["request_digest"])
                if json.loads(receipt["receipt"])["body"]["result"]["status"] == "prepared":
                    continue
            except Denied:
                pass
        if submit is None:
            return flow._held("prepared_write_requires_reconciliation")
        try:
            _, observed = consumption._observed(flow.client, root, submit["request_digest"])
        except Denied:
            return flow._held("write_original_submission_unresolved")
        expected = origin.budget_action(flow.client.policy["epoch"], root, original)
        if observed["request"]["command"]["arguments"] != {"identity": expected}:
            raise Denied("write_original_submission_differ")
        journal = flow.client.journal
        # Verify the same positive source facts the authority independently reads.
        done = [
            e
            for e in journal.events(root)
            if e["kind"] == "broker_done" and e["data"].get("identity") == original
        ]
        outcome = "settled"
        if not done:
            try:
                retire_write(flow, root, original)
            except (Denied, ValueError) as error:
                return flow._held(str(error))
            outcome = "absent"
        elif len(done) != 1:
            return flow._held("write_original_result_unresolved")
        if not settled:
            journal.record(root, "aggregate_write_settlement_ready", {"action_digest": original})
            before = journal.connection.execute("SELECT MAX(sequence) FROM events").fetchone()[0]
            settlements.write(
                journal.connection,
                flow._command("settle_write", action=expected, outcome=outcome),
                root,
                before,
            )
        result = flow._step(
            root,
            "write-settle:" + original,
            flow._command("settle_write", action=expected, outcome=outcome),
            action_digest=original,
        )
        return result if result["state"] != "ready" else flow._held("write_settled_next_tick")
    return {"state": "ready", "native_grant": False}


def retirement(connection, root, original):
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_write_retirements'"
    ).fetchone():
        return None
    row = connection.execute(
        "SELECT document FROM aggregate_write_retirements WHERE root=? AND identity=?",
        (root, original),
    ).fetchone()
    return json.loads(row[0]) if row else None


def guard(journal, root, original):
    if retirement(journal.connection, root, original) is not None:
        raise Denied("aggregate_write_permanently_retired")


def permanent_checked(connection, root, original, proof, before, source):
    document = retirement(connection, root, original)
    if document is None:
        raise Denied("settlement_permanent_write_barrier_missing")
    binding = connection.execute(
        "SELECT document FROM aggregate_client_binding WHERE id=1"
    ).fetchone()
    row = connection.execute("SELECT config_digest FROM runs WHERE id=?", (root,)).fetchone()
    markers = [
        e
        for e in settlements.events(connection, root)
        if e["kind"] == "aggregate_write_permanently_retired" and e["data"] == document
    ]
    if (
        set(document)
        != {
            "schema_version",
            "root",
            "identity",
            "descriptor",
            "config_digest",
            "binding_digest",
            "owner",
            "absence",
            "evidence",
        }
        or document["schema_version"] != "aggregate-write-retirement/v1"
        or document["root"] != root
        or document["identity"] != original
        or identity(root, document["descriptor"]) != original
        or row is None
        or document["config_digest"] != row[0]
        or binding is None
        or document["binding_digest"] != digest(json.loads(binding[0]))
        or document["owner"] != {k: source[k] for k in ("project_id", "automation_id")}
        or document["absence"] != proof
        or len(markers) != 1
        or not proof["sequence"] < markers[0]["sequence"] < before
    ):
        raise Denied("settlement_permanent_write_barrier_differ")
    return {
        "kind": "source_write_permanent_absence",
        "action_digest": original,
        "sequence": proof["sequence"],
        "tombstone_digest": digest(document),
        "retirement_sequence": markers[0]["sequence"],
    }


def retire_write(flow, root, original):
    """Owner re-observes the pinned refusal; no caller-supplied evidence is accepted."""
    from collegium_pipeline.config import config_digest

    from .broker_http import publication_refusal, reconcile_integration, target_refusal
    from .controller import Controller
    from .jira_http import TOOLS as JIRA_TOOLS
    from .jira_http import refusal as jira_refusal

    journal = flow.client.journal
    context = getattr(journal, "aggregate_native_controller", None)
    if (
        type(context) is not Controller
        or context.flow is not flow
        or context.client is not flow.client
        or not isinstance(context.key, str)
        or not context.key
        or context.artifacts is None
        or journal.get(root)["config_digest"] != config_digest(context.config)
        or journal.connection.in_transaction
    ):
        raise Denied("write_retirement_requires_current_controller")
    origin.current_source(
        context.http,
        "/api/automations/" + flow.client.writer["automation_id"],
        context.source_pin,
        flow.client.writer,
    )
    existing = retirement(journal.connection, root, original)
    if existing is None:
        operations = []
        for event in journal.events(root):
            if event["kind"] == "epic_integration_prepared":
                core = event["data"]["core"]
                operation = {
                    "kind": "broker",
                    "run_id": root,
                    "key": "integration:" + core["action_id"],
                    "operation": "epic_integration",
                    "payload": core,
                }
            elif event["kind"] == "effect_attempt":
                operation = event["data"].get("operation", {})
                if operation.get("kind") != "broker":
                    continue
            else:
                continue
            if identity(root, operation) == original and operation not in operations:
                operations.append(operation)
        if len(operations) != 1:
            raise Denied("write_retirement_requires_exact_original_descriptor")
        operation = operations[0]
        readers = {
            "epic_integration": reconcile_integration,
            "epic_target_revision": target_refusal,
            "epic_target_probe_close": target_refusal,
        }
        reader = (
            jira_refusal
            if operation["operation"] in JIRA_TOOLS
            else readers.get(operation["operation"], publication_refusal)
        )
        observed = reader(
            context.config, journal, context.http, operation, context.key, context.artifacts
        )
        if observed.get("not_started") is not True:
            raise Denied("write_retirement_requires_authenticated_refusal")
        history = journal.events(root)
        intents = [
            e
            for e in history
            if e["kind"] == "broker_intent" and e["data"].get("identity") == original
        ]
        if not intents or observed["key"] != operation["key"]:
            raise Denied("write_retirement_intent_differ")
        intent = intents[-1]
        with journal.transaction():
            journal.record(
                root,
                "epic_integration_refusal"
                if operation["operation"] == "epic_integration"
                else "broker_publication_refusal",
                observed["evidence"],
            )
            if not journal.effect_not_started(operation):
                journal.record(root, "effect_not_started", {"operation": operation})
            previous = [
                e
                for e in journal.events(root)
                if e["kind"] == "broker_not_started"
                and e["data"].get("intent_sequence") == intent["sequence"]
            ]
            if not previous:
                journal.record(
                    root,
                    "broker_not_started",
                    {
                        "key": operation["key"],
                        "identity": original,
                        "intent_sequence": intent["sequence"],
                        "descriptor_digest": digest(operation),
                        "evidence": observed["evidence"],
                    },
                )
            journal.record(root, "aggregate_write_retirement_ready", {"action_digest": original})
            before = journal.events(root)[-1]["sequence"]
            proof = settlements.write(
                journal.connection,
                flow._command(
                    "settle_write",
                    action=origin.budget_action(flow.client.policy["epoch"], root, original),
                    outcome="absent",
                ),
                root,
                before,
            )
            document = {
                "schema_version": "aggregate-write-retirement/v1",
                "root": root,
                "identity": original,
                "descriptor": operation,
                "config_digest": journal.get(root)["config_digest"],
                "binding_digest": digest(flow.client.binding),
                "owner": {k: flow.client.writer[k] for k in ("project_id", "automation_id")},
                "absence": proof,
                "evidence": observed["evidence"],
            }
            journal.connection.execute(
                "CREATE TABLE IF NOT EXISTS aggregate_write_retirements "
                "(root TEXT,identity TEXT,document TEXT NOT NULL,PRIMARY KEY(root,identity))"
            )
            journal.connection.execute(
                "INSERT INTO aggregate_write_retirements VALUES(?,?,?)",
                (root, original, encoded(document).decode()),
            )
            journal.record(root, "aggregate_write_permanently_retired", document)
    from . import bindings

    # Repeat this checkpoint after an interruption; never submit absence before it.
    return bindings.durable_tick(journal, root, flow.client.native)

"""Bounded semantic broker admission and positive observed-write settlement."""

import json

from . import client_hold, consumption, origin, settlements
from .ledger import Denied, root_id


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
        # No absent outcome is implemented or implicitly selected by this route.
        done = [
            e
            for e in journal.events(root)
            if e["kind"] == "broker_done" and e["data"].get("identity") == original
        ]
        if len(done) != 1:
            return flow._held("write_original_result_unresolved")
        if not settled:
            journal.record(root, "aggregate_write_settlement_ready", {"action_digest": original})
            before = journal.connection.execute("SELECT MAX(sequence) FROM events").fetchone()[0]
            settlements.write(
                journal.connection,
                flow._command("settle_write", action=expected, outcome="settled"),
                root,
                before,
            )
        result = flow._step(
            root,
            "write-settle:" + original,
            flow._command("settle_write", action=expected, outcome="settled"),
            action_digest=original,
        )
        return result if result["state"] != "ready" else flow._held("write_settled_next_tick")
    return {"state": "ready", "native_grant": False}

"""Bounded signed canonical snapshots and cold local-cache restore.

A valid MAC is necessary, not sufficient, for a native grant: the adapter must
also verify committed platform state/producer, current owner attempt and code.
There is no native write, queue submission or network access in this module.
"""

import hashlib
import hmac
import json
import re

from .ledger import EMPTY, STAGES, ZERO, Denied, Ledger, ceiling, digest, encoded, root_id, uint

MAX_SNAPSHOT = 4_000_000
MAX_WIRE = 4_100_000
TABLES = {
    "authority_control": 3,
    "authority_roots": 3,
    "authority_jobs": 7,
    "authority_effects": 4,
}


def checked(snapshot, policy):
    if not isinstance(snapshot, dict) or set(snapshot) != set(TABLES):
        raise Denied("checkpoint_tables_differ")
    if len(encoded(snapshot)) > MAX_SNAPSHOT:
        raise Denied("checkpoint_capacity")
    for table, count in TABLES.items():
        if not isinstance(snapshot[table], list) or any(
            not isinstance(row, (list, tuple)) or len(row) != count for row in snapshot[table]
        ):
            raise Denied("checkpoint_row_schema")
    controls = snapshot["authority_control"]
    if (
        len(controls) != 1
        or controls[0][0] != 1
        or type(controls[0][0]) is not int
        or controls[0][1] != encoded(policy).decode()
        or type(controls[0][2]) is not int
        or controls[0][2] not in {0, 1}
    ):
        raise Denied("checkpoint_policy_differ")
    roots = {}
    for identity, request, status in snapshot["authority_roots"]:
        if (
            not root_id(identity)
            or identity in roots
            or type(status) is not int
            or status not in {0, 1}
            or not isinstance(request, str)
        ):
            raise Denied("checkpoint_canonical_root")
        value = json.loads(request)
        domains = value.get("domains") if isinstance(value, dict) else None
        tokens = value.get("tokens") if isinstance(value, dict) else None
        if (
            not isinstance(value, dict)
            or set(value) != {"root", "domains", "tokens"}
            or value["root"] != identity
            or request != encoded(value).decode()
            or not isinstance(domains, list)
            or any(not isinstance(d, str) for d in domains)
            or len(domains) not in {3, 4}
            or len(set(domains)) != len(domains)
            or "global" not in domains
            or sum(d.startswith("project:") for d in domains) != 1
            or sum(d.startswith("repository:") for d in domains) != 1
            or sum(d.startswith("epic:") for d in domains) != len(domains) - 3
            or not isinstance(tokens, dict)
            or set(tokens) != set(STAGES)
            or any(not uint(n) for n in tokens.values())
            or any(tokens[k] < n for k, n in policy["quality_reserve"].items())
        ):
            raise Denied("checkpoint_admission_differ")
        for domain in domains:
            ceiling(policy, domain)
        roots[identity] = status
    if len(roots) > 512:
        raise Denied("checkpoint_identity_capacity")
    expected = [
        stage for stage, name in enumerate(STAGES) for _ in range(policy["job_slots"][name])
    ]
    seen, jobs = set(), set()
    for root, slot, job, stage, maximum, tokens, status in snapshot["authority_jobs"]:
        if (
            root not in roots
            or type(slot) is not int
            or not 0 <= slot < len(expected)
            or (root, slot) in seen
            or type(stage) is not int
            or stage != expected[slot]
            or type(status) is not int
            or status not in range(5)
            or any(
                not isinstance(v, str) or not re.fullmatch(r"[0-9]{20}", v) or not uint(int(v))
                for v in (maximum, tokens)
            )
        ):
            raise Denied("checkpoint_job_slot")
        seen.add((root, slot))
        if status == 0:
            valid = job == EMPTY and maximum == tokens == ZERO
        else:
            valid = root_id(job) and job not in jobs and int(maximum) > 0
            valid = valid and (tokens == ZERO if status != 3 else True)
            jobs.add(job)
        if not valid or (roots[root] == 1 and status in {1, 2}):
            raise Denied("checkpoint_job_identity_or_settlement")
    if len(seen) != len(roots) * len(expected):
        raise Denied("checkpoint_missing_job_reserve")
    seen, actions = set(), set()
    for root, slot, action, status in snapshot["authority_effects"]:
        if (
            root not in roots
            or type(slot) is not int
            or not 0 <= slot < policy["write_slots"]
            or (root, slot) in seen
            or type(status) is not int
            or status not in range(5)
        ):
            raise Denied("checkpoint_write_slot")
        seen.add((root, slot))
        if status == 0:
            valid = action == EMPTY
        else:
            valid = root_id(action) and action not in actions
            actions.add(action)
        if not valid or (roots[root] == 1 and status in {1, 2}):
            raise Denied("checkpoint_write_identity_or_settlement")
    if len(seen) != len(roots) * policy["write_slots"]:
        raise Denied("checkpoint_missing_write_reserve")
    return snapshot


def context_checked(context):
    if not isinstance(context, dict) or set(context) != {
        "project_id",
        "automation_id",
        "run_id",
        "attempt_id",
    }:
        raise Denied("checkpoint_context_schema")
    for key, prefix in (
        ("project_id", "prj"),
        ("automation_id", "aut"),
        ("run_id", "run"),
        ("attempt_id", "att"),
    ):
        if not isinstance(context[key], str) or not re.fullmatch(
            prefix + r"_[a-f0-9]{32}", context[key]
        ):
            raise Denied("checkpoint_context_identity")
    return context


def seal(snapshot, policy, context, key, *, parent=None):
    if (
        not isinstance(key, str)
        or not key
        or (parent is not None and not re.fullmatch(r"[a-f0-9]{64}", parent))
    ):
        raise Denied("checkpoint_key_or_parent")
    checked(snapshot, policy)
    body = {
        "schema_version": "aggregate-checkpoint/v1",
        "policy_digest": digest(policy),
        "context": context_checked(context),
        "parent": parent,
        "snapshot": snapshot,
    }
    mac = hmac.new(key.encode(), encoded(body), hashlib.sha256).hexdigest()
    wire = encoded({"body": body, "mac": mac})
    if len(wire) > MAX_WIRE:
        raise Denied("checkpoint_envelope_capacity")
    return wire


def verify(wire, policy, owner, key):
    if not isinstance(wire, bytes) or len(wire) > MAX_WIRE or not isinstance(key, str) or not key:
        raise Denied("checkpoint_envelope_capacity_or_key")
    value = json.loads(wire)
    if not isinstance(value, dict) or set(value) != {"body", "mac"} or encoded(value) != wire:
        raise Denied("checkpoint_envelope_schema")
    body, signature = value["body"], value["mac"]
    if not isinstance(signature, str) or not hmac.compare_digest(
        signature, hmac.new(key.encode(), encoded(body), hashlib.sha256).hexdigest()
    ):
        raise Denied("checkpoint_signature_differ")
    if (
        not isinstance(body, dict)
        or set(body) != {"schema_version", "policy_digest", "context", "parent", "snapshot"}
        or body["schema_version"] != "aggregate-checkpoint/v1"
        or body["policy_digest"] != digest(policy)
        or (body["parent"] is not None and not re.fullmatch(r"[a-f0-9]{64}", body["parent"]))
    ):
        raise Denied("checkpoint_scope_differ")
    context = context_checked(body["context"])
    if set(owner) != {"project_id", "automation_id"} or any(
        context[k] != v for k, v in owner.items()
    ):
        raise Denied("checkpoint_owner_differ")
    checked(body["snapshot"], policy)
    return body


def restore(connection, wire, policy, owner, key, *, prepare=lambda _: None):
    body = verify(wire, policy, owner, key)
    if (
        connection.in_transaction
        or connection.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()
    ):
        raise Denied("cold_restore_requires_empty_cache")
    ledger = Ledger(connection, policy, bootstrap=False)
    with ledger.transaction():
        ledger.schema()
        for table, count in TABLES.items():
            placeholders = ",".join("?" for _ in range(count))
            connection.executemany(
                "INSERT INTO " + table + " VALUES (" + placeholders + ")", body["snapshot"][table]
            )
    ledger.prepare = prepare
    return ledger, body


def forward(previous, following, policy):
    """For a single typed command: retain identities and monotonic terminal facts."""
    checked(previous, policy)
    checked(following, policy)
    stopped = previous["authority_control"][0][2]
    if stopped > following["authority_control"][0][2]:
        raise Denied("checkpoint_stop_rollback")
    old_roots = {r[0]: tuple(r) for r in previous["authority_roots"]}
    new_roots = {r[0]: tuple(r) for r in following["authority_roots"]}
    if not set(old_roots) <= set(new_roots) or (stopped and set(old_roots) != set(new_roots)):
        raise Denied("checkpoint_admission_identity_changed")
    for identity, old in old_roots.items():
        new = new_roots[identity]
        if old[:2] != new[:2] or old[2] > new[2]:
            raise Denied("checkpoint_admission_identity_changed")
    transitions = {0: {0, 1}, 1: {1, 2, 4}, 2: {2, 3, 4}, 3: {3}, 4: {4}}
    allocated = set()
    for table in ("authority_jobs", "authority_effects"):
        before = {(r[0], r[1]): tuple(r) for r in previous[table]}
        after = {(r[0], r[1]): tuple(r) for r in following[table]}
        if not set(before) <= set(after):
            raise Denied("checkpoint_reserved_identity_removed")
        if table == "authority_jobs":
            for identity, new in after.items():
                if new[-1] == 1 and (identity not in before or before[identity][-1] == 0):
                    allocated.add((new[0], new[3]))
        for identity, old in before.items():
            new = after[identity]
            if new[-1] not in transitions[old[-1]] or (
                stopped and (old[-1], new[-1]) in {(0, 1), (1, 2)}
            ):
                raise Denied("checkpoint_effect_transition_changed")
            if old[-1] in {0, 3, 4} and old[-1] == new[-1] and old != new:
                raise Denied("checkpoint_terminal_identity_changed")
            if old[-1] != 0:
                # Job identity/stage/maximum never change; actual usage may be
                # supplied exactly once, in submitted -> settled, even if overage.
                prefix = 5 if table == "authority_jobs" else 3
                if old[:prefix] != new[:prefix]:
                    raise Denied("checkpoint_effect_identity_changed")
                if table == "authority_jobs" and old[-1] == new[-1] and old[5] != new[5]:
                    raise Denied("checkpoint_verified_usage_changed")
    for root, stage in allocated:
        limit = json.loads(new_roots[root][1])["tokens"][STAGES[stage]]
        used = sum(
            int(r[5]) if r[6] == 3 else int(r[4]) if r[6] in {1, 2} else 0
            for r in following["authority_jobs"]
            if r[0] == root and r[3] == stage
        )
        if used > limit:
            raise Denied("checkpoint_new_job_exceeds_stage_reserve")
    return following

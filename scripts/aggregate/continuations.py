"""A new paid job may retain only an already accounted same-root worker session."""

import json
import re
from urllib.parse import quote

from collegium_pipeline.recovery import session_name

from . import consumption
from .client_hold import canonical
from .ledger import Denied, digest, root_id
from .origin import DEV


def _one(journal, job, kind):
    rows = [e for e in journal.events(job) if e["kind"] == kind]
    if len(rows) != 1:
        raise Denied("continuation_original_history_ambiguous")
    return rows[0]


def anchor(client, root, source, binding):
    journal = client.journal
    if not root_id(source) or source == root or canonical(journal, source) != root:
        raise Denied("continuation_source_root_differ")
    if any(journal.get(source)[k] != journal.get(root)[k] for k in ("config_digest", "repository")):
        raise Denied("continuation_source_config_differ")
    request = _one(journal, source, "dispatch_request")
    intended = _one(journal, source, "dispatch_intent")
    launched = _one(journal, source, "launched")
    completed = _one(journal, source, "worker_completed")
    data = request["data"]
    if (
        data["request"]["binding"] != binding
        or data["intent"] != intended["data"].get("intent")
        or intended["data"].get("request_digest") != digest(data["request"])
        or launched["data"].get("intent") != data["intent"]
        or not intended["sequence"]
        < request["sequence"]
        < launched["sequence"]
        < completed["sequence"]
    ):
        raise Denied("continuation_source_binding_differ")
    db = journal.connection
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"aggregate_admission_steps", "aggregate_permit_consumptions"} <= tables:
        raise Denied("continuation_original_grant_missing")
    claim = db.execute(
        "SELECT document FROM aggregate_permit_consumptions WHERE kind='submit_job' AND identity=?",
        (source,),
    ).fetchone()
    if claim is None:
        raise Denied("continuation_original_grant_missing")
    claim = json.loads(claim[0])
    if (
        claim["binding"]["root"] != root
        or claim["binding"]["binding_digest"] != digest(client.binding)
        or claim["binding"]["config_digest"] != journal.get(root)["config_digest"]
    ):
        raise Denied("continuation_original_grant_differ")
    phase = db.execute(
        "SELECT document FROM aggregate_admission_steps WHERE root=? AND key=?",
        (root, "settle:" + source),
    ).fetchone()
    if phase is None:
        raise Denied("continuation_original_usage_unsettled")
    phase = json.loads(phase[0])
    _, receipt = consumption._observed(client, root, phase["request_digest"])
    command = receipt["request"]["command"]
    if (
        command["operation"] != "usage"
        or command["arguments"].get("job") != source
        or command["arguments"].get("root") != root
        or json.loads(receipt["receipt"])["body"]["result"]["status"] != "prepared"
    ):
        raise Denied("continuation_original_usage_unsettled")
    inherited = data["request"].get("continuation")
    if any(
        not isinstance(launched["data"].get(k), str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", launched["data"][k])
        for k in ("session_id", "turn_id")
    ):
        raise Denied("continuation_original_launch_differ")
    return {
        "source_job": source,
        "session_id": launched["data"]["session_id"],
        "previous_turn_id": launched["data"]["turn_id"],
        "session_name": inherited["session_name"] if inherited else session_name(data["intent"]),
    }, completed["sequence"]


def validate(client, root, job, request):
    value = request.get("continuation")
    if (
        not isinstance(value, dict)
        or set(value) != {"source_job", "session_id", "previous_turn_id", "session_name"}
        or value["source_job"] == job
    ):
        raise Denied("continuation_anchor_schema")
    expected, sequence = anchor(client, root, value["source_job"], request["binding"])
    original = _one(client.journal, value["source_job"], "dispatch_request")["data"]["request"]
    if original.get("size") != request.get("size"):
        raise Denied("continuation_session_size_differ")
    if expected != value or sequence >= _one(client.journal, job, "dispatch_intent")["sequence"]:
        raise Denied("continuation_anchor_differ")
    return expected


def available(access, binding, value):
    if access.origin != DEV:
        raise Denied("continuation_availability_requires_dev")
    session, _ = access.request("GET", "/session/" + quote(value["session_id"], safe=""))
    identity = {
        key: binding[key]
        for key in ("agent_id", "project_id", "runtime", "harness", "environment_id")
    }
    identity.update(id=value["session_id"], name=value["session_name"])
    if not isinstance(session, dict) or any(session.get(k) != v for k, v in identity.items()):
        raise Denied("continuation_available_session_scope_differ")
    if session.get("status") not in {"idle", "completed"}:
        return False
    runs, _ = access.request(
        "GET", "/api/agents/" + quote(binding["agent_id"], safe="") + "/runs?limit=100"
    )
    if not isinstance(runs, dict) or not isinstance(runs.get("runs"), list):
        raise Denied("continuation_available_history_differ")
    latest = next((r for r in runs["runs"] if r.get("session_id") == value["session_id"]), None)
    return latest is not None and latest.get("id") == value["previous_turn_id"]


def select(client, root, job, binding, *, access, size=None):
    journal = client.journal
    tables = {
        r[0]
        for r in journal.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if not {"aggregate_admission_steps", "aggregate_permit_consumptions"} <= tables:
        return None
    rows = journal.connection.execute(
        "SELECT id FROM runs WHERE source_id LIKE ? AND id != ?", (root + ":%", job)
    ).fetchall()
    if len(rows) > 400:
        raise Denied("continuation_source_scan_limit")
    candidates = []
    for row in rows:
        try:
            value, sequence = anchor(client, root, row[0], binding)
            if _one(journal, row[0], "dispatch_request")["data"]["request"].get("size") != size:
                continue
        except Denied:
            continue
        candidates.append((sequence, value))
    seen = set()
    for _, value in sorted(candidates, key=lambda row: row[0], reverse=True):
        if value["session_id"] in seen:
            continue
        seen.add(value["session_id"])
        if available(access, binding, value):
            return value
    # This is the first dispatch of a distinct, already budgeted new job. It is
    # not a replacement for any old uncertain prompt or a release of its charge.
    return None

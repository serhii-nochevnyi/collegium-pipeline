"""Explicit project-variable trust anchor, pinned before a controller uses it."""

import json
import re

from .ledger import Denied, digest, encoded, root_id
from .native_state import identity
from .origin import DEV

VARIABLE = "PIPELINE_AGGREGATE_BINDING"


def checked(binding, policy, authority_project):
    if (
        not identity(authority_project, "prj")
        or not isinstance(binding, dict)
        or set(binding) != {"schema_version", "server", "authority", "epoch", "policy_digest"}
        or binding["schema_version"] != "aggregate-authority-binding/v1"
        or binding["server"] != DEV
        or binding["epoch"] != policy["epoch"]
        or not root_id(binding["epoch"])
        or binding["policy_digest"] != digest(policy)
        or not isinstance(binding["authority"], dict)
        or set(binding["authority"]) != {"project_id", "automation_id", "approved_digest"}
    ):
        raise Denied("aggregate_binding_scope_differ")
    owner = binding["authority"]
    if (
        owner["project_id"] != authority_project
        or not identity(owner["automation_id"], "aut")
        or not isinstance(owner["approved_digest"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", owner["approved_digest"])
    ):
        raise Denied("aggregate_binding_authority_differ")
    return json.loads(encoded(binding))


def from_environment(environ, policy, authority_project):
    value = environ.get(VARIABLE)
    if not isinstance(value, str) or not 0 < len(value.encode()) <= 4096:
        raise Denied("aggregate_binding_missing_or_oversized")
    try:
        binding = json.loads(value)
    except (ValueError, UnicodeError) as error:
        raise Denied("aggregate_binding_invalid_json") from error
    return checked(binding, policy, authority_project)


def pin(journal, root, binding, policy, authority_project, native_identity):
    binding = checked(binding, policy, authority_project)
    if (
        not isinstance(native_identity, dict)
        or set(native_identity) != {"automation_id", "run_id", "attempt_id"}
        or any(
            not identity(native_identity[k], prefix)
            for k, prefix in (("automation_id", "aut"), ("run_id", "run"), ("attempt_id", "att"))
        )
        or native_identity["automation_id"] == binding["authority"]["automation_id"]
    ):
        raise Denied("aggregate_binding_native_caller_differ")
    if not callable(journal.before_effect):
        raise Denied("aggregate_binding_requires_write_ahead")
    if not root_id(root) or journal.connection.in_transaction:
        raise Denied("aggregate_binding_pin_requires_idle_canonical_root")
    with journal.transaction():
        purposes = [
            e["data"].get("purpose") for e in journal.events(root) if e["kind"] == "admitted"
        ]
        if len(purposes) != 1 or purposes[0] not in {"delivery", "epic", "investigation"}:
            raise Denied("aggregate_binding_root_not_admitted")
        journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS aggregate_client_binding "
            "(id INTEGER PRIMARY KEY CHECK(id=1),document TEXT NOT NULL)"
        )
        row = journal.connection.execute(
            "SELECT document FROM aggregate_client_binding WHERE id=1"
        ).fetchone()
        duplicate = row is not None
        if duplicate:
            if row[0] != encoded(binding).decode():
                raise Denied("aggregate_binding_change_requires_migration")
        else:
            journal.connection.execute(
                "INSERT INTO aggregate_client_binding VALUES(1,?)", (encoded(binding).decode(),)
            )
            journal._event(root, "aggregate_binding_pinned", {"binding": binding})
    checkpoint = durable_tick(journal, root, native_identity)
    return {
        "binding_digest": digest(binding),
        "duplicate": duplicate,
        "checkpoint": checkpoint,
        "native_grant": False,
    }


def durable_tick(journal, root, native_identity):
    if journal.connection.in_transaction:
        raise Denied("aggregate_binding_pin_requires_idle_canonical_root")
    if not callable(journal.before_effect):
        raise Denied("aggregate_binding_requires_write_ahead")
    operation = {"kind": "tick", "run_id": root}
    journal.durable_checkpoint = None
    journal.checkpoint(operation)
    marker = getattr(journal, "durable_checkpoint", None)
    if (
        not isinstance(marker, dict)
        or marker.get("operation") != operation
        or marker.get("identity") != native_identity
        or not isinstance(marker.get("checkpoint"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", marker["checkpoint"])
    ):
        raise Denied("aggregate_binding_has_no_fresh_durable_checkpoint")
    return marker["checkpoint"]


def _store_profile_matches(source, config, http):
    native, rpc = source["recovery_store"], config["recovery_store"]
    if native == rpc:
        return True
    fields = {"automation_id", "approved_digest", "owner"}
    if (
        set(native) != fields
        or set(rpc) != fields
        or any(native[k] != rpc[k] for k in ("automation_id", "owner"))
    ):
        return False
    from collegium_pipeline.native_broker import binding_digest as rpc_digest

    from . import native_state, origin

    binding = {
        "project_id": source["project_id"],
        "automation_id": native["automation_id"],
        "approved_digest": native["approved_digest"],
    }
    path, code = native_state.owner_checked(http, binding)
    row, _ = http.request("GET", path)
    current = {"current": code}
    return (
        origin.binding_digest(row, current) == native["approved_digest"]
        and rpc_digest(row, current) == rpc["approved_digest"]
    )


def preflight(config, environ, http, *, require_write_retirement=False):
    from . import native_execution, native_state, origin
    from .controller import SOURCE_VARIABLE, settings_checked

    settings = settings_checked(config)
    binding = from_environment(environ, settings["policy"], settings["authority_project"])
    raw = environ.get(SOURCE_VARIABLE)
    if not isinstance(raw, str) or not 0 < len(raw.encode()) <= 4096:
        raise Denied("aggregate_native_source_pin_missing")
    pin = json.loads(raw)
    if (
        not isinstance(pin, dict)
        or set(pin)
        != {"schema_version", "project_id", "automation_id", "approved_digest", "policy_digest"}
        or pin["schema_version"] != "aggregate-source-pin/v1"
        or pin["project_id"] != config["project_id"]
        or pin["automation_id"] != config["recovery_store"]["owner"]
        or pin["policy_digest"] != digest(settings["policy"])
    ):
        raise Denied("aggregate_native_source_pin_differ")
    source_owner = {k: pin[k] for k in ("project_id", "automation_id", "approved_digest")}
    _, source_code = native_state.owner_checked(http, source_owner)
    path, authority_code = native_state.owner_checked(http, binding["authority"])
    authority_row, _ = http.request("GET", path)
    target = authority_row.get("target") or {}
    if (
        origin.binding_digest(authority_row, {"current": authority_code})
        != binding["authority"]["approved_digest"]
        or target.get("command") != native_execution.COMMAND
        or target.get("secrets") != ["project/PIPELINE_CONTROL_KEY"]
        or any(target.get(k) for k in ("repositories", "mcp_servers", "variables"))
    ):
        raise Denied("aggregate_authority_executor_scope_differ")
    authority = json.loads(authority_code["files"].get(native_execution.SETTINGS, "null"))
    if (
        not isinstance(authority, dict)
        or set(authority) != {"project_id", "policy", "sources"}
        or authority["project_id"] != binding["authority"]["project_id"]
        or digest(authority["policy"]) != digest(settings["policy"])
    ):
        raise Denied("aggregate_authority_settings_differ")
    source = origin.registered(authority["sources"], source_owner)
    if source["approved_digest"] != pin["approved_digest"]:
        raise Denied("aggregate_registered_source_pin_differ")
    if (
        not _store_profile_matches(source, config, http)
        or type(source["repositories"].get(config["repository"])) is not int
        or source["repositories"][config["repository"]] != config["repository_id"]
    ):
        raise Denied("aggregate_registered_source_profile_differ")
    integration = (config.get("epic_delivery") or {}).get("child_merges") == "signed_integration"
    retirement = integration or require_write_retirement
    if retirement and source.get("write_abandonment_guard") is None:
        raise Denied("aggregate_write_retirement_guard_missing")
    return {
        "ready": True,
        "scope": "aggregate_source_registration",
        "key_visibility_verified": False,
        "native_grant": False,
        "agent_started": False,
        "source": source_owner,
        "source_code_version": source_code["version"],
        "authority": binding["authority"],
        "authority_code_version": authority_code["version"],
        "policy_digest": binding["policy_digest"],
        "repository": config["repository"],
        "write_retirement_required": retirement,
        "write_retirement_registered": source.get("write_abandonment_guard") is not None,
        "job_retirement_registered": source.get("job_abandonment_guard") is not None,
        "cost_mode": settings["policy"]["unknown_cost"],
        "usd_limit_enforced": False,
    }


def _idle_for_upgrade(http, owner):
    from . import native_state, origin

    path, code = native_state.owner_checked(http, owner)
    row, _ = http.request("GET", path)
    if (
        origin.binding_digest(row, {"current": code}) != owner["approved_digest"]
        or "running_run_id" not in row
        or row["running_run_id"] is not None
    ):
        raise Denied("upgrade_authority_not_idle")
    return code["version"]


def capture_upgrade(binding, policy, authority_project, access):
    from . import native_reply, native_state, origin, state_file

    binding = checked(binding, policy, authority_project)
    policy = json.loads(encoded(policy))
    http = native_reply.JsonHttp(access.origin, access.headers, timeout=3)
    owner = binding["authority"]
    before = _idle_for_upgrade(http, owner)
    _, metadata, _, parts, records, snapshot, archive_sha = native_reply._capture(
        binding, policy, http
    )
    producers = native_reply.response_producers(
        http, "/api/automations/" + owner["automation_id"], records, metadata["code_ref"]
    )
    if (
        metadata["code_ref"] != "v" + str(before)
        or native_state.committed(http, owner) != metadata
        or _idle_for_upgrade(http, owner) != before
    ):
        raise Denied("upgrade_native_base_changed")
    registry = native_reply._json(parts["registry"])
    if not isinstance(registry, list):
        raise Denied("upgrade_registry_schema")
    states = {}
    for table in ("authority_jobs", "authority_effects"):
        states[table] = {
            str(status): sum(row[-1] == status for row in snapshot[table]) for status in range(5)
        }
    return {
        "schema_version": "aggregate-upgrade-capture/v2",
        "server": origin.DEV,
        "binding": binding,
        "policy_digest": digest(policy),
        "native": metadata,
        "archive_sha256": archive_sha,
        "part_sha256": {name: state_file.sha(raw) for name, raw in parts.items()},
        "snapshot_digest": digest(snapshot),
        "receipt_producers": producers,
        "obligations": {
            "roots": len(snapshot["authority_roots"]),
            "open_roots": sum(row[-1] == 0 for row in snapshot["authority_roots"]),
            "stopped": bool(snapshot["authority_control"][0][2]),
            "states": states,
            "retained_submit_receipts": len(registry),
            "retained_responses": len(records),
        },
        "native_grant": False,
        "executable_migration": False,
    }


def _client_journal_witness(journal):
    import hashlib

    content = hashlib.sha256()
    for line in journal.connection.iterdump():
        content.update(line.encode())
        content.update(b"\n")
    present = {
        row[0]
        for row in journal.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    inventory = {}
    for name in sorted(present):
        if not name.startswith("aggregate_"):
            continue
        if not re.fullmatch(r"aggregate_[a-z0-9_]+", name):
            raise Denied("client_upgrade_unsupported_table_name")
        count = journal.connection.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]
        item = {"rows": count}
        if name in present and name in {
            "aggregate_client_requests",
            "aggregate_client_ack_intents",
        }:
            item["states"] = {
                str(state): total
                for state, total in journal.connection.execute(
                    "SELECT state,COUNT(*) FROM " + name + " GROUP BY state ORDER BY state"
                )
            }
        inventory[name] = item
    return {"logical_dump_sha256": content.hexdigest(), "tables": inventory}


def capture_client_upgrade(journal, binding, policy, authority_project, access):
    from . import native_reply, native_state

    policy = json.loads(encoded(policy))
    binding = checked(binding, policy, authority_project)
    if journal.connection.in_transaction:
        raise Denied("client_upgrade_requires_idle_journal")
    if not journal.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='aggregate_client_binding'"
    ).fetchone():
        raise Denied("client_upgrade_requires_pinned_binding")
    row = journal.connection.execute(
        "SELECT document FROM aggregate_client_binding WHERE id=1"
    ).fetchone()
    if row is None:
        raise Denied("client_upgrade_requires_pinned_binding")
    original = row[0]
    prior = checked(json.loads(original), policy, authority_project)
    same_owner = {
        **binding,
        "authority": {
            **binding["authority"],
            "approved_digest": prior["authority"]["approved_digest"],
        },
    }
    if prior == binding or same_owner != prior:
        raise Denied("client_upgrade_requires_same_owner_policy_successor")
    columns = {
        r[1] for r in journal.connection.execute("PRAGMA table_info(aggregate_client_requests)")
    }
    if columns and "request_id" not in columns:
        raise Denied("aggregate_client_uuid_protocol_requires_migration")
    before = _client_journal_witness(journal)
    http = native_reply.JsonHttp(access.origin, access.headers, timeout=3)
    version = _idle_for_upgrade(http, binding["authority"])
    _, metadata, _, _, _, _, archive_sha = native_reply._capture(binding, policy, http)
    plan = native_reply._upgrade_plan(binding, policy, http, metadata)
    if plan["binding"] != prior:
        raise Denied("client_upgrade_predecessor_differ")
    if (
        metadata["code_ref"] != "v" + str(version)
        or native_state.committed(http, binding["authority"]) != metadata
        or _idle_for_upgrade(http, binding["authority"]) != version
        or journal.connection.in_transaction
        or journal.connection.execute(
            "SELECT document FROM aggregate_client_binding WHERE id=1"
        ).fetchone()[0]
        != original
        or _client_journal_witness(journal) != before
    ):
        raise Denied("client_upgrade_custody_changed")
    return {
        "schema_version": "aggregate-client-upgrade-capture/v1",
        "binding": prior,
        "successor": binding,
        "policy_digest": digest(policy),
        "journal": before,
        "native": metadata,
        "native_archive_sha256": archive_sha,
        "authority_upgrade_plan_digest": digest(plan),
        "native_grant": False,
        "executable_migration": False,
    }


def record_request_binding(client, root, wanted):
    journal = client.journal
    if not journal.connection.in_transaction:
        raise Denied("request_binding_requires_creation_transaction")
    current = journal.connection.execute(
        "SELECT document FROM aggregate_client_binding WHERE id=1"
    ).fetchone()
    if current is None or current[0] != encoded(client.binding).decode():
        raise Denied("request_binding_current_anchor_differ")
    original = journal.connection.execute(
        "SELECT root,document FROM aggregate_client_requests WHERE request_digest=?", (wanted,)
    ).fetchone()
    if original is None or original[0] != root:
        raise Denied("request_binding_original_missing")
    document = json.loads(original[1])
    if document["request_digest"] != wanted or digest(document["request"]) != wanted:
        raise Denied("request_binding_original_differ")
    _record_issued_binding(client, wanted, root=root)
    if binding_for_request(client, root, wanted) != client.binding:
        raise Denied("request_binding_immutable_origin_differ")


def _record_issued_binding(client, wanted, *, root=None):
    journal = client.journal
    if not journal.connection.in_transaction:
        raise Denied("request_binding_requires_creation_transaction")
    _current_binding(client)
    anchor = digest(client.binding)
    journal.connection.execute(
        "CREATE TABLE IF NOT EXISTS aggregate_client_binding_anchors "
        "(binding_digest TEXT PRIMARY KEY,document TEXT NOT NULL)"
    )
    journal.connection.execute(
        "CREATE TABLE IF NOT EXISTS aggregate_client_request_bindings "
        "(request_digest TEXT PRIMARY KEY,binding_digest TEXT NOT NULL)"
    )
    journal.connection.execute(
        "INSERT OR IGNORE INTO aggregate_client_binding_anchors VALUES(?,?)",
        (anchor, encoded(client.binding).decode()),
    )
    journal.connection.execute(
        "INSERT OR IGNORE INTO aggregate_client_request_bindings VALUES(?,?)", (wanted, anchor)
    )
    if _issued_binding(client, wanted, root=root) != client.binding:
        raise Denied("request_binding_immutable_origin_differ")


def _current_binding(client):
    db = client.journal.connection
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='aggregate_client_binding'"
    ).fetchone():
        raise Denied("request_binding_current_anchor_missing")
    current = db.execute("SELECT document FROM aggregate_client_binding WHERE id=1").fetchone()
    if current is None or current[0] != encoded(client.binding).decode():
        raise Denied("request_binding_current_anchor_differ")


def binding_for_request(client, root, wanted):
    _current_binding(client)
    db = client.journal.connection
    original = db.execute(
        "SELECT root,document FROM aggregate_client_requests WHERE request_digest=?", (wanted,)
    ).fetchone()
    if original is None or original[0] != root:
        raise Denied("request_binding_original_missing")
    document = json.loads(original[1])
    if (
        document["request_digest"] != wanted
        or digest(document["request"]) != wanted
        or document["request"]["root"] != root
    ):
        raise Denied("request_binding_original_differ")
    return _issued_binding(client, wanted, root=root)


def _issued_binding(client, wanted, *, root=None):
    _current_binding(client)
    db = client.journal.connection
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    issued = None
    if "aggregate_client_request_bindings" in tables:
        issued = db.execute(
            "SELECT binding_digest FROM aggregate_client_request_bindings WHERE request_digest=?",
            (wanted,),
        ).fetchone()
    if issued is None:
        if (
            "aggregate_client_binding_migrations" in tables
            and db.execute("SELECT 1 FROM aggregate_client_binding_migrations LIMIT 1").fetchone()
        ):
            raise Denied("request_binding_original_unmapped")
        return json.loads(encoded(client.binding))
    if "aggregate_client_binding_anchors" not in tables:
        raise Denied("request_binding_original_anchor_missing")
    row = db.execute(
        "SELECT document FROM aggregate_client_binding_anchors WHERE binding_digest=?", (issued[0],)
    ).fetchone()
    if row is None:
        raise Denied("request_binding_original_anchor_missing")
    binding = json.loads(row[0])
    if digest(binding) != issued[0]:
        raise Denied("request_binding_original_anchor_differ")
    if (
        "aggregate_client_binding_migrations" in tables
        and db.execute("SELECT 1 FROM aggregate_client_binding_migrations LIMIT 1").fetchone()
    ):
        frames = _client_history(client)
        if root is None:
            raise Denied("request_binding_original_scope_missing")
        expected = issued_binding_at(frames, client.binding, _request_issued_at(db, root, wanted))
        if binding != expected:
            raise Denied("request_binding_issued_interval_differ")
    elif binding != client.binding:
        raise Denied("request_binding_requires_authenticated_migration")
    return binding


def _phase_request(client, root, key, document):
    from . import outbox

    _current_binding(client)
    db = client.journal.connection
    row = db.execute(
        "SELECT document FROM aggregate_admission_steps WHERE root=? AND key=?", (root, key)
    ).fetchone()
    if row is None or json.loads(row[0]) != document:
        raise Denied("phase_binding_original_missing")
    request = outbox.request_checked(
        {"id": document["request_id"], "root": root, "command": document["command"]}
    )
    if digest(request) != document["request_digest"]:
        raise Denied("phase_binding_original_differ")
    return document["request_digest"]


def binding_for_phase(client, root, key, document):
    return _issued_binding(client, _phase_request(client, root, key, document), root=root)


def record_phase_binding(client, root, key, document):
    _record_issued_binding(client, _phase_request(client, root, key, document), root=root)


def binding_for_root(client, root):
    _current_binding(client)
    row = client.journal.connection.execute(
        "SELECT document FROM aggregate_admission_roots WHERE root=?", (root,)
    ).fetchone()
    if row is None:
        raise Denied("root_binding_original_missing")
    binding = json.loads(row[0])["binding"]
    if client.journal.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_client_binding_migrations'"
    ).fetchone():
        frames = _client_history(client)
        events = [
            e
            for e in client.journal.events(root)
            if e["kind"] == "aggregate_admission_root_registered"
        ]
        if (
            len(events) != 1
            or events[0]["data"] != json.loads(row[0])
            or binding != issued_binding_at(frames, client.binding, events[0]["sequence"])
        ):
            raise Denied("root_binding_issued_interval_differ")
    elif binding != client.binding:
        raise Denied("root_binding_requires_authenticated_migration")
    return binding


def _source_journal_custody(data, policy, authority_project):
    import hashlib
    import sqlite3
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace

    with tempfile.TemporaryDirectory(prefix="aggregate-source-custody-") as temporary:
        path = Path(temporary) / "journal.sqlite"
        path.write_bytes(data)
        db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            row = db.execute("SELECT document FROM aggregate_client_binding WHERE id=1").fetchone()
            if row is None:
                raise Denied("source_upgrade_original_binding_missing")
            binding = checked(json.loads(row[0]), policy, authority_project)
            columns = {r[1] for r in db.execute("PRAGMA table_info(aggregate_client_requests)")}
            if columns and "request_id" not in columns:
                raise Denied("aggregate_client_uuid_protocol_requires_migration")
            events, last, count = hashlib.sha256(), 0, 0
            for event in db.execute(
                "SELECT sequence,run_id,kind,data FROM events ORDER BY sequence"
            ):
                events.update(encoded(list(event)) + b"\n")
                last, count = event[0], count + 1
            return {
                "binding": binding,
                "journal_sha256": hashlib.sha256(data).hexdigest(),
                "journal": _client_journal_witness(SimpleNamespace(connection=db)),
                "events": {"last_sequence": last, "rows": count, "sha256": events.hexdigest()},
            }
        finally:
            db.close()


def _source_producer(http, source, source_identity, code_ref, *, historical=False):
    from . import custody

    if not isinstance(source_identity, dict) or set(source_identity) != {
        "automation_id",
        "run_id",
        "attempt_id",
    }:
        raise Denied("source_upgrade_checkpoint_identity_differ")
    writer = custody.context_checked({"project_id": source["project_id"], **source_identity})
    if writer["automation_id"] != source["automation_id"]:
        raise Denied("source_upgrade_checkpoint_owner_differ")
    run, _ = http.request(
        "GET", "/api/automations/" + writer["automation_id"] + "/runs/" + writer["run_id"]
    )
    if historical:
        from . import origin

        original_ref = run.get("code_ref")
        if (
            not isinstance(original_ref, str)
            or not re.fullmatch(r"v[1-9][0-9]*", original_ref)
            or int(original_ref[1:]) > int(code_ref[1:])
        ):
            raise Denied("source_event_original_code_differ")
        path = "/api/automations/" + writer["automation_id"]
        row, _ = http.request("GET", path)
        code, _ = http.request("GET", path + "/code?version=" + original_ref[1:])
        current = code.get("current") or {}
        if (
            row.get("id") != writer["automation_id"]
            or row.get("project_id") != writer["project_id"]
            or row.get("status") != "paused"
            or (row.get("target") or {}).get("kind") != "script"
            or type(current.get("version")) is not int
            or current["version"] != int(original_ref[1:])
            or origin.binding_digest(row, code) != source["approved_digest"]
        ):
            raise Denied("source_event_original_code_differ")
        code_ref = original_ref
    attempts = run.get("attempts") or []
    if (
        run.get("id") != writer["run_id"]
        or run.get("automation_id") != writer["automation_id"]
        or run.get("code_ref") != code_ref
        or run.get("status") not in {"succeeded", "failed", "cancelled"}
        or len(attempts) not in {1, 2}
        or not any(a.get("id") == writer["attempt_id"] for a in attempts)
        or any(a.get("status") not in {"succeeded", "failed", "cancelled"} for a in attempts)
    ):
        raise Denied("source_upgrade_original_producer_differ")
    return {
        "writer": writer,
        "code_ref": code_ref,
        "status": run["status"],
        "attempts_digest": digest(attempts),
    }


def _source_store_unchanged(http, source, store):
    from . import native_state

    owner = {k: source["recovery_store"][k] for k in ("automation_id", "approved_digest")}
    owner["project_id"] = source["project_id"]
    current = native_state.committed(http, owner)
    if current.get("state") != "committed_metadata" or any(
        current.get(k) != store.get(k)
        for k in ("version", "producer_run", "producer_attempt", "code_ref")
    ):
        raise Denied("source_upgrade_store_head_changed")


def capture_source_upgrade(source, policy, authority_project, access):
    from . import native_reply, origin, sources

    source, policy = (json.loads(encoded(x)) for x in (source, policy))
    origin.registered([source], source)
    http = native_reply.JsonHttp(access.origin, access.headers, timeout=3)
    owner = {k: source[k] for k in ("project_id", "automation_id", "approved_digest")}
    version = _idle_for_upgrade(http, owner)
    data, store = sources.read_snapshot(source, http, require_current=True)
    producer = _source_producer(http, source, store.get("source_identity"), "v" + str(version))
    custody = _source_journal_custody(data, policy, authority_project)
    _source_store_unchanged(http, source, store)
    if (
        _idle_for_upgrade(http, owner) != version
        or _source_producer(http, source, store["source_identity"], producer["code_ref"])
        != producer
    ):
        raise Denied("source_upgrade_custody_changed")
    return {
        "schema_version": "aggregate-source-upgrade-capture/v1",
        "server": origin.DEV,
        "source": source,
        "policy_digest": digest(policy),
        "producer": producer,
        "store": store,
        **custody,
        "native_grant": False,
        "executable_migration": False,
    }


def source_upgrade_checked(capture, successor):
    from . import custody, origin

    fields = {
        "schema_version",
        "server",
        "source",
        "policy_digest",
        "producer",
        "store",
        "binding",
        "journal_sha256",
        "journal",
        "events",
        "native_grant",
        "executable_migration",
    }
    if (
        not isinstance(capture, dict)
        or set(capture) != fields
        or len(encoded(capture)) > 65_536
        or capture["schema_version"] != "aggregate-source-upgrade-capture/v1"
        or capture["server"] != origin.DEV
        or capture["native_grant"] is not False
        or capture["executable_migration"] is not False
        or not isinstance(capture["source"], dict)
    ):
        raise Denied("source_upgrade_capture_schema_differ")
    prior = origin.registered([capture["source"]], capture["source"])
    producer, events, store = capture["producer"], capture["events"], capture["store"]
    if (
        any(
            prior[k] != successor[k]
            for k in ("project_id", "automation_id", "recovery_store", "namespace")
        )
        or prior["approved_digest"] == successor["approved_digest"]
        or not isinstance(producer, dict)
        or set(producer) != {"writer", "code_ref", "status", "attempts_digest"}
        or not isinstance(producer["code_ref"], str)
        or not re.fullmatch(r"v[1-9][0-9]*", producer["code_ref"])
        or not isinstance(producer["status"], str)
        or producer["status"] not in {"succeeded", "failed", "cancelled"}
        or any(
            custody.context_checked(producer["writer"])[k] != prior[k]
            for k in ("project_id", "automation_id")
        )
        or not isinstance(events, dict)
        or set(events) != {"last_sequence", "rows", "sha256"}
        or any(type(events[k]) is not int or events[k] < 0 for k in ("last_sequence", "rows"))
        or not isinstance(store, dict)
        or store.get("state") != "captured"
        or store.get("authentication") != "native_committed_archive"
        or store.get("owner") != prior["automation_id"]
        or store.get("store") != prior["recovery_store"]["automation_id"]
        or store.get("source_identity")
        != {k: producer["writer"][k] for k in ("automation_id", "run_id", "attempt_id")}
        or any(
            not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
            for value in (
                capture["policy_digest"],
                capture["journal_sha256"],
                events["sha256"],
                producer["attempts_digest"],
                store.get("checkpoint"),
            )
        )
    ):
        raise Denied("source_upgrade_capture_scope_differ")
    return capture


def _reviewed_source_upgrade(binding, policy, authority_project, source_owner, access, *, original):
    from . import native_execution, native_reply, native_state, origin, sources

    binding = checked(binding, policy, authority_project)
    http = native_reply.JsonHttp(access.origin, access.headers, timeout=3)
    _, metadata, _, _, _, _, _ = native_reply._capture(binding, policy, http)
    _, code = native_state.owner_checked(http, binding["authority"])
    config = json.loads(code["files"].get(native_execution.SETTINGS, "null"))
    if (
        not isinstance(config, dict)
        or set(config) != {"project_id", "policy", "sources"}
        or config["project_id"] != authority_project
        or config["policy"] != policy
    ):
        raise Denied("source_upgrade_authority_registry_differ")
    source = origin.registered(config["sources"], source_owner)
    capture = source_upgrade_checked(source.get("source_upgrade"), source)
    prior = checked(capture["binding"], policy, authority_project)
    authority_plan = native_reply._upgrade_plan(binding, policy, http, metadata)
    if (
        capture["policy_digest"] != digest(policy)
        or any(
            prior["authority"][k] != binding["authority"][k]
            for k in ("project_id", "automation_id")
        )
        or authority_plan["binding"] != prior
    ):
        raise Denied("source_upgrade_authority_scope_differ")
    owner = {k: source[k] for k in ("project_id", "automation_id", "approved_digest")}
    _, source_code = native_state.owner_checked(http, owner)
    if int(capture["producer"]["code_ref"][1:]) >= source_code["version"]:
        raise Denied("source_upgrade_successor_version_differ")
    data, store = sources.read_snapshot(source, http, require_current=True)
    current_custody = _source_journal_custody(data, policy, authority_project)
    captured_store = capture["store"]
    exported = {"version", "producer_run", "producer_attempt"}
    is_original = (
        type(captured_store.get("version")) is int
        and store["version"] >= captured_store["version"]
        and (store["version"] != captured_store["version"] or store == captured_store)
        and {k: v for k, v in store.items() if k not in exported}
        == {k: v for k, v in captured_store.items() if k not in exported}
        and all(current_custody[k] == capture[k] for k in current_custody)
    )
    if is_original:
        if (
            _source_producer(
                http, source, store.get("source_identity"), capture["producer"]["code_ref"]
            )
            != capture["producer"]
        ):
            raise Denied("source_upgrade_original_producer_differ")
    elif original or current_custody["binding"] != binding:
        raise Denied("source_upgrade_original_custody_changed")
    else:
        from . import custody

        if set(store["source_identity"]) != {"automation_id", "run_id", "attempt_id"}:
            raise Denied("source_upgrade_checkpoint_identity_differ")
        writer = custody.context_checked(
            {"project_id": source["project_id"], **store["source_identity"]}
        )
        origin.current_source(
            http, "/api/automations/" + source["automation_id"], source, writer, allow_inactive=True
        )
    _source_store_unchanged(http, source, store)
    if (
        native_state.committed(http, binding["authority"]) != metadata
        or native_state.owner_checked(http, owner)[1] != source_code
    ):
        raise Denied("source_upgrade_original_custody_changed")
    return {
        "capture": capture,
        "source": source,
        "source_code_ref": "v" + str(source_code["version"]),
        "authority": binding,
        "native": metadata,
        "authority_upgrade_plan_digest": digest(authority_plan),
        "authority_code_refs": {
            "previous": authority_plan["native"]["code_ref"],
            "successor": metadata["code_ref"],
        },
        "store": store,
        "original_checkpoint": is_original,
        "native_grant": False,
        "executable_migration": False,
    }, data


def reviewed_source_upgrade(binding, policy, authority_project, source_owner, access):
    result, _ = _reviewed_source_upgrade(
        binding, policy, authority_project, source_owner, access, original=True
    )
    return result


def _migration_executor(http, source, writer, event, *, active=True):
    from . import custody, origin

    writer = custody.context_checked(writer)
    if any(writer[k] != source[k] for k in ("project_id", "automation_id")):
        raise Denied("client_migration_source_owner_differ")
    path = "/api/automations/" + writer["automation_id"]
    code = origin.current_source(http, path, source, writer, allow_inactive=not active)
    run, _ = http.request("GET", path + "/runs/" + writer["run_id"])
    person, item = run.get("started_by") or {}, run.get("item") or {}
    if (
        person.get("kind") != "person"
        or not identity(person.get("id"), "usr")
        or item.get("source") != "manual"
        or (item.get("event") or {}).get("type") != "lap.automation.manual"
        or (item.get("event") or {}).get("data") != event
    ):
        raise Denied("client_migration_requires_native_person_event")
    return {"writer": writer, "person_id": person["id"], "code_ref": "v" + str(code["version"])}


def _migration_maps(journal, capture, successor):
    from . import outbox

    db = journal.connection
    tables = set(capture["journal"]["tables"])
    created = []
    for name, columns in (
        (
            "aggregate_client_binding_anchors",
            "binding_digest TEXT PRIMARY KEY,document TEXT NOT NULL",
        ),
        (
            "aggregate_client_request_bindings",
            "request_digest TEXT PRIMARY KEY,binding_digest TEXT NOT NULL",
        ),
        (
            "aggregate_client_binding_migrations",
            "migration_id TEXT PRIMARY KEY,previous_digest TEXT UNIQUE NOT NULL,"
            "successor_digest TEXT UNIQUE NOT NULL,document TEXT NOT NULL",
        ),
    ):
        if name not in tables:
            created.append(name)
        db.execute("CREATE TABLE IF NOT EXISTS " + name + " (" + columns + ")")
    anchors, mappings = [], []
    for anchor in (capture["binding"], successor):
        wanted = digest(anchor)
        old = db.execute(
            "SELECT document FROM aggregate_client_binding_anchors WHERE binding_digest=?",
            (wanted,),
        ).fetchone()
        if old is None:
            db.execute(
                "INSERT INTO aggregate_client_binding_anchors VALUES(?,?)",
                (wanted, encoded(anchor).decode()),
            )
            anchors.append(wanted)
        elif old[0] != encoded(anchor).decode():
            raise Denied("client_migration_anchor_rebound")
    requests = {}

    def add(root, request, wanted):
        outbox.request_checked(request)
        if request["root"] != root or digest(request) != wanted:
            raise Denied("client_migration_original_request_differ")
        previous = requests.setdefault(request["id"], wanted)
        if previous != wanted:
            raise Denied("client_migration_uuid_rebound")
        row = db.execute(
            "SELECT binding_digest FROM aggregate_client_request_bindings WHERE request_digest=?",
            (wanted,),
        ).fetchone()
        if row is None:
            if db.execute("SELECT 1 FROM aggregate_client_binding_migrations LIMIT 1").fetchone():
                raise Denied("client_migration_historical_request_unmapped")
            db.execute(
                "INSERT INTO aggregate_client_request_bindings VALUES(?,?)",
                (wanted, digest(capture["binding"])),
            )
            mappings.append(wanted)
        elif not db.execute(
            "SELECT 1 FROM aggregate_client_binding_anchors WHERE binding_digest=?", (row[0],)
        ).fetchone():
            raise Denied("client_migration_issued_anchor_missing")

    if "aggregate_client_requests" in tables:
        for wanted, root, raw, request_id in db.execute(
            "SELECT request_digest,root,document,request_id FROM aggregate_client_requests"
        ):
            document = json.loads(raw)
            if document["request_digest"] != wanted or document["request"]["id"] != request_id:
                raise Denied("client_migration_original_request_differ")
            add(root, document["request"], wanted)
    if "aggregate_admission_steps" in tables:
        for root, raw in db.execute("SELECT root,document FROM aggregate_admission_steps"):
            document = json.loads(raw)
            add(
                root,
                {"id": document["request_id"], "root": root, "command": document["command"]},
                document["request_digest"],
            )
    if "aggregate_unsubmitted_requests" in tables:
        for request_id, raw in db.execute(
            "SELECT request_id,document FROM aggregate_unsubmitted_requests"
        ):
            document = json.loads(raw)
            if document["request"]["id"] != request_id:
                raise Denied("client_migration_retired_uuid_differ")
            add(document["request"]["root"], document["request"], document["request_digest"])
    sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()
    return {
        "created_tables": created,
        "added_anchors": anchors,
        "added_requests": mappings,
        "event_sequence": sequence[0] if sequence else None,
    }


def _migration_document(db, successor):
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_client_binding_migrations'"
    ).fetchone():
        return None
    row = db.execute(
        "SELECT document FROM aggregate_client_binding_migrations WHERE successor_digest=?",
        (digest(successor),),
    ).fetchone()
    return json.loads(row[0]) if row else None


def _comparison_event_sequence(db, sequence):
    if next(path for _, name, path in db.execute("PRAGMA database_list") if name == "main"):
        raise Denied("journal_comparison_requires_memory")
    if sequence is None:
        db.execute("DELETE FROM sqlite_sequence WHERE name='events'")
    elif not db.execute(
        "UPDATE sqlite_sequence SET seq=? WHERE name='events'", (sequence,)
    ).rowcount:
        db.execute("INSERT INTO sqlite_sequence VALUES('events',?)", (sequence,))


def _migration_original(journal, document, capture, event_sequence):
    import sqlite3
    from types import SimpleNamespace

    db = sqlite3.connect(":memory:")
    try:
        journal.connection.backup(db)
        following = list(
            db.execute(
                "SELECT run_id,kind,data FROM events WHERE sequence>? ORDER BY sequence",
                (capture["events"]["last_sequence"],),
            )
        )
        recovery = {
            "checkpoint": capture["store"]["checkpoint"],
            "origin": capture["store"]["source_identity"],
        }
        marks = {
            (
                root,
                digest(
                    {
                        "checkpoint": recovery["checkpoint"],
                        "observation_digest": digest(json.loads(raw)),
                    }
                ),
            )
            for root, raw in db.execute(
                "SELECT run_id,data FROM events WHERE kind='migration_reconciliation_observed' "
                "AND sequence<=?",
                (capture["events"]["last_sequence"],),
            )
        }
        marks -= {
            (root, digest(json.loads(raw)))
            for root, raw in db.execute(
                "SELECT run_id,data FROM events WHERE kind='migration_reconciliation_committed' "
                "AND sequence<=?",
                (capture["events"]["last_sequence"],),
            )
        }
        while following:
            root, kind, raw = following[0]
            if kind == "checkpoint_recovered":
                if json.loads(raw) != recovery:
                    raise Denied("client_migration_recovery_origin_differ")
            elif kind == "migration_reconciliation_committed":
                mark = (root, digest(json.loads(raw)))
                if mark not in marks:
                    raise Denied("client_migration_reconciliation_ack_differ")
                marks.remove(mark)
            else:
                break
            following.pop(0)
        if document is None:
            if following:
                raise Denied("client_migration_loaded_journal_changed")
        else:
            marker = {"migration_id": document["migration_id"], "document_digest": digest(document)}
            if (
                not following
                or tuple(following[0][:2])
                != (document["root"], "aggregate_client_binding_migrated")
                or json.loads(following[0][2]) != marker
            ):
                raise Denied("client_migration_marker_differ")
            operation = {"kind": "tick", "run_id": document["root"]}
            if any(
                root != document["root"]
                or kind not in {"effect_attempt", "effect_not_started"}
                or json.loads(data) != {"operation": operation}
                for root, kind, data in following[1:]
            ):
                raise Denied("client_migration_pending_journal_changed")
            undo = document["undo"]
            for wanted in undo["added_requests"]:
                db.execute(
                    "DELETE FROM aggregate_client_request_bindings "
                    "WHERE request_digest=? AND binding_digest=?",
                    (wanted, digest(capture["binding"])),
                )
            for wanted in undo["added_anchors"]:
                db.execute(
                    "DELETE FROM aggregate_client_binding_anchors WHERE binding_digest=?", (wanted,)
                )
            db.execute(
                "DELETE FROM aggregate_client_binding_migrations WHERE migration_id=?",
                (document["migration_id"],),
            )
            allowed = {
                "aggregate_client_binding_anchors",
                "aggregate_client_request_bindings",
                "aggregate_client_binding_migrations",
            }
            for table in undo["created_tables"]:
                if table not in allowed:
                    raise Denied("client_migration_undo_scope_differ")
                db.execute("DROP TABLE " + table)
            db.execute(
                "UPDATE aggregate_client_binding SET document=? WHERE id=1",
                (encoded(capture["binding"]).decode(),),
            )
        db.execute("DELETE FROM events WHERE sequence>?", (capture["events"]["last_sequence"],))
        _comparison_event_sequence(db, event_sequence)
        db.commit()
        if _client_journal_witness(SimpleNamespace(connection=db)) != capture["journal"]:
            raise Denied("client_migration_original_journal_differ")
    finally:
        db.close()


def migrate_client_binding(journal, binding, policy, authority_project, writer, event, access):
    import sqlite3
    import tempfile
    from pathlib import Path
    from uuid import uuid4

    from . import native_reply, native_state

    if (
        not isinstance(event, dict)
        or set(event) != {"action", "operation", "root"}
        or event["action"] != "deliver"
        or event["operation"] != "migrate-client"
        or not root_id(event["root"])
        or journal.connection.in_transaction
    ):
        raise Denied("client_migration_event_differ")
    purposes = [
        e["data"].get("purpose") for e in journal.events(event["root"]) if e["kind"] == "admitted"
    ]
    if purposes not in (["delivery"], ["epic"], ["investigation"]):
        raise Denied("client_migration_root_not_admitted")
    context, native_data = _reviewed_source_upgrade(
        binding, policy, authority_project, writer, access, original=False
    )
    source, capture = context["source"], context["capture"]
    http = native_reply.JsonHttp(access.origin, access.headers, timeout=3)
    approval = _migration_executor(http, source, writer, event)
    document = _migration_document(journal.connection, binding)
    if document is not None:
        if (
            document.get("schema_version") != "aggregate-client-binding-migration/v1"
            or document["previous"] != capture["binding"]
            or document["successor"] != binding
            or document["capture_digest"] != digest(capture)
            or document["source"]
            != {k: source[k] for k in ("project_id", "automation_id", "approved_digest")}
            or document["authority_upgrade_plan_digest"] != context["authority_upgrade_plan_digest"]
            or document["authority_code_refs"] != context["authority_code_refs"]
            or document["root"] != event["root"]
        ):
            raise Denied("client_migration_pending_transition_differ")
        if (
            _migration_executor(http, source, document["approval"]["writer"], event, active=False)
            != document["approval"]
        ):
            raise Denied("client_migration_original_approval_differ")
    with tempfile.TemporaryDirectory(prefix="aggregate-migration-readback-") as temporary:
        path = Path(temporary) / "journal.sqlite"
        path.write_bytes(native_data)
        db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            committed = _migration_document(db, binding)
            row = db.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()
            event_sequence = row[0] if row else None
        finally:
            db.close()
    if committed is not None:
        if (
            document != committed
            or journal.connection.execute(
                "SELECT document FROM aggregate_client_binding WHERE id=1"
            ).fetchone()[0]
            != encoded(binding).decode()
        ):
            raise Denied("client_migration_restore_committed_checkpoint")
        return {
            "state": "checkpointed",
            "duplicate": True,
            "migration_id": document["migration_id"],
            "checkpoint": context["store"]["checkpoint"],
            "native_grant": False,
        }
    if not context["original_checkpoint"]:
        raise Denied("client_migration_native_history_missing")
    if document is None:
        before = _client_journal_witness(journal)
        _migration_original(journal, None, capture, event_sequence)
        with journal.transaction():
            if _client_journal_witness(journal) != before:
                raise Denied("client_migration_loaded_journal_differ")
            undo = _migration_maps(journal, capture, binding)
            document = {
                "schema_version": "aggregate-client-binding-migration/v1",
                "migration_id": str(uuid4()),
                "root": event["root"],
                "previous": capture["binding"],
                "successor": binding,
                "capture_digest": digest(capture),
                "source": {
                    k: source[k] for k in ("project_id", "automation_id", "approved_digest")
                },
                "authority_upgrade_plan_digest": context["authority_upgrade_plan_digest"],
                "authority_code_refs": context["authority_code_refs"],
                "approval": approval,
                "undo": undo,
            }
            journal.connection.execute(
                "INSERT INTO aggregate_client_binding_migrations VALUES(?,?,?,?)",
                (
                    document["migration_id"],
                    digest(capture["binding"]),
                    digest(binding),
                    encoded(document).decode(),
                ),
            )
            changed = journal.connection.execute(
                "UPDATE aggregate_client_binding SET document=? WHERE id=1 AND document=?",
                (encoded(binding).decode(), encoded(capture["binding"]).decode()),
            ).rowcount
            if changed != 1:
                raise Denied("client_migration_anchor_changed")
            journal._event(
                event["root"],
                "aggregate_client_binding_migrated",
                {"migration_id": document["migration_id"], "document_digest": digest(document)},
            )
    else:
        _migration_original(journal, document, capture, event_sequence)
    _migration_executor(http, source, writer, event)
    if native_state.committed(http, binding["authority"]) != context["native"]:
        raise Denied("client_migration_authority_changed")
    native = {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")}
    checkpoint = durable_tick(journal, document["root"], native)
    return {
        "state": "checkpointed",
        "duplicate": False,
        "migration_id": document["migration_id"],
        "checkpoint": checkpoint,
        "native_grant": False,
    }


def client_history_checked(
    connection, current, source, source_code_ref, authority_code_refs, plan_digest
):
    import hashlib

    from . import custody

    row = connection.execute("SELECT document FROM aggregate_client_binding WHERE id=1").fetchone()
    if row is None or row[0] != encoded(current).decode():
        raise Denied("client_history_current_anchor_differ")
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_client_binding_migrations'"
    ).fetchone()
    rows = (
        list(
            connection.execute(
                "SELECT migration_id,previous_digest,successor_digest,document "
                "FROM aggregate_client_binding_migrations"
            )
        )
        if table
        else []
    )
    remaining = {r[0]: r for r in rows}
    target, registry, frames = current, source, []
    source_code, authority_code = source_code_ref, authority_code_refs["successor"]
    while registry.get("source_upgrade") is not None:
        capture = source_upgrade_checked(registry["source_upgrade"], registry)
        matching = [r for r in remaining.values() if r[2] == digest(target)]
        if len(matching) != 1:
            raise Denied("client_history_missing_or_forked_transition")
        row = matching[0]
        document = json.loads(row[3])
        previous = capture["binding"]
        codes = document.get("authority_code_refs") or {}
        approval = document.get("approval") or {}
        scoped = {
            **current,
            "authority": {
                **current["authority"],
                "approved_digest": previous["authority"]["approved_digest"],
            },
        }
        if (
            document.get("schema_version") != "aggregate-client-binding-migration/v1"
            or set(document)
            != {
                "schema_version",
                "migration_id",
                "root",
                "previous",
                "successor",
                "capture_digest",
                "source",
                "authority_upgrade_plan_digest",
                "authority_code_refs",
                "approval",
                "undo",
            }
            or not root_id(document.get("migration_id"))
            or not root_id(document.get("root"))
            or document.get("migration_id") != row[0]
            or row[1] != digest(previous)
            or document.get("previous") != previous
            or previous != scoped
            or previous == target
            or document.get("successor") != target
            or row[3] != encoded(document).decode()
            or previous["epoch"] != current["epoch"]
            or previous["policy_digest"] != current["policy_digest"]
            or capture["policy_digest"] != current["policy_digest"]
            or any(
                previous["authority"][k] != current["authority"][k]
                for k in ("project_id", "automation_id")
            )
            or document.get("capture_digest") != digest(capture)
            or document.get("source")
            != {k: registry[k] for k in ("project_id", "automation_id", "approved_digest")}
            or set(codes) != {"previous", "successor"}
            or codes["successor"] != authority_code
            or any(
                not isinstance(codes[k], str) or not re.fullmatch(r"v[1-9][0-9]*", codes[k])
                for k in codes
            )
            or int(codes["previous"][1:]) >= int(codes["successor"][1:])
            or not identity(approval.get("person_id"), "usr")
            or approval.get("code_ref") != source_code
            or any(
                custody.context_checked(approval["writer"])[k] != registry[k]
                for k in ("project_id", "automation_id")
            )
            or not frames
            and (
                codes != authority_code_refs
                or document.get("authority_upgrade_plan_digest") != plan_digest
            )
        ):
            raise Denied("client_history_transition_differ")
        marker = {"migration_id": row[0], "document_digest": digest(document)}
        events = [
            (seq, json.loads(data))
            for seq, data in connection.execute(
                "SELECT sequence,data FROM events "
                "WHERE run_id=? AND kind='aggregate_client_binding_migrated'",
                (document["root"],),
            )
            if json.loads(data).get("migration_id") == row[0]
        ]
        if (
            len(events) != 1
            or events[0][1] != marker
            or events[0][0] <= capture["events"]["last_sequence"]
        ):
            raise Denied("client_history_transition_marker_differ")
        prefix, count, last = hashlib.sha256(), 0, 0
        for event in connection.execute(
            "SELECT sequence,run_id,kind,data FROM events WHERE sequence<=? ORDER BY sequence",
            (capture["events"]["last_sequence"],),
        ):
            prefix.update(encoded(list(event)) + b"\n")
            count, last = count + 1, event[0]
        if {"last_sequence": last, "rows": count, "sha256": prefix.hexdigest()} != capture[
            "events"
        ]:
            raise Denied("client_history_original_event_prefix_differ")
        for anchor in (previous, target):
            retained = connection.execute(
                "SELECT document FROM aggregate_client_binding_anchors WHERE binding_digest=?",
                (digest(anchor),),
            ).fetchone()
            if retained is None or retained[0] != encoded(anchor).decode():
                raise Denied("client_history_original_anchor_differ")
        if frames and events[0][0] >= frames[-1]["sequence"]:
            raise Denied("client_history_transition_order_differ")
        frames.append({"document": document, "sequence": events[0][0]})
        del remaining[row[0]]
        target, registry = previous, capture["source"]
        source_code, authority_code = capture["producer"]["code_ref"], codes["previous"]
    if remaining:
        raise Denied("client_history_unattributed_transition")
    return frames


def _authorize_client_history(client, access):
    import sqlite3
    import tempfile
    from pathlib import Path

    from . import native_reply, native_state

    http = native_reply.JsonHttp(access.origin, access.headers, timeout=3)
    policy = getattr(client, "policy", None)
    if policy is None:
        from . import native_execution

        _, code = native_state.owner_checked(http, client.binding["authority"])
        config = json.loads(code["files"].get(native_execution.SETTINGS, "null"))
        policy = config["policy"]
    checked(client.binding, policy, client.binding["authority"]["project_id"])
    context, data = _reviewed_source_upgrade(
        client.binding,
        policy,
        client.binding["authority"]["project_id"],
        client.writer,
        access,
        original=False,
    )
    if context["original_checkpoint"]:
        raise Denied("client_history_requires_committed_source_cutover")
    arguments = (
        client.binding,
        context["source"],
        context["source_code_ref"],
        context["authority_code_refs"],
        context["authority_upgrade_plan_digest"],
    )
    frames = client_history_checked(client.journal.connection, *arguments)
    with tempfile.TemporaryDirectory(prefix="aggregate-history-readback-") as temporary:
        path = Path(temporary) / "journal.sqlite"
        path.write_bytes(data)
        db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            if client_history_checked(db, *arguments) != frames:
                raise Denied("client_history_committed_source_differ")
        finally:
            db.close()
    if frames:
        latest = frames[0]["document"]
        event = {"action": "deliver", "operation": "migrate-client", "root": latest["root"]}
        if (
            _migration_executor(
                http, context["source"], latest["approval"]["writer"], event, active=False
            )
            != latest["approval"]
        ):
            raise Denied("client_history_native_approval_differ")
    client.migration_custody = json.loads(
        encoded(
            {
                "source": context["source"],
                "source_code_ref": context["source_code_ref"],
                "authority_code_refs": context["authority_code_refs"],
                "plan_digest": context["authority_upgrade_plan_digest"],
            }
        )
    )
    return (
        {
            "verified": True,
            "transitions": len(frames),
            "native_grant": False,
            "checkpoint": context["store"]["checkpoint"],
            "checkpoint_identity": context["store"]["source_identity"],
        },
        data,
        frames,
    )


def authorize_client_history(client, access):
    result, _, _ = _authorize_client_history(client, access)
    return result


def _client_history(client):
    proof = getattr(client, "migration_custody", None)
    if not isinstance(proof, dict):
        raise Denied("request_binding_requires_authenticated_migration")
    return client_history_checked(
        client.journal.connection,
        client.binding,
        proof["source"],
        proof["source_code_ref"],
        proof["authority_code_refs"],
        proof["plan_digest"],
    )


def issued_binding_at(frames, current, sequence):
    for frame in frames:
        if sequence >= frame["sequence"]:
            return frame["document"]["successor"]
    return frames[-1]["document"]["previous"] if frames else current


def _request_issued_at(connection, root, wanted):
    from . import outbox

    found = []
    for sequence, kind, raw in connection.execute(
        "SELECT sequence,kind,data FROM events WHERE run_id=? AND kind IN "
        "('aggregate_command_intent','aggregate_admission_step','aggregate_admission_generation') "
        "ORDER BY sequence",
        (root,),
    ):
        document = json.loads(raw)
        if kind == "aggregate_admission_generation":
            document = document["following"]
        if document.get("request_digest") != wanted:
            continue
        request = (
            document.get("request")
            if kind == "aggregate_command_intent"
            else {"id": document["request_id"], "root": root, "command": document["command"]}
        )
        outbox.request_checked(request)
        if request["root"] != root or digest(request) != wanted:
            raise Denied("request_binding_creation_event_differ")
        found.append(sequence)
    if not found:
        raise Denied("request_binding_creation_event_missing")
    return min(found)


def request_history_binding(connection, current, frames, root, wanted):
    row = connection.execute(
        "SELECT binding_digest FROM aggregate_client_request_bindings WHERE request_digest=?",
        (wanted,),
    ).fetchone()
    if row is None:
        raise Denied("request_binding_original_unmapped")
    anchor = connection.execute(
        "SELECT document FROM aggregate_client_binding_anchors WHERE binding_digest=?", (row[0],)
    ).fetchone()
    if anchor is None:
        raise Denied("request_binding_original_anchor_missing")
    binding = json.loads(anchor[0])
    if digest(binding) != row[0] or binding != issued_binding_at(
        frames, current, _request_issued_at(connection, root, wanted)
    ):
        raise Denied("request_binding_issued_interval_differ")
    return binding


def ack_submission_target(client, access, ack, native_run, item_id):
    import sqlite3
    import tempfile
    from pathlib import Path

    from . import acks

    acks.checked(ack)
    root, wanted = ack["request"]["root"], digest(ack["request"])
    _, data, frames = _authorize_client_history(client, access)
    query = (
        "SELECT root,document,state,item_id,native_run FROM aggregate_client_ack_intents "
        "WHERE request_digest=?"
    )
    local = client.journal.connection.execute(query, (wanted,)).fetchone()
    if local is None or local[0] != root or local[2] != 1:
        raise Denied("ack_history_original_intent_missing")
    document = json.loads(local[1])
    if (
        document.get("ack") != ack
        or (local[4] is not None and local[4] != native_run)
        or (local[3] is not None and local[3] != item_id)
    ):
        raise Denied("ack_history_native_identity_differ")
    if local[3] is None and local[4] is None:
        raise Denied("ack_history_native_identity_unknown")
    events = [
        sequence
        for sequence, raw in client.journal.connection.execute(
            "SELECT sequence,data FROM events WHERE run_id=? AND kind='aggregate_ack_intent'",
            (root,),
        )
        if json.loads(raw) == document
    ]
    with tempfile.TemporaryDirectory(prefix="aggregate-ack-history-") as temporary:
        path = Path(temporary) / "journal.sqlite"
        path.write_bytes(data)
        db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            native = db.execute(query, (wanted,)).fetchone()
            if native is None or tuple(native) != tuple(local):
                raise Denied("ack_history_requires_committed_original_intent")
            native_events = [
                sequence
                for sequence, raw in db.execute(
                    "SELECT sequence,data FROM events WHERE run_id=? "
                    "AND kind='aggregate_ack_intent'",
                    (root,),
                )
                if json.loads(raw) == document
            ]
            if events != native_events:
                raise Denied("ack_history_committed_intent_event_differ")
        finally:
            db.close()
    if len(events) != 1:
        raise Denied("ack_history_original_intent_ambiguous")
    target = issued_binding_at(frames, client.binding, events[0])
    code_ref = (
        client.migration_custody["authority_code_refs"]["successor"]
        if target == client.binding
        else None
    )
    for frame in frames:
        transition = frame["document"]
        for side in ("previous", "successor"):
            if transition[side] == target:
                observed = transition["authority_code_refs"][side]
                if code_ref is not None and code_ref != observed:
                    raise Denied("ack_history_target_code_ambiguous")
                code_ref = observed
    if code_ref is None:
        raise Denied("ack_history_target_code_missing")
    return {
        "authority_binding": target,
        "code_ref": code_ref,
        "intent_sequence": events[0],
        "native_grant": False,
    }


def reader_history(reader, http):
    if has_client_history(reader.journal.connection):
        if http is None:
            raise Denied("historical_receipt_requires_native_source_access")
        authorize_client_history(reader, http)
    return reader


def has_client_history(connection):
    return bool(
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='aggregate_client_binding_migrations'"
        ).fetchone()
        and connection.execute(
            "SELECT 1 FROM aggregate_client_binding_migrations LIMIT 1"
        ).fetchone()
    )


def native_client_history(connection, policy, authority_binding, source, source_code_ref, http):
    from . import native_reply

    if any(v is None for v in (policy, authority_binding, source, source_code_ref, http)):
        raise Denied("source_migration_context_missing")
    row = connection.execute("SELECT document FROM aggregate_client_binding WHERE id=1").fetchone()
    if row is None:
        raise Denied("source_migration_current_anchor_missing")
    current = checked(json.loads(row[0]), policy, authority_binding["project_id"])
    if current["authority"] != authority_binding:
        raise Denied("source_migration_current_authority_differ")
    _, metadata, _, _, _, _, _ = native_reply._capture(current, policy, http)
    plan = native_reply._upgrade_plan(current, policy, http, metadata)
    return client_history_checked(
        connection,
        current,
        source,
        source_code_ref,
        {"previous": plan["native"]["code_ref"], "successor": metadata["code_ref"]},
        digest(plan),
    )


def barrier_binding(connection, sequence, history=None):
    row = connection.execute("SELECT document FROM aggregate_client_binding WHERE id=1").fetchone()
    if row is None:
        raise Denied("barrier_current_anchor_missing")
    current = json.loads(row[0])
    if has_client_history(connection):
        if not history:
            raise Denied("barrier_requires_authenticated_migration")
        return issued_binding_at(history, current, sequence)
    if history:
        raise Denied("barrier_history_without_migration")
    return current


def local_client_history(client):
    _current_binding(client)
    return _client_history(client) if has_client_history(client.journal.connection) else None


def source_event_history(journal, access, policy, authority_project, pin, writer, root, event):
    from types import SimpleNamespace

    row = journal.connection.execute(
        "SELECT document FROM aggregate_client_binding WHERE id=1"
    ).fetchone()
    if row is None:
        raise Denied("source_event_current_anchor_missing")
    current = checked(json.loads(row[0]), policy, authority_project)
    reader = SimpleNamespace(journal=journal, binding=current, writer=writer, policy=policy)
    _, _, frames = _authorize_client_history(reader, access)
    original = journal.connection.execute(
        "SELECT run_id,kind,data FROM events WHERE sequence=?", (event["sequence"],)
    ).fetchone()
    if original is None or (original[0], original[1], json.loads(original[2])) != (
        root,
        event["kind"],
        event["data"],
    ):
        raise Denied("source_event_original_differ")
    registry = reader.migration_custody["source"]

    def source_pin(source):
        return {
            "schema_version": "aggregate-source-pin/v1",
            **{k: source[k] for k in ("project_id", "automation_id", "approved_digest")},
            "policy_digest": digest(policy),
        }

    if pin == source_pin(registry):
        return False
    for frame in frames:
        capture = source_upgrade_checked(registry["source_upgrade"], registry)
        if pin == source_pin(capture["source"]):
            if (
                frame["document"]["capture_digest"] != digest(capture)
                or event["sequence"] > capture["events"]["last_sequence"]
            ):
                raise Denied("source_event_outside_captured_prefix")
            identity = {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")}
            producer = _source_producer(
                access,
                capture["source"],
                identity,
                capture["producer"]["code_ref"],
                historical=writer != capture["producer"]["writer"],
            )
            if producer["writer"] != writer:
                raise Denied("source_event_writer_differ")
            if writer == capture["producer"]["writer"] and producer != capture["producer"]:
                raise Denied("source_event_captured_producer_differ")
            return True
        registry = capture["source"]
    raise Denied("source_event_not_in_approved_history")


def _migration_import_witness(journal, native_data, actual, store):
    import sqlite3
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace

    witness = _client_journal_witness(journal)
    if witness == actual["journal"]:
        return witness
    db = sqlite3.connect(":memory:")
    try:
        journal.connection.backup(db)
        suffix = list(
            db.execute(
                "SELECT kind,data FROM events WHERE sequence>? ORDER BY sequence",
                (actual["events"]["last_sequence"],),
            )
        )
        expected = {"checkpoint": store["checkpoint"], "origin": store["source_identity"]}
        if not suffix or any(
            kind != "checkpoint_recovered" or json.loads(data) != expected for kind, data in suffix
        ):
            raise Denied("migration_restore_journal_is_not_current_native_custody")
        with tempfile.TemporaryDirectory(prefix="migration-import-readback-") as temporary:
            path = Path(temporary) / "native.sqlite3"
            path.write_bytes(native_data)
            native = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
            try:
                sequence = native.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name='events'"
                ).fetchone()
            finally:
                native.close()
        db.execute("DELETE FROM events WHERE sequence>?", (actual["events"]["last_sequence"],))
        _comparison_event_sequence(db, sequence[0] if sequence is not None else None)
        db.commit()
        witness = _client_journal_witness(SimpleNamespace(connection=db))
        if witness != actual["journal"]:
            raise Denied("migration_restore_journal_is_not_current_native_custody")
        return witness
    finally:
        db.close()


def migration_restore_checked(journal, binding, policy, authority_project, writer, event, access):
    from . import native_reply

    if (
        journal.connection.in_transaction
        or set(event) != {"action", "operation", "root"}
        or event.get("action") != "deliver"
        or event.get("operation") != "migrate-client"
        or not root_id(event.get("root"))
    ):
        raise Denied("migration_restore_requires_exact_idle_manual_event")
    purposes = [
        e["data"].get("purpose") for e in journal.events(event["root"]) if e["kind"] == "admitted"
    ]
    if purposes not in (["delivery"], ["epic"], ["investigation"]):
        raise Denied("migration_restore_root_not_admitted")
    context, native_data = _reviewed_source_upgrade(
        binding, policy, authority_project, writer, access, original=False
    )
    http = native_reply.JsonHttp(access.origin, access.headers, timeout=3)
    approval = _migration_executor(http, context["source"], writer, event)
    actual = _source_journal_custody(native_data, policy, authority_project)
    witness = _migration_import_witness(journal, native_data, actual, context["store"])
    migration_id = None
    if not context["original_checkpoint"]:
        frames = client_history_checked(
            journal.connection,
            binding,
            context["source"],
            context["source_code_ref"],
            context["authority_code_refs"],
            context["authority_upgrade_plan_digest"],
        )
        if not frames or frames[0]["document"]["root"] != event["root"]:
            raise Denied("migration_restore_committed_transition_differ")
        migration_id = frames[0]["document"]["migration_id"]
    return {
        "schema_version": "aggregate-migration-restore/v1",
        "checkpoint_identity": context["store"]["source_identity"],
        "root": event["root"],
        "source": {
            k: context["source"][k] for k in ("project_id", "automation_id", "approved_digest")
        },
        "approval": approval,
        "checkpoint": context["store"]["checkpoint"],
        "journal": witness,
        "capture_digest": digest(context["capture"]),
        "migration_id": migration_id,
        "external_effects_reconciled": False,
        "native_grant": False,
        "journal_mutated": False,
    }


def migration_import_checked(journal, access, migration, checkpoint, value, attempts, receipt=None):
    proof = migration_restore_checked(journal, access=access, **migration)
    if proof["checkpoint"] != checkpoint or proof["checkpoint_identity"] != value["identity"]:
        raise Denied("migration_import_snapshot_is_not_current_native_custody")
    if receipt is not None:
        expected = {
            "migration_custody": proof,
            "external_effects_reconciled": False,
            "external_mutations": 0,
            "automation_id": value["identity"]["automation_id"],
            "run_id": value["identity"]["run_id"],
            "attempt_ids": [a["id"] for a in attempts],
            "checkpoint": checkpoint,
            "root": value["operation"]["run_id"],
            "config_digest": value["config_digest"],
            "workers": [],
            "broker": None,
            "continuations": [],
        }
        if receipt != expected:
            raise Denied("migration_import_receipt_differ")
    return proof

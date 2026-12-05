"""Read-only source-intent validation; not a native grant or persistence adapter."""

import hashlib
import json
import re
import sqlite3
import tempfile
from pathlib import Path
from uuid import UUID, uuid5

from .commands import command_checked
from .ledger import Denied, digest, encoded, root_id

DEV = "https://agentic-platform.infrateam-dev.xyz"


def binding_digest(row, code):
    return digest(
        {k: row.get(k) for k in ("project_id", "status", "target", "triggers", "limits")}
        | {"files": code.get("current", {}).get("files")}
    )


def budget_action(epoch, root, original):
    if (
        not root_id(root)
        or not isinstance(original, str)
        or not re.fullmatch(r"[a-f0-9]{64}", original)
    ):
        raise Denied("invalid_source_action_digest")
    return str(uuid5(UUID(epoch), root + ":" + original))


def canonical_epic(connection, root):
    tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    candidates = set()
    if (
        "epics" in tables
        and connection.execute("SELECT 1 FROM epics WHERE run_id=?", (root,)).fetchone()
    ):
        candidates.add(root)
    if "epic_nodes" in tables:
        candidates.update(
            r[0]
            for r in connection.execute(
                "SELECT epic_id FROM epic_nodes WHERE run_id=?",
                (root,),
            )
        )
    if "ticket_claims" in tables:
        claim = connection.execute(
            "SELECT document FROM ticket_claims WHERE run_id=?",
            (root,),
        ).fetchone()
        if claim and json.loads(claim[0]).get("epic"):
            candidates.add(json.loads(claim[0])["epic"])
    if any(not root_id(epic) for epic in candidates) or len(candidates) > 1:
        raise Denied("source_epic_identity_differ")
    return next(iter(candidates), None)


def current_source(http, path, source, origin, *, allow_inactive=False):
    row, _ = http.request("GET", path)
    code, _ = http.request("GET", path + "/code")
    current = code.get("current") or {}
    if (
        row.get("id") != origin["automation_id"]
        or row.get("project_id") != origin["project_id"]
        or row.get("status") != "paused"
        or row.get("target", {}).get("kind") != "script"
        or type(current.get("version")) is not int
        or binding_digest(row, code) != source["approved_digest"]
    ):
        raise Denied("source_code_or_scope_changed")
    native, _ = http.request("GET", path + "/runs/" + origin["run_id"])
    attempts = native.get("attempts") or []
    if allow_inactive:
        if (
            native.get("id") != origin["run_id"]
            or native.get("automation_id") != origin["automation_id"]
            or native.get("code_ref") != "v" + str(current["version"])
            or native.get("status") not in {"running", "succeeded", "failed", "cancelled"}
            or len(attempts) not in {1, 2}
            or not any(a.get("id") == origin["attempt_id"] for a in attempts)
        ):
            raise Denied("source_denial_origin_not_correlated")
        return current
    if (
        native.get("id") != origin["run_id"]
        or native.get("automation_id") != origin["automation_id"]
        or row.get("running_run_id") != origin["run_id"]
        or native.get("status") != "running"
        or native.get("code_ref") != "v" + str(current["version"])
        or len(attempts) not in {1, 2}
        or attempts[-1].get("id") != origin["attempt_id"]
        or attempts[-1].get("status") != "running"
        or attempts[-1].get("n") != len(attempts)
        or (
            len(attempts) == 2
            and (
                attempts[0].get("status") != "failed"
                or attempts[0].get("reason") != "executor_lost"
            )
        )
    ):
        raise Denied("source_native_attempt_is_not_current")
    return current


def registered(sources, owner):
    """The actor and readonly preflight use one exact registration contract."""
    if not isinstance(sources, list) or any(not isinstance(s, dict) for s in sources):
        raise Denied("source_registry_differ")
    matches = [
        s
        for s in sources
        if s.get("automation_id") == owner["automation_id"]
        and s.get("project_id") == owner["project_id"]
    ]
    if len(matches) != 1:
        raise Denied("source_not_uniquely_registered")
    source = matches[0]
    if (
        set(source) - {"job_abandonment_guard", "write_abandonment_guard", "source_upgrade"}
        != {
            "automation_id",
            "project_id",
            "approved_digest",
            "recovery_store",
            "namespace",
            "repositories",
        }
        or source["namespace"] != "delivery"
        or source["recovery_store"].get("owner") != owner["automation_id"]
        or not isinstance(source["repositories"], dict)
        or (
            "job_abandonment_guard" in source
            and source["job_abandonment_guard"]
            != {
                "schema_version": "aggregate-job-abandonment/v1",
                "approved_digest": source["approved_digest"],
            }
        )
        or (
            "write_abandonment_guard" in source
            and source["write_abandonment_guard"]
            != {
                "schema_version": "aggregate-write-retirement/v1",
                "approved_digest": source["approved_digest"],
            }
        )
    ):
        raise Denied("source_registry_differ")
    if "source_upgrade" in source:
        from . import bindings

        bindings.source_upgrade_checked(source["source_upgrade"], source)
    return source


def authorize(
    command,
    policy,
    sources,
    http,
    read_snapshot,
    authority_binding,
    *,
    request=None,
    _ack=None,
    denial_only=False,
):
    command = json.loads(encoded(command_checked(command)))
    if request is not None:
        from . import outbox

        request = json.loads(encoded(outbox.request_checked(request)))
        if request["command"] != command:
            raise Denied("source_request_command_differ")
    policy, sources = json.loads(encoded(policy)), json.loads(encoded(sources))
    if command["operation"] == "stop" and not (denial_only or _ack is not None):
        raise Denied("operator_command_requires_native_person_gate")
    if getattr(http, "origin", None) != DEV:
        raise Denied("source_authorization_is_dev_only")
    origin = _ack["origin"] if _ack is not None else command["origin"]
    if any(origin[k] != command["origin"][k] for k in ("automation_id", "project_id")):
        raise Denied("ack_source_owner_differ")
    source = registered(sources, origin)
    path = "/api/automations/" + origin["automation_id"]
    current = current_source(http, path, source, origin, allow_inactive=denial_only)
    strict = command["operation"] == "absent_job" or (
        command["operation"] == "settle_write" and command["arguments"]["outcome"] == "absent"
    )
    data, evidence = read_snapshot(source, require_current=True)
    if (
        not isinstance(data, bytes)
        or not isinstance(evidence, dict)
        or evidence.get("state") != "captured"
        or evidence.get("store") != source["recovery_store"]["automation_id"]
        or evidence.get("owner") != source["automation_id"]
        or not isinstance(evidence.get("checkpoint"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", evidence["checkpoint"])
    ):
        raise Denied("source_has_no_verified_committed_journal")
    with tempfile.TemporaryDirectory(prefix="aggregate-source-") as temporary:
        target = Path(temporary) / "source.sqlite"
        target.write_bytes(data)
        connection = sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            from . import bindings

            tables = {
                r[0]
                for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if not {"aggregate_client_binding", "aggregate_client_requests"} <= tables:
                raise Denied("source_client_protocol_not_initialized")
            row = connection.execute(
                "SELECT document FROM aggregate_client_binding WHERE id=1"
            ).fetchone()
            if row is None:
                raise Denied("source_authority_binding_missing")
            anchor = bindings.checked(json.loads(row[0]), policy, authority_binding["project_id"])
            if anchor["authority"] != authority_binding:
                raise Denied("source_authority_binding_differ")
            root, sequence = intent(
                connection,
                command,
                policy,
                source,
                request=request,
                scope_only=denial_only or _ack is not None,
            )
            if denial_only:
                if request is None or _ack is not None:
                    raise Denied("source_denial_requires_original_request")
                for table in ("aggregate_client_observations", "aggregate_client_ack_intents"):
                    if (
                        connection.execute(
                            "SELECT 1 FROM sqlite_master WHERE name=?", (table,)
                        ).fetchone()
                        and connection.execute(
                            "SELECT 1 FROM " + table + " WHERE request_digest=?", (digest(request),)
                        ).fetchone()
                    ):
                        raise Denied("source_denial_original_reply_already_observed")
            from . import settlements

            if denial_only:
                settlement = None
            elif _ack is not None:
                from . import acks

                acks.source_checked(
                    connection,
                    _ack,
                    policy,
                    authority_binding,
                    source=source,
                    source_code_ref="v" + str(current["version"]),
                    http=http,
                )
                settlement = None
            else:
                settlement = settlements.checked(
                    connection,
                    command,
                    root,
                    sequence,
                    source,
                    http,
                    policy=policy,
                    authority_binding=authority_binding,
                    source_code_ref="v" + str(current["version"]),
                )
        finally:
            connection.close()
    after = current_source(http, path, source, origin, allow_inactive=denial_only)
    if after != current:
        raise Denied("source_code_moved_during_authorization")
    return {
        "denial_only": denial_only,
        "origin": dict(origin),
        "root": root,
        "intent_sequence": sequence,
        "request_digest": digest(request if request is not None else command),
        "request": request,
        "policy_digest": digest(policy),
        "source_checkpoint": evidence,
        "settlement_evidence": settlement,
        "requires_current_source_head": True,
        "strict_negative": strict if _ack is None else False,
        "job_abandonment_guard": source.get("job_abandonment_guard"),
        "write_abandonment_guard": source.get("write_abandonment_guard"),
        **({"ack": _ack} if _ack is not None else {}),
        "command": command,
        "authority_binding": dict(authority_binding),
        "source_journal_digest": hashlib.sha256(data).hexdigest(),
        "native_grant": False,
    }


def intent(connection, command, policy, source, *, request=None, scope_only=False):
    wanted = digest(request if request is not None else command)
    payload = "request" if request is not None else "command"
    expected = request if request is not None else command
    rows = connection.execute(
        "SELECT sequence,run_id,data FROM events WHERE kind='aggregate_command_intent' "
        "ORDER BY sequence DESC"
    )
    matches = []
    for sequence, root, data in rows:
        value = json.loads(data)
        if isinstance(value, dict) and value.get("request_digest") == wanted:
            matches.append((sequence, root, value))
    if not matches:
        raise Denied("source_command_intent_missing")
    sequence, root, value = matches[0]
    if (
        not root_id(root)
        or set(value)
        != {"request_digest", payload, "policy_digest", "config_digest", "action_digest"}
        or value[payload] != expected
        or value["policy_digest"] != digest(policy)
        or request is not None
        and request["root"] != root
    ):
        raise Denied("source_command_intent_differ")
    if any((r != root or v != value) for _, r, v in matches):
        raise Denied("source_command_intent_ambiguous")
    admitted = [
        json.loads(r[0]).get("purpose")
        for r in connection.execute(
            "SELECT data FROM events WHERE run_id=? AND kind='admitted'", (root,)
        )
    ]
    if len(admitted) != 1 or admitted[0] not in {"delivery", "epic", "investigation"}:
        raise Denied("source_root_is_not_canonical_admission")
    row = connection.execute(
        "SELECT repository,config_digest FROM runs WHERE id=?", (root,)
    ).fetchone()
    if (
        not row
        or not isinstance(row[1], str)
        or not re.fullmatch(r"[a-f0-9]{64}", row[1])
        or value["config_digest"] != row[1]
        or row[0] not in source["repositories"]
    ):
        raise Denied("source_admission_scope_differ")
    repo = source["repositories"][row[0]]
    if type(repo) is not int or repo <= 0:
        raise Denied("source_repository_identity_differ")
    if scope_only:
        return _held(connection, root, wanted, value, sequence, request, current=False)
    op, arguments = command["operation"], command["arguments"]
    target_root = arguments.get("root", arguments.get("request", {}).get("root"))
    if target_root is not None and target_root != root:
        raise Denied("source_command_root_differ")
    job = arguments.get("job") or (arguments.get("identity") if op == "submit_job" else None)
    if job is not None:
        worker = connection.execute(
            "SELECT source_id,repository,config_digest FROM runs WHERE id=?", (job,)
        ).fetchone()
        purposes = [
            json.loads(r[0]).get("purpose")
            for r in connection.execute(
                "SELECT data FROM events WHERE run_id=? AND kind='admitted'", (job,)
            )
        ]
        if (
            not worker
            or not isinstance(worker[0], str)
            or not worker[0].startswith(root + ":")
            or tuple(worker[1:]) != tuple(row)
            or purposes != ["delivery_worker"]
        ):
            raise Denied("source_job_does_not_belong_to_root")
        parts = worker[0].split(":")[1:]
        stage = (
            parts[2]
            if parts[0] == "epic" and len(parts) >= 3
            else parts[1]
            if len(parts) >= 2
            else None
        )
        budget_stage = {
            "validating": "validation",
            "reviewing": "review",
            "plan_review": "review",
            "investigation_review": "review",
            "planning": "work",
            "implementing": "work",
            "fixing": "work",
            "assessing": "work",
            "researching": "work",
            "synthesizing": "work",
        }.get(stage)
        if "stage" in arguments and arguments["stage"] != budget_stage:
            raise Denied("source_quality_stage_relabelled")
    action = arguments.get("action") or (
        arguments.get("identity") if op == "submit_write" else None
    )
    if action is not None:
        if action != budget_action(policy["epoch"], root, value["action_digest"]):
            raise Denied("source_action_identity_differ")
    elif value["action_digest"] is not None:
        raise Denied("source_unexpected_action_identity")
    if op == "reserve":
        domains = {"global", "project:" + source["project_id"], "repository:" + str(repo)}
        epic = canonical_epic(connection, root)
        if epic:
            if not root_id(epic):
                raise Denied("source_epic_identity_differ")
            domains.add("epic:" + epic)
        if set(arguments["request"]["domains"]) != domains:
            raise Denied("source_budget_domains_differ")
    return _held(connection, root, wanted, value, sequence, request)


def _held(connection, root, wanted, value, sequence, request, *, current=True):
    latest = connection.execute(
        "SELECT sequence FROM events WHERE run_id=? AND kind='aggregate_command_intent' "
        "ORDER BY sequence DESC LIMIT 1",
        (root,),
    ).fetchone()
    if current and (latest is None or latest[0] != sequence):
        raise Denied("source_command_is_not_current")
    held = connection.execute(
        "SELECT root,document,state FROM aggregate_client_requests WHERE request_digest=?",
        (wanted,),
    ).fetchone()
    if held is None or held[0] != root or held[2] != 1 or held[1] != encoded(value).decode():
        raise Denied("source_command_has_no_current_submission_hold")
    if request is not None:
        columns = {r[1] for r in connection.execute("PRAGMA table_info(aggregate_client_requests)")}
        if "request_id" not in columns:
            raise Denied("source_client_request_uuid_protocol_missing")
        ids = connection.execute(
            "SELECT request_digest,root,document FROM aggregate_client_requests WHERE request_id=?",
            (request["id"],),
        ).fetchall()
        if ids != [(wanted, root, encoded(value).decode())]:
            raise Denied("source_request_uuid_is_not_unique")
    return root, sequence


def fence(authorization, policy, sources, http, read_snapshot):
    """Final negative-fact recheck; SDK must hold source intent until reply commits."""
    if not authorization.get("requires_current_source_head"):
        return
    if authorization.get("denial_only"):
        raise Denied("denial_scope_cannot_authorize_effect")
    if authorization.get("ack") is not None:
        latest = authorize_ack(
            authorization["ack"],
            policy,
            sources,
            http,
            read_snapshot,
            authorization["authority_binding"],
        )
        if any(
            latest[k] != authorization[k]
            for k in (
                "root",
                "intent_sequence",
                "request_digest",
                "ack",
                "policy_digest",
            )
        ):
            raise Denied("source_ack_changed_before_preparation")
        return
    permanent_job = (authorization.get("settlement_evidence") or {}).get(
        "kind"
    ) == "source_job_permanent_absence" and authorization.get("job_abandonment_guard") is not None
    permanent_write = (authorization.get("settlement_evidence") or {}).get(
        "kind"
    ) == "source_write_permanent_absence" and authorization.get(
        "write_abandonment_guard"
    ) is not None
    if not authorization["strict_negative"] or permanent_job or permanent_write:
        latest = authorize(
            authorization["command"],
            policy,
            sources,
            http,
            read_snapshot,
            authorization["authority_binding"],
            request=authorization.get("request"),
        )
        if any(
            latest[k] != authorization[k]
            for k in ("root", "intent_sequence", "request_digest", "policy_digest")
        ):
            raise Denied("source_current_hold_changed_before_preparation")
        if permanent_job and any(
            latest[k] != authorization[k] for k in ("settlement_evidence", "job_abandonment_guard")
        ):
            raise Denied("source_job_abandonment_changed_before_settlement")
        if permanent_write and any(
            latest[k] != authorization[k]
            for k in ("settlement_evidence", "write_abandonment_guard")
        ):
            raise Denied("source_write_retirement_changed_before_settlement")
        return
    origin = authorization["origin"]
    source = next(
        s
        for s in sources
        if s["automation_id"] == origin["automation_id"] and s["project_id"] == origin["project_id"]
    )
    path = "/api/automations/" + origin["automation_id"]
    current_source(http, path, source, origin)
    data, evidence = read_snapshot(source, require_current=True)
    if (
        evidence != authorization["source_checkpoint"]
        or hashlib.sha256(data).hexdigest() != authorization["source_journal_digest"]
    ):
        raise Denied("source_checkpoint_changed_before_settlement")
    current_source(http, path, source, origin)


def authorize_ack(ack, policy, sources, http, read_snapshot, authority_binding):
    from . import acks

    ack = json.loads(encoded(acks.checked(ack)))
    request = ack["request"]
    return authorize(
        request["command"],
        policy,
        sources,
        http,
        read_snapshot,
        authority_binding,
        request=request,
        _ack=ack,
    )

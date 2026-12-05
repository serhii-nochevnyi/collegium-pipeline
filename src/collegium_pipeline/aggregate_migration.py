import json
import re
import sqlite3
import tempfile
from pathlib import Path

from .domain import PolicyError, digest

MARKER = "COLLEGIUM_MIGRATION_NOT_STARTED="


def preflight(context, data, binding, writer, event, http):
    from scripts.aggregate import bindings
    from scripts.aggregate.ledger import Denied

    approval = bindings._migration_executor(http, context["source"], writer, event)
    with tempfile.TemporaryDirectory(prefix="migration-eligibility-") as temporary:
        path = Path(temporary) / "snapshot.sqlite3"
        path.write_bytes(data)
        db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            purposes = [
                json.loads(raw).get("purpose")
                for (raw,) in db.execute(
                    "SELECT data FROM events WHERE run_id=? AND kind='admitted' ORDER BY sequence",
                    (event["root"],),
                )
            ]
            document = bindings._migration_document(db, binding)
        finally:
            db.close()
    reason = (
        "root_not_admitted"
        if purposes not in (["delivery"], ["epic"], ["investigation"])
        else "committed_root_differs"
        if document is not None and document["root"] != event["root"]
        else None
    )
    if reason is None:
        return
    print(
        MARKER
        + json.dumps(
            {
                "schema_version": "migration-not-started/v1",
                "writer": writer,
                "code_ref": approval["code_ref"],
                "event_digest": digest(event),
                "source_digest": context["source"]["approved_digest"],
                "checkpoint": context["store"]["checkpoint"],
                "reason": reason,
                "external_mutations": 0,
            },
            sort_keys=True,
        ),
        flush=True,
    )
    raise Denied("client_migration_" + reason)


def migrate_cloud(event, state, config, environ, http, *, profiles=None):
    from pathlib import Path

    from collegium_pipeline.cloud_hooks import cloud_identity, save_no_dispatch
    from collegium_pipeline.delivery import serial_lock
    from collegium_pipeline.recovery import (
        Checkpoints,
        WriteAhead,
        intended_execution,
        recovery_owner,
        restore_checkpoint,
    )
    from collegium_pipeline.store import Journal
    from collegium_pipeline.transport import JsonHttp
    from scripts.aggregate import bindings, origin
    from scripts.aggregate.controller import settings_checked
    from scripts.aggregate.ledger import Denied, root_id

    opened = False
    try:
        if (
            set(event) != {"action", "operation", "root"}
            or event.get("action") != "deliver"
            or event.get("operation") != "migrate-client"
            or not root_id(event.get("root"))
        ):
            raise Denied("migration_requires_exact_manual_event")
        settings = settings_checked(config)
        key = environ.get("PIPELINE_CONTROL_KEY")
        if not isinstance(key, str) or not key:
            raise Denied("migration_requires_project_vault_key")
        http = http or JsonHttp(config["server"], {"X-Api-Key": key})
        if http.origin != origin.DEV:
            raise Denied("migration_requires_dev")
        identity = cloud_identity(environ)
        recovery_owner(config, identity)
        writer = {"project_id": config["project_id"], **identity}
        binding = bindings.from_environment(
            environ, settings["policy"], settings["authority_project"]
        )
        execution, state = intended_execution(config), Path(state)
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with serial_lock(state / "journal.sqlite3"):
            context, native_data = bindings._reviewed_source_upgrade(
                binding,
                settings["policy"],
                settings["authority_project"],
                writer,
                http,
                original=False,
            )
            if not bindings._store_profile_matches(context["source"], execution, http):
                raise Denied("migration_recovery_store_differ")
            preflight(context, native_data, binding, writer, event, http)
            opened = True
            store = Checkpoints(execution, http, key)
            if not (state / "journal.sqlite3").exists():
                restore_checkpoint(
                    execution,
                    state,
                    store,
                    http,
                    None,
                    profiles=profiles,
                    current_identity=identity,
                    migration={
                        "binding": binding,
                        "policy": settings["policy"],
                        "authority_project": settings["authority_project"],
                        "writer": writer,
                        "event": event,
                    },
                )
            journal = Journal(state / "journal.sqlite3")
            try:
                journal.before_effect = WriteAhead(
                    execution, journal, state / "artifacts", store, identity, profiles=profiles
                ).save
                result = bindings.migrate_client_binding(
                    journal,
                    binding,
                    settings["policy"],
                    settings["authority_project"],
                    writer,
                    event,
                    http,
                )
            finally:
                journal.close()
        print(
            "COLLEGIUM_MIGRATION_RESULT="
            + json.dumps(
                {
                    **result,
                    "external_effects_reconciled": False,
                    "delivery_resume_requires_reconciliation": True,
                }
            )
        )
        return 0
    finally:
        if not opened:
            save_no_dispatch(state, environ)


def rejection(run, event, frame):
    try:
        receipts = [
            json.loads(line[len(MARKER) :])
            for line in run.get("output_tail", "").splitlines()
            if line.startswith(MARKER)
        ]
    except (TypeError, ValueError, AttributeError) as exc:
        raise PolicyError("Recovery migration pre-write output is malformed") from exc
    approval = frame["approval"]["writer"]
    attempts = run.get("attempts") or []
    if (
        run.get("status") != "failed"
        or any(a.get("status") != "failed" for a in attempts)
        or len(receipts) != len(attempts)
        or not receipts
    ):
        raise PolicyError("Recovery migration rejection lacks native pre-write receipts")
    found = set()
    for receipt in receipts:
        if not isinstance(receipt, dict) or not isinstance(receipt.get("writer"), dict):
            raise PolicyError("Recovery migration pre-write receipt is not an object")
        writer = receipt["writer"]
        attempt = writer.get("attempt_id")
        if (
            set(receipt)
            != {
                "schema_version",
                "writer",
                "code_ref",
                "event_digest",
                "source_digest",
                "checkpoint",
                "reason",
                "external_mutations",
            }
            or receipt["schema_version"] != "migration-not-started/v1"
            or writer
            != {
                "project_id": approval["project_id"],
                "automation_id": run["automation_id"],
                "run_id": run["id"],
                "attempt_id": attempt,
            }
            or not isinstance(attempt, str)
            or attempt not in {a["id"] for a in attempts}
            or attempt in found
            or receipt["code_ref"] != run["code_ref"]
            or receipt["source_digest"] != frame["source"]["approved_digest"]
            or receipt["event_digest"] != digest(event)
            or not isinstance(receipt["reason"], str)
            or receipt["reason"] not in {"root_not_admitted", "committed_root_differs"}
            or receipt["external_mutations"] != 0
            or not isinstance(receipt["checkpoint"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", receipt["checkpoint"])
        ):
            raise PolicyError("Recovery migration pre-write receipt differs")
        found.add(attempt)
    return {"requested_root": event["root"], "receipt_digest": digest(receipts)}

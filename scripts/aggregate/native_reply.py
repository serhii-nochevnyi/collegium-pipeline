"""Read exact retained replies through the caller's own native Viewer access.

No authority secret is copied. TLS native archive/approved successful producer
authenticates these bytes; structural frame parsing alone never authenticates
anything. Observation is not first consumption, an ACK or permission to submit.
"""

import json
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

from . import bindings, custody, native_state, outbox, sources, state_file
from .ledger import Denied, digest, encoded
from .transport import JsonHttp


def _json(raw):
    value = json.loads(raw)
    if encoded(value) != raw:
        raise Denied("reply_noncanonical_part")
    return value


def _signed(raw, fields):
    """Check shape ONLY, under already authenticated native archive custody."""
    value = _json(raw)
    if (
        not isinstance(value, dict)
        or set(value) != {"body", "mac"}
        or not isinstance(value["mac"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", value["mac"])
        or not isinstance(value["body"], dict)
        or set(value["body"]) != fields
    ):
        raise Denied("reply_part_schema")
    return value["body"]


def _archive(path):
    with tarfile.open(path) as archive:
        members = archive.getmembers()
        if (
            len(members) != 1
            or members[0].name != state_file.NAME
            or not members[0].isfile()
            or not 0 < members[0].size <= state_file.MAX_FILE
        ):
            raise Denied("reply_native_archive_schema")
        return archive.extractfile(members[0]).read(state_file.MAX_FILE + 1)


def _original_run(http, path, writer, code_ref, request):
    run, _ = http.request("GET", path + "/runs/" + writer["run_id"])
    attempts, item = run.get("attempts") or [], run.get("item") or {}
    if (
        run.get("id") != writer["run_id"]
        or run.get("automation_id") != writer["automation_id"]
        or run.get("status") != "succeeded"
        or run.get("code_ref") != code_ref
        or not attempts
        or attempts[-1].get("id") != writer["attempt_id"]
        or attempts[-1].get("status") != "succeeded"
        or not attempts[-1].get("ended_at")
        or not native_state.item_identity(item.get("id"))
        or run.get("item_id") != item["id"]
        or item.get("automation_id") != writer["automation_id"]
        or item.get("source") != "manual"
        or (item.get("event") or {}).get("type") != "lap.automation.manual"
        or (item.get("event") or {}).get("data")
        != {"action": "aggregate", "operation": "command", "request": request}
    ):
        raise Denied("reply_original_run_differ")
    return item["id"]


def read(binding, policy, authority_project, http, request):
    """GET-only observation of one exact current retained result; no raw-byte input.

    Unknown, missing, failed and changed evidence all remain HOLD. Callers must
    durably record observation before any ACK and separately enforce one-time
    consumption/current ledger constraints before any external effect.
    """
    binding = bindings.checked(binding, policy, authority_project)
    request = json.loads(encoded(outbox.request_checked(request)))
    # Construct our compiled strict transport; an existing controller HTTP
    # instance may predate curl hardening. Copy only its same-server access.
    http = JsonHttp(http.origin, http.headers, timeout=3)
    try:
        return _read(binding, policy, http, request)
    except Denied:
        raise
    except (
        RuntimeError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        tarfile.TarError,
        subprocess.SubprocessError,
    ) as error:
        raise Denied("reply_native_observation_unavailable") from error


def _capture(binding, policy, http):
    owner = binding["authority"]
    metadata = native_state.committed(http, owner)
    if metadata["state"] != "committed_metadata":
        raise Denied("reply_no_committed_history")
    path = "/api/automations/" + owner["automation_id"]
    with tempfile.TemporaryDirectory(prefix="aggregate-reply-") as temporary:
        archive = Path(temporary) / "state.tar"
        sources.download_archive(http, path, metadata["version"], archive)
        blob = _archive(archive)
    header, parts = state_file._frame(blob)
    frame = header["body"]
    producer = {
        "project_id": owner["project_id"],
        "automation_id": owner["automation_id"],
        "run_id": metadata["producer_run"],
        "attempt_id": metadata["producer_attempt"],
    }
    if frame["context"] != producer or frame["policy_digest"] != digest(policy):
        raise Denied("reply_native_archive_producer_differ")
    checkpoint = _signed(
        parts["checkpoint"],
        {
            "schema_version",
            "policy_digest",
            "context",
            "parent",
            "snapshot",
        },
    )
    if (
        checkpoint["schema_version"] != "aggregate-checkpoint/v1"
        or checkpoint["context"] != producer
        or checkpoint["policy_digest"] != digest(policy)
    ):
        raise Denied("reply_checkpoint_scope_differ")
    snapshot = custody.checked(checkpoint["snapshot"], policy)
    records = _json(parts["responses"])
    if not isinstance(records, list):
        raise Denied("reply_responses_schema")
    return owner, metadata, path, parts, records, snapshot, state_file.sha(blob)


def _read(binding, policy, http, request):
    owner, metadata, path, parts, records, snapshot, archive_sha = _capture(binding, policy, http)
    # Approved authority code validates signatures/credit on every commit. Here
    # additionally fence exact identity in the bytes retrieved via native TLS.
    retained = outbox.lookup(records, request)
    if retained is None:
        raise Denied("reply_not_retained")
    raw = retained["receipt"].encode()
    receipt = _signed(
        raw,
        {
            "schema_version",
            "request_digest",
            "policy_digest",
            "producer",
            "checkpoint",
            "result",
            "requires_native_commit",
        },
    )
    writer = custody.context_checked(receipt["producer"])
    if (
        receipt["schema_version"] != "aggregate-command/v1"
        or receipt["request_digest"] != digest(request["command"])
        or receipt["policy_digest"] != digest(policy)
        or receipt["requires_native_commit"] is not True
        or any(writer[k] != owner[k] for k in ("project_id", "automation_id"))
    ):
        raise Denied("reply_original_receipt_scope_differ")
    item_id = _original_run(http, path, writer, metadata["code_ref"], request)
    if native_state.committed(http, owner) != metadata:
        raise Denied("reply_native_state_changed")
    return {
        "request": request,
        "receipt": retained["receipt"],
        "receipt_digest": state_file.sha(raw),
        "snapshot": snapshot,
        "producer_item": item_id,
        "native": metadata,
        "archive_sha256": archive_sha,
        "authentication": "native_committed_archive",
        "native_grant": False,
    }


def confirm_ack(binding, policy, authority_project, http, ack, observed_version):
    """Current approved archive proves removal AFTER our durable prior observation.

    This is exact ACK-effect evidence, NOT evidence an external effect ran. Under
    the pinned entry only authenticated ACK removes a retained result; the source
    keeps its unique root hold until this completes. No new request may be issued
    on that root meanwhile. Original observed version and intent come from the
    source journal, never task data. Missing/empty history is not confirmation.
    """
    from . import acks

    binding = bindings.checked(binding, policy, authority_project)
    ack = acks.checked(ack)
    if type(observed_version) is not int or observed_version < 1:
        raise Denied("ack_observed_version_differ")
    http = JsonHttp(http.origin, http.headers, timeout=3)
    try:
        owner, metadata, _, _, records, _, archive_sha = _capture(binding, policy, http)
        if metadata["version"] <= observed_version:
            raise Denied("ack_native_commit_not_newer")
        if any(r["request"]["root"] == ack["request"]["root"] for r in records):
            raise Denied("ack_reply_still_retained")
        if native_state.committed(http, owner) != metadata:
            raise Denied("ack_native_state_changed")
        return {
            "ack_id": ack["id"],
            "request_digest": digest(ack["request"]),
            "receipt_digest": ack["receipt_digest"],
            "native": metadata,
            "archive_sha256": archive_sha,
            "native_grant": False,
        }
    except Denied:
        raise
    except (
        RuntimeError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        tarfile.TarError,
        subprocess.SubprocessError,
    ) as error:
        raise Denied("ack_native_observation_unavailable") from error


def terminal_ack_not_applied(
    binding, policy, authority_project, http, ack, native_run, item_id=None, *, observed_version
):
    """Positive terminal-run + exact current retained-reply proof, GET-only.

    A timeout, missing run, queued/running run or unknown identity is not proof.
    Native item/run facts are checked separately from the current archive's
    successful producer; a failed ACK attempt never proves a paid effect absent.
    """
    from . import acks

    binding = bindings.checked(binding, policy, authority_project)
    ack = acks.checked(ack)
    if type(observed_version) is not int or observed_version < 1:
        raise Denied("ack_observed_version_differ")
    if (
        native_run is not None
        and not native_state.identity(native_run, "run")
        or item_id is not None
        and not native_state.item_identity(item_id)
        or native_run is None
        and item_id is None
    ):
        raise Denied("ack_terminal_native_identity_missing")
    http = JsonHttp(http.origin, http.headers, timeout=3)
    try:
        path, code = native_state.owner_checked(http, binding["authority"])
        if native_run is None:
            history, _ = http.request("GET", path + "/runs?limit=32")
            candidates = history.get("runs")
            if not isinstance(candidates, list) or len(candidates) > 32:
                raise Denied("ack_terminal_history_differ")
            matches = []
            for candidate in candidates:
                identity = candidate.get("id") if isinstance(candidate, dict) else None
                if not native_state.identity(identity, "run"):
                    raise Denied("ack_terminal_history_differ")
                detail, _ = http.request("GET", path + "/runs/" + identity)
                if detail.get("item_id") == item_id:
                    matches.append(identity)
            if len(matches) != 1:
                raise Denied("ack_terminal_item_run_not_unique")
            native_run = matches[0]

        def terminal():
            run, _ = http.request("GET", path + "/runs/" + native_run)
            attempts, item = run.get("attempts") or [], run.get("item") or {}
            if (
                run.get("id") != native_run
                or run.get("automation_id") != binding["authority"]["automation_id"]
                or run.get("status") not in {"succeeded", "failed", "cancelled"}
                or not run.get("ended_at")
                or run.get("code_ref") != "v" + str(code["version"])
                or not attempts
                or not native_state.identity(attempts[-1].get("id"), "att")
                or attempts[-1].get("status") != run["status"]
                or not attempts[-1].get("ended_at")
                or not native_state.item_identity(item.get("id"))
                or run.get("item_id") != item["id"]
                or item_id is not None
                and item["id"] != item_id
                or item.get("automation_id") != binding["authority"]["automation_id"]
                or item.get("source") != "manual"
                or (item.get("event") or {}).get("type") != "lap.automation.manual"
                or (item.get("event") or {}).get("data")
                != {"action": "aggregate", "operation": "ack", "ack": ack}
            ):
                raise Denied("ack_native_run_not_exact_terminal")
            return {
                "run_id": native_run,
                "item_id": item["id"],
                "attempt_id": attempts[-1]["id"],
                "status": run["status"],
                "ended_at": run["ended_at"],
            }

        first = terminal()
        reply = _read(binding, policy, http, ack["request"])
        if reply["receipt_digest"] != ack["receipt_digest"]:
            raise Denied("ack_terminal_reply_differ")
        if reply["native"]["version"] < observed_version or (
            first["status"] == "succeeded" and reply["native"]["version"] <= observed_version
        ):
            raise Denied("ack_terminal_native_version_regressed")
        if terminal() != first or native_state.owner_checked(http, binding["authority"])[1] != code:
            raise Denied("ack_terminal_evidence_changed")
        return {
            "ack_id": ack["id"],
            "request_digest": digest(ack["request"]),
            "receipt_digest": ack["receipt_digest"],
            "terminal": first,
            "native": reply["native"],
            "archive_sha256": reply["archive_sha256"],
            "native_grant": False,
        }
    except Denied:
        raise
    except (
        RuntimeError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        tarfile.TarError,
        subprocess.SubprocessError,
    ) as error:
        raise Denied("ack_terminal_evidence_unavailable") from error


def current_permit(binding, policy, authority_project, http, request, receipt, observed_version):
    """Current unresolved first SUBMIT permit, not a cached-response grant."""
    from . import receipts

    binding = bindings.checked(binding, policy, authority_project)
    request = outbox.request_checked(request)
    command = request["command"]
    if command["operation"] not in {"submit_job", "submit_write"}:
        raise Denied("consumption_requires_submit_permit")
    if not isinstance(receipt, str) or type(observed_version) is not int or observed_version < 1:
        raise Denied("consumption_original_observation_differ")
    http = JsonHttp(http.origin, http.headers, timeout=3)
    try:
        owner, metadata, _, parts, _, snapshot, archive_sha = _capture(binding, policy, http)
        if metadata["version"] < observed_version:
            raise Denied("consumption_native_version_regressed")
        if snapshot["authority_control"][0][2] != 0:
            raise Denied("consumption_authority_stopped")
        identity = (command["operation"], command["arguments"]["identity"])
        if receipts.identities(snapshot).get(identity) != (request["root"], 2):
            raise Denied("consumption_permit_not_unresolved")
        registry = _json(parts["registry"])
        if not isinstance(registry, list):
            raise Denied("consumption_registry_schema")
        exact = [
            r
            for r in registry
            if r
            == {
                "root": request["root"],
                "command": command,
                "receipt": receipt,
            }
        ]
        if len(exact) != 1:
            raise Denied("consumption_original_permit_not_current")
        body = _signed(
            receipt.encode(),
            {
                "schema_version",
                "request_digest",
                "policy_digest",
                "producer",
                "checkpoint",
                "result",
                "requires_native_commit",
            },
        )
        writer = custody.context_checked(body["producer"])
        if (
            body["schema_version"] != "aggregate-command/v1"
            or body["request_digest"] != digest(command)
            or body["policy_digest"] != digest(policy)
            or body["requires_native_commit"] is not True
            or any(writer[k] != owner[k] for k in ("project_id", "automation_id"))
            or body["result"]
            != {
                "status": "prepared",
                "value": {
                    "status": 2,
                    "may_submit": True,
                    "must_reconcile": False,
                },
            }
        ):
            raise Denied("consumption_not_original_first_permit")
        if native_state.committed(http, owner) != metadata:
            raise Denied("consumption_native_state_changed")
        return {
            "root": request["root"],
            "kind": identity[0],
            "identity": identity[1],
            "receipt_digest": state_file.sha(receipt.encode()),
            "native": metadata,
            "archive_sha256": archive_sha,
            "native_grant": False,
        }
    except Denied:
        raise
    except (
        RuntimeError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        tarfile.TarError,
        subprocess.SubprocessError,
    ) as error:
        raise Denied("consumption_current_permit_unavailable") from error

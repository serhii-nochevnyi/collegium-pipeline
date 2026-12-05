"""Read exact retained replies through the caller's own native Viewer access."""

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


def response_producers(http, path, records, current_code):
    """Capture exact retained-response provenance, not a historical-code grant."""
    if not isinstance(records, list) or len(records) > outbox.SLOTS:
        raise Denied("upgrade_response_provenance_capacity")
    result = {}
    for record in records:
        request = outbox.request_checked(record["request"])
        raw = record["receipt"].encode()
        body = _json(raw)["body"]
        writer = custody.context_checked(body["producer"])
        run, _ = http.request("GET", path + "/runs/" + writer["run_id"])
        code = run.get("code_ref")
        if (
            not isinstance(code, str)
            or not re.fullmatch(r"v[1-9][0-9]*", code)
            or int(code[1:]) > int(current_code[1:])
            or body["request_digest"] != digest(request["command"])
            or body["requires_native_commit"] is not True
        ):
            raise Denied("upgrade_response_producer_differ")
        _original_run(http, path, writer, code, request)
        witness = {"producer": writer, "code_ref": code, "request_digest": digest(request)}
        receipt_digest = state_file.sha(raw)
        if receipt_digest in result and result[receipt_digest] != witness:
            raise Denied("upgrade_response_producer_collision")
        result[receipt_digest] = witness
    return result


def _upgrade_plan(binding, policy, http, metadata):
    """Use approved upgrade code and its genuinely committed successor state."""
    from . import native_execution

    owner = binding["authority"]
    path, code = native_state.owner_checked(http, owner)
    plan = json.loads(code["files"].get(native_execution.UPGRADE, "null"))
    if (
        not isinstance(plan, dict)
        or set(plan) != native_execution.UPGRADE_FIELDS | {"receipt_producers"}
        or plan.get("schema_version") != "aggregate-upgrade-capture/v2"
        or not isinstance(plan["receipt_producers"], dict)
        or not isinstance(metadata, dict)
        or type(metadata.get("version")) is not int
    ):
        raise Denied("reply_no_reviewed_upgrade_lineage")
    prior = bindings.checked(plan["binding"], policy, owner["project_id"])
    expected = plan["native"]
    if (
        not isinstance(expected, dict)
        or any(prior["authority"][k] != owner[k] for k in ("project_id", "automation_id"))
        or prior["authority"]["approved_digest"] == owner["approved_digest"]
        or plan["policy_digest"] != digest(policy)
        or plan["server"] != binding["server"]
        or plan["native_grant"] is not False
        or plan["executable_migration"] is not False
        or expected.get("owner") != prior["authority"]
        or expected.get("state") != "committed_metadata"
        or expected.get("native_grant") is not False
        or type(expected.get("version")) is not int
        or not 1 <= expected["version"] < metadata["version"]
        or not isinstance(expected.get("code_ref"), str)
        or not re.fullmatch(r"v[1-9][0-9]*", expected["code_ref"])
        or int(expected["code_ref"][1:]) >= code["version"]
        or metadata.get("code_ref") != "v" + str(code["version"])
    ):
        raise Denied("reply_upgrade_lineage_scope_differ")
    return plan


def _historical_reply_code(binding, policy, http, metadata, request, retained):
    plan = _upgrade_plan(binding, policy, http, metadata)
    raw = retained["receipt"].encode()
    producer = _json(raw)["body"]["producer"]
    witness = plan["receipt_producers"].get(state_file.sha(raw))
    if (
        not isinstance(witness, dict)
        or set(witness) != {"producer", "code_ref", "request_digest"}
        or witness["producer"] != producer
        or witness["request_digest"] != digest(request)
        or not isinstance(witness["code_ref"], str)
        or not re.fullmatch(r"v[1-9][0-9]*", witness["code_ref"])
        or int(witness["code_ref"][1:]) > int(plan["native"]["code_ref"][1:])
    ):
        raise Denied("reply_upgrade_receipt_lineage_differ")
    return witness["code_ref"]


def read(binding, policy, authority_project, http, request):
    """GET-only observation of one exact current retained result; no raw-byte input."""
    binding = bindings.checked(binding, policy, authority_project)
    request = json.loads(encoded(outbox.request_checked(request)))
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
    try:
        item_id = _original_run(http, path, writer, metadata["code_ref"], request)
    except Denied as error:
        if str(error) != "reply_original_run_differ":
            raise
        historical_code = _historical_reply_code(binding, policy, http, metadata, request, retained)
        item_id = _original_run(http, path, writer, historical_code, request)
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
    """Current approved archive proves removal AFTER our durable prior observation."""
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
    binding,
    policy,
    authority_project,
    http,
    ack,
    native_run,
    item_id=None,
    *,
    observed_version,
    source_client=None,
):
    """Positive terminal-run + exact current retained-reply proof, GET-only."""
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

        expected_code, historical_target = "v" + str(code["version"]), None
        original_run, _ = http.request("GET", path + "/runs/" + native_run)
        if original_run.get("code_ref") != expected_code:
            if (
                source_client is None
                or source_client.binding != binding
                or source_client.policy != policy
            ):
                raise Denied("ack_historical_target_not_authenticated")
            historical_target = bindings.ack_submission_target(
                source_client, http, ack, native_run, item_id
            )
            expected_code = historical_target["code_ref"]

        def terminal():
            run, _ = http.request("GET", path + "/runs/" + native_run)
            attempts, item = run.get("attempts") or [], run.get("item") or {}
            if (
                run.get("id") != native_run
                or run.get("automation_id") != binding["authority"]["automation_id"]
                or run.get("status") not in {"succeeded", "failed", "cancelled"}
                or not run.get("ended_at")
                or run.get("code_ref") != expected_code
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
            **({"historical_target": historical_target} if historical_target is not None else {}),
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

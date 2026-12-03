"""Read-only original helper proof; no live Controller, root registration or POST."""

import json
import re
from types import SimpleNamespace

from collegium_pipeline.config import config_digest
from collegium_pipeline.native_broker import MARKER, mutation_request

from . import consumption, origin, writes
from .ledger import Denied, digest


def queued_receipts(transport, events, cutoff, requests):
    """Normalize a genuine saved queue receipt; never invent a started event."""
    queued = [
        e
        for e in events
        if e["sequence"] > cutoff
        and e["kind"] == "broker_rpc_queued"
        and e["data"]["key"] in requests
    ]
    if len(queued) != 1 or queued[0]["data"].get("causal_receipt") is not True:
        return []
    queue = queued[0]
    rid = transport.assigned_run(queue["data"]["item_id"], True)
    native, _ = transport.http.request("GET", transport.path + "/runs/" + rid)
    if (
        native.get("id") != rid
        or native.get("automation_id") != transport.binding["automation_id"]
        or native.get("item_id") != queue["data"]["item_id"]
        or (native.get("item") or {}).get("id") != queue["data"]["item_id"]
    ):
        return []
    return [{**queue, "data": {**queue["data"], "remote_run": rid}, "native": native}]


def verify(
    config,
    journal,
    transport,
    operation,
    observed=None,
    *,
    namespace_authority=None,
    integration_actions=None,
    publication_authority=None,
    target_actions=None,
):
    from .controller import settings_checked

    settings = settings_checked(config)
    root = operation["run_id"]
    expected_config = config
    if target_actions is not None:
        from collegium_pipeline.aggregate_targets import request as target_request

        target_request(config, journal, operation, target_actions)
        expected_config = target_actions.transport_config
    elif publication_authority is not None:
        from .broker_http import final_request

        final_request(config, journal, operation, publication_authority)
        expected_config = publication_authority.transport_config
    elif operation.get("operation") == "epic_integration":
        from collegium_pipeline.namespace_client import role_config

        expected_config = role_config(config, "integration")
    if (
        journal.get(root)["config_digest"] != config_digest(config)
        or transport.config != expected_config
    ):
        raise Denied("broker_observation_frozen_config_differ")
    original = writes.identity(root, operation)
    db = journal.connection
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"aggregate_client_binding", "aggregate_permit_consumptions"} <= tables:
        raise Denied("broker_observation_has_no_consumed_permit")
    binding = json.loads(
        db.execute("SELECT document FROM aggregate_client_binding WHERE id=1").fetchone()[0]
    )
    if (
        binding["policy_digest"] != digest(settings["policy"])
        or binding["epoch"] != settings["policy"]["epoch"]
        or binding["authority"]["project_id"] != settings["authority_project"]
    ):
        raise Denied("broker_observation_policy_binding_differ")
    action = origin.budget_action(binding["epoch"], root, original)
    row = db.execute(
        "SELECT document FROM aggregate_permit_consumptions "
        "WHERE kind='submit_write' AND identity=?",
        (action,),
    ).fetchone()
    if row is None:
        raise Denied("broker_observation_has_no_consumed_permit")
    claim = json.loads(row[0])
    bound = claim["binding"]
    if (
        bound["root"] != root
        or bound["operation_digest"] != digest(operation)
        or bound["binding_digest"] != digest(binding)
    ):
        raise Denied("broker_observation_consumption_differ")
    reader = SimpleNamespace(journal=journal, binding=binding, writer=claim["source"])
    _, receipt = consumption._observed(reader, root, bound["request_digest"])
    if receipt["request"]["command"]["operation"] != "submit_write" or receipt["request"][
        "command"
    ]["arguments"] != {"identity": action}:
        raise Denied("broker_observation_original_request_differ")
    from collegium_pipeline.namespace_client import role_for_config

    role = role_for_config(config)
    if target_actions is not None:
        from collegium_pipeline.aggregate_targets import request as target_request

        request, writer = target_request(config, journal, operation, target_actions)
        if any(writer[k] != claim["source"][k] for k in ("automation_id", "run_id", "attempt_id")):
            raise Denied("target_original_consumed_writer_differ")
    elif publication_authority is not None:
        from .broker_http import final_request

        request, writer = final_request(config, journal, operation, publication_authority)
        if any(writer[k] != claim["source"][k] for k in ("automation_id", "run_id", "attempt_id")):
            raise Denied("final_original_consumed_writer_differ")
    elif operation.get("operation") == "epic_integration":
        from .broker_http import integration_request

        request = integration_request(config, journal, operation, integration_actions)
        writer = request["payload"]["body"]["native_identity"]
        if any(writer[k] != claim["source"][k] for k in ("automation_id", "run_id", "attempt_id")):
            raise Denied("integration_original_consumed_writer_differ")
    elif role == "child":
        from .broker_http import namespace_request

        request = namespace_request(config, journal, operation, namespace_authority)
        writer = request["payload"]["body"]["native_identity"]
        if any(writer[k] != claim["source"][k] for k in ("automation_id", "run_id", "attempt_id")):
            raise Denied("namespace_original_consumed_writer_differ")
    elif role is not None:
        raise Denied("namespace_observation_role_not_integrated")
    else:
        request = mutation_request(
            config["repository"], operation["operation"], operation["payload"]
        )
    key = digest(request)
    events = journal.events(root)
    intents = [
        e["data"]
        for e in events
        if e["kind"] == "broker_rpc_intent" and e["data"].get("key") == key
    ]
    prior = [
        e["data"]
        for e in events
        if e["kind"] == "broker_rpc_started" and e["data"].get("key") == key
    ]
    queued = [
        e["data"]
        for e in events
        if e["kind"] == "broker_rpc_queued" and e["data"].get("key") == key
    ]
    if not intents or any(
        e["kind"] == "aggregate_broker_prepost_refused" and e["data"].get("key") == key
        for e in events
    ):
        raise Denied("broker_observation_has_no_original_submission")
    run = prior[-1]["remote_run"] if prior and prior[-1].get("causal_receipt") is True else None
    if queued and queued[-1].get("causal_receipt") is True:
        assigned = transport.assigned_run(queued[-1]["item_id"], True)
        if run is not None and run != assigned:
            raise Denied("broker_observation_original_receipts_differ")
        run = assigned
    if not isinstance(run, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run):
        raise Denied("broker_original_receipt_requires_reconciliation")
    transport.scope()
    row, _ = transport.http.request("GET", transport.path + "/runs/" + run)
    intent = intents[-1]
    if (
        row.get("id") != run
        or row.get("automation_id") != transport.binding["automation_id"]
        or row.get("status") != "succeeded"
        or row.get("output_cut") is not False
        or row.get("code_ref") != intent.get("approved_code_ref")
        or digest((row.get("item") or {}).get("event", {}).get("data")) != intent.get("wire_digest")
    ):
        raise Denied("broker_observation_original_producer_differ")
    lines = [
        line[len(MARKER) :]
        for line in row.get("output_tail", "").splitlines()
        if line.startswith(MARKER)
    ]
    if len(lines) != 1:
        raise Denied("broker_observation_original_result_missing")
    value = json.loads(lines[0])
    if (
        value.get("request_digest") != key
        or type(value.get("status")) is not int
        or not 200 <= value["status"] < 300
    ):
        raise Denied("broker_observation_original_result_differ")
    body = value.get("body")
    if not isinstance(body, dict):
        raise Denied("broker_observation_typed_result_missing")
    kind, payload = operation["operation"], operation["payload"]
    if target_actions is not None:
        from collegium_pipeline.aggregate_targets import result as target_result

        expected = target_result(target_actions, body)
    elif kind == "epic_integration":
        action = payload["action"]
        expected_ref = integration_actions.policy["integration_branch"]
        if action["kind"] == "refresh":
            expected_ref = (
                "collegium/"
                + integration_actions.document()["nodes"][action["child_key"]]["run_id"]
            )
        if (
            body.get("ref") != expected_ref
            or not isinstance(body.get("sha"), str)
            or not re.fullmatch(r"[a-f0-9]{40}", body["sha"])
        ):
            raise Denied("integration_original_typed_result_differ")
        if action["kind"] == "ensure" and body["sha"] != action["target_head"]:
            raise Denied("integration_original_seed_differ")
        expected = {"ref": expected_ref, "sha": body["sha"]}
        if action["kind"] == "probe":
            pr = body.get("pr")
            state = "closed" if action["operation"] == "close" else "open"
            if (
                not isinstance(pr, dict)
                or type(pr.get("number")) is not int
                or pr["number"] <= 0
                or not isinstance(pr.get("node_id"), str)
                or not pr["node_id"]
                or body.get("state") != state
            ):
                raise Denied("integration_original_probe_result_differ")
            if (
                body["sha"] != action["head"]
                or action["operation"] == "close"
                and pr != action["pr"]
            ):
                raise Denied("integration_original_probe_identity_differ")
            expected.update(pr=pr, state=state)
    elif kind == "branch":
        sha = (body.get("object") or {}).get("sha")
        if body.get("ref") != payload["ref"] or sha != payload["sha"]:
            raise Denied("broker_observation_branch_result_differ")
        expected = {"branch": payload["ref"].removeprefix("refs/heads/"), "head": sha}
    elif kind == "commit":
        sha = (body.get("commit") or {}).get("oid")
        if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}", sha):
            raise Denied("broker_observation_commit_result_missing")
        expected = {"head": sha, "parent": payload["expectedHeadOid"]}
    elif kind == "pr":
        if (
            type(body.get("number")) is not int
            or body["number"] <= 0
            or any(not isinstance(body.get(k), str) or not body[k] for k in ("node_id", "html_url"))
        ):
            raise Denied("broker_observation_pr_result_missing")
        expected = {"number": body["number"], "node_id": body["node_id"], "url": body["html_url"]}
    elif kind in {"draft", "ready"}:
        pr = body.get("pullRequest")
        if (
            not isinstance(pr, dict)
            or pr.get("id") != payload["pullRequestId"]
            or pr.get("isDraft") is not (kind == "draft")
        ):
            raise Denied("broker_observation_pr_mode_result_differ")
        expected = {"draft": kind == "draft"}
    else:
        raise Denied("broker_observation_operation_not_integrated")
    if observed is not None and (
        not isinstance(observed, dict) or any(observed.get(k) != v for k, v in expected.items())
    ):
        raise Denied("broker_observation_provider_result_differ")
    return {
        "kind": "original_native_broker",
        "run_id": run,
        "request_digest": key,
        "result": expected,
    }

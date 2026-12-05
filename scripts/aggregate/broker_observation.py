"""Read-only original helper proof; no live Controller, root registration or POST."""

import json
import re
from types import SimpleNamespace

from collegium_pipeline.config import config_digest
from collegium_pipeline.integration_refusals import queued_receipts as queued_receipts
from collegium_pipeline.native_broker import MARKER, mutation_request

from . import bindings, consumption, origin, writes
from .ledger import Denied, digest


def assigned_mutation(config, journal, http, profiles, through, root, item, key, artifacts):
    from collegium_pipeline.aggregate_recovery_reads import queued_read_run, target_actions
    from collegium_pipeline.domain import PolicyError, digest
    from collegium_pipeline.native_broker import binding_matches
    from collegium_pipeline.recovery import root_profile
    from collegium_pipeline.store import Journal
    from collegium_pipeline.transport import RemoteError

    queued = set(item) == {"key", "item_id", "causal_receipt"}
    remote_run = item.get("remote_run")
    if (
        item.get("causal_receipt") is not True
        or not queued
        and (
            set(item) != {"key", "remote_run", "mutation", "causal_receipt"}
            or item["mutation"] is not True
            or not isinstance(remote_run, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", remote_run)
        )
    ):
        raise PolicyError("Recovery mutation assignment differs")
    prefix = Journal(":memory:")
    try:
        journal.connection.backup(prefix.connection)
        prefix.connection.execute("DELETE FROM events WHERE sequence>?", (through,))
        profile = root_profile(config, prefix, root, profiles)
        if "aggregate_admission" not in profile:
            raise PolicyError("Recovery assignment needs its aggregate source checkpoint")
        events = prefix.events(root)
        queues = [
            e
            for e in events
            if e["kind"] == "broker_rpc_queued" and e["data"].get("key") == item["key"]
        ]
        intents = [
            e
            for e in events
            if e["kind"] == "broker_rpc_intent" and e["data"].get("key") == item["key"]
        ]
        if (
            not intents
            or queued
            and queues
            or queues
            and intents[-1]["sequence"] >= queues[-1]["sequence"]
        ):
            raise PolicyError("Recovery mutation lacks its original committed intent")
        queue = item if queued else queues[-1]["data"] if queues else None
        intent = intents[-1]["data"]
        if (
            queue is not None
            and (
                set(queue) != {"key", "item_id", "causal_receipt"}
                or queue["causal_receipt"] is not True
                or not isinstance(queue["item_id"], str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", queue["item_id"])
            )
            or set(intent) != {"key", "approved_code_ref", "wire_digest"}
            or not isinstance(intent["approved_code_ref"], str)
            or not re.fullmatch(r"v[1-9][0-9]*", intent["approved_code_ref"])
        ):
            raise PolicyError("Recovery committed mutation queue differs")
        candidates = [(profile["native_broker"], profile)]
        for role in ("integration_broker", "final_broker"):
            binding = profile.get("epic_delivery", {}).get(role)
            if binding:
                candidates.append((binding, profile))
        for e in events:
            op = e["data"].get("operation", {})
            if (
                e["kind"] == "effect_attempt"
                and isinstance(op, dict)
                and op.get("operation") in {"epic_target_revision", "epic_target_probe_close"}
            ):
                actions = target_actions(profile, prefix, http, op, key)
                candidates.append((actions.transport.binding, actions.transport_config))
        if queued:
            remote_run = queued_read_run(
                profile,
                prefix,
                http,
                root,
                {k: item[k] for k in ("key", "item_id")},
                through,
                key,
                [{**actual, "native_broker": binding} for binding, actual in candidates],
                wire_digest=intent["wire_digest"],
            )
        for binding, actual in candidates:
            path = "/api/automations/" + binding["automation_id"]
            try:
                row, _ = http.request("GET", path + "/runs/" + remote_run)
            except RemoteError as exc:
                if exc.status == 404:
                    continue
                raise
            wire = (row.get("item") or {}).get("event", {}).get("data")
            if (
                row.get("id") != remote_run
                or row.get("automation_id") != binding["automation_id"]
                or queue is not None
                and (
                    row.get("item_id") != queue["item_id"]
                    or (row.get("item") or {}).get("id") != queue["item_id"]
                )
                or row.get("code_ref") != intent["approved_code_ref"]
                or digest(wire) != intent["wire_digest"]
            ):
                continue
            owner, _ = http.request("GET", path)
            code, _ = http.request("GET", path + "/code")
            version = int(intent["approved_code_ref"][1:])
            if (code.get("current") or {}).get("version") != version:
                code, _ = http.request("GET", path + "/code?version=" + str(version))
            if (
                type((code.get("current") or {}).get("version")) is not int
                or (code.get("current") or {}).get("version") != version
                or owner.get("project_id") != actual["project_id"]
                or owner.get("status") != "paused"
                or not binding_matches(owner, code, {**actual, "native_broker": binding})
            ):
                raise PolicyError("Recovery assigned mutation helper pin differs")
            return
        raise PolicyError("Recovery assigned mutation producer differs from committed intent")
    finally:
        prefix.close()


def adopted_metadata(db, native, operation, checkpoint, identity, through):
    """Verify adoption-only metadata; this never proves an external effect."""
    if operation["kind"] == "tick":
        return set()
    root = operation["run_id"]
    attempts = [
        kind
        for kind, raw in native.execute(
            "SELECT kind,data FROM events WHERE run_id=? "
            "AND kind IN ('effect_attempt','effect_not_started') ORDER BY sequence",
            (root,),
        )
        if json.loads(raw) == {"operation": operation}
    ]
    if not attempts or attempts[-1] != "effect_attempt":
        return set()
    rows = [
        (seq, kind, json.loads(raw))
        for seq, kind, raw in db.execute(
            "SELECT sequence,kind,data FROM events WHERE sequence>? AND run_id=? "
            "AND kind IN ('effect_not_started','broker_not_started','checkpoint_ack_reconciled') "
            "ORDER BY sequence",
            (through, root),
        )
    ]
    expected = [
        ("effect_not_started", {"operation": operation}),
        (
            "checkpoint_ack_reconciled",
            {
                "checkpoint": checkpoint,
                "origin": identity,
                "external_effect_started": False,
            },
        ),
    ]
    if any(kind == "broker_not_started" for _, kind, _ in rows):
        if operation["kind"] != "broker":
            return set()
        intents = [
            (seq, value)
            for seq, raw in native.execute(
                "SELECT sequence,data FROM events WHERE run_id=? AND kind='broker_intent' "
                "ORDER BY sequence",
                (root,),
            )
            if (value := json.loads(raw)).get("key") == operation["key"]
        ]
        action = writes.identity(root, operation)
        if not intents or intents[-1][1].get("identity") != action:
            return set()
        expected.insert(
            1,
            (
                "broker_not_started",
                {
                    "key": operation["key"],
                    "identity": action,
                    "intent_sequence": intents[-1][0],
                    "descriptor_digest": digest(operation),
                },
            ),
        )
    return (
        {seq for seq, _, _ in rows}
        if digest([(kind, value) for _, kind, value in rows]) == digest(expected)
        else set()
    )


def assigned_tick(db, root, kind, item, operation, previous, verified, sequence):
    if (
        kind == "effect_attempt"
        and operation["kind"] == "tick"
        and root == operation["run_id"]
        and item == {"operation": operation}
        and previous is not None
        and (
            previous[:2] == (root, "broker_rpc_started")
            and previous[2].get("mutation") is True
            or previous[:2] == (root, "broker_rpc_queued")
            and previous[2].get("causal_receipt") is True
        )
        and (root, digest(previous[2])) in verified
    ):
        following = db.execute(
            "SELECT run_id,kind,data FROM events WHERE sequence>? ORDER BY sequence LIMIT 1",
            (sequence,),
        ).fetchone()
        return (
            following is not None
            and following[:2] == (root, "effect_not_started")
            and json.loads(following[2]) == item
        )
    return False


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
    reader = SimpleNamespace(
        journal=journal, binding=binding, writer=claim["source"], policy=settings["policy"]
    )
    bindings.reader_history(reader, transport.http)
    if (
        bound["root"] != root
        or bound["operation_digest"] != digest(operation)
        or bound["binding_digest"]
        != digest(bindings.binding_for_request(reader, root, bound["request_digest"]))
    ):
        raise Denied("broker_observation_consumption_differ")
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
    queued = queued[-1] if queued and queued[-1].get("causal_receipt") is True else None
    if run is None and queued:
        run = transport.assigned_run(queued["item_id"], True)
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
    if queued and (
        row.get("item_id") != queued["item_id"]
        or (row.get("item") or {}).get("id") != queued["item_id"]
    ):
        raise Denied("broker_observation_original_queue_differ")
    lines = [
        line[len(MARKER) :]
        for line in row.get("output_tail", "").splitlines()
        if line.startswith(MARKER)
    ]
    if len(lines) != 1:
        raise Denied("broker_observation_original_result_missing")
    value = json.loads(lines[0])
    if (
        not isinstance(value, dict)
        or value.get("request_digest") != key
        or type(value.get("status")) is not int
        or not 200 <= value["status"] < 300
    ):
        raise Denied("broker_observation_original_result_differ")
    body = value.get("body")
    if not isinstance(body, dict):
        raise Denied("broker_observation_typed_result_missing")
    kind = operation["operation"]
    if target_actions is not None:
        from collegium_pipeline.aggregate_targets import result as target_result

        expected = target_result(target_actions, body)
    elif kind == "epic_integration":
        expected = integration_result(operation, body, integration_actions)
    else:
        expected = github_result(operation, body)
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


def integration_result(operation, body, actions):
    payload = operation["payload"]
    action = payload["action"]
    expected_ref = actions.policy["integration_branch"]
    if action["kind"] == "refresh":
        expected_ref = "collegium/" + actions.document()["nodes"][action["child_key"]]["run_id"]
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
        if body["sha"] != action["head"] or action["operation"] == "close" and pr != action["pr"]:
            raise Denied("integration_original_probe_identity_differ")
        expected.update(pr=pr, state=state)
    return expected


def github_result(operation, body, *, allowed_paths=None):
    """Normalize a typed GitHub reply after its native causality is verified."""
    kind, payload = operation["operation"], operation["payload"]
    if kind == "branch":
        obj = body.get("object")
        sha = obj.get("sha") if isinstance(obj, dict) else None
        if body.get("ref") != payload["ref"] or sha != payload["sha"]:
            raise Denied("broker_observation_branch_result_differ")
        expected = {"branch": payload["ref"].removeprefix("refs/heads/"), "head": sha}
    elif kind == "commit":
        from collegium_pipeline.native_broker import commit_digest

        obj = body.get("commit")
        sha = obj.get("oid") if isinstance(obj, dict) else None
        if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}", sha):
            raise Denied("broker_observation_commit_result_missing")
        expected = {
            "head": sha,
            "parent": payload["expectedHeadOid"],
            "changes_digest": commit_digest(payload, allowed_paths),
        }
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
    return expected

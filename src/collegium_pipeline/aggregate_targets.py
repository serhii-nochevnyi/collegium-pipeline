"""Typed target requests reuse original signed witnesses without payload duplication."""

import copy
import hmac
import json

from . import epic_integration_contract as contract
from .config import config_digest
from .domain import PolicyError, digest

OPERATIONS = {"epic_target_revision", "epic_target_probe_close"}


def checked(config, journal, operation, actions):
    from . import target_client, target_probe_client, target_repo_client, target_repo_probe_client
    from .epic_templates import validate_membership
    from .native_broker import ScriptTransport
    from .target_repo_transport import Transport

    types = {
        target_client.Actions: ScriptTransport,
        target_probe_client.Actions: ScriptTransport,
        target_repo_client.Actions: Transport,
        target_repo_probe_client.Actions: Transport,
    }
    if (
        type(actions) not in types
        or operation.get("operation") not in OPERATIONS
        or actions.config != config
        or actions.journal is not journal
        or actions.root != operation.get("run_id")
        or actions.root != config.get("epic_origin", {}).get("root_id")
        or type(actions.transport) is not types[type(actions)]
        or actions.transport.journal is not journal
        or actions.transport.run_id != actions.root
        or actions.transport.config != actions.transport_config
        or actions.descriptor() != operation
        or journal.get(actions.root)["config_digest"] != config_digest(config)
    ):
        raise PolicyError("Aggregate target requires its exact canonical typed actions")
    validate_membership(journal, config)
    # Constructors validate the original prepared/renewal signatures. Rebuilding
    # the readonly adapter neither renews authority nor creates an external action.
    original = type(actions)(config, journal, actions.http, actions.root, actions.key)
    if original.body != actions.body or original.transport_config != actions.transport_config:
        raise PolicyError("Aggregate target changed its original witness or helper")
    return original


def current(actions, native):
    if (
        actions.observation_only
        or actions.config.get("execution_enabled") is not True
        or actions.config.get("broker_enabled") is not True
        or actions.write_authority["body"]["native_identity"] != native
        or any(
            e["kind"] == "manual_shutdown" and e["data"].get("mode") in {"cancel", "drain"}
            for e in actions.journal.events(actions.root)
        )
    ):
        raise PolicyError("Target submission is stopped, disabled or owned by another attempt")


def _no_submission(journal, operation, wire_digests, *, before):
    """Prove this older wire never reached the physical submission boundary."""
    root, identity = operation["run_id"], digest(operation)
    history = journal.events(root)
    if any(
        e["kind"] == "broker_rpc_intent"
        and e["data"].get("key") in wire_digests
        and e["sequence"] < before
        for e in history
    ):
        raise PolicyError("Target witness has an original submission; reconcile it")
    claims = [e["data"] for e in history if e["kind"] == "aggregate_permit_consumed"]
    if journal.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_permit_consumptions'"
    ).fetchone():
        claims.extend(
            json.loads(row[0])
            for row in journal.connection.execute(
                "SELECT document FROM aggregate_permit_consumptions"
            )
        )
    if any(
        claim["binding"].get("root") == root
        and claim["binding"].get("operation_digest") == identity
        and claim["attempt_sequence"] < before
        for claim in claims
    ):
        raise PolicyError("Consumed target witness cannot be renewed")


def _unstarted(journal, operation, prior, *, before):
    root, identity = operation["run_id"], digest(operation)
    history = journal.events(root)
    old_wire = prior["data"]["seal"]["body"]["request_digest"]
    _no_submission(journal, operation, {old_wire}, before=before)
    broker_identity = digest(
        {
            "run": root,
            "key": operation["key"],
            "operation": operation["operation"],
            "payload": operation["payload"],
        }
    )
    intents = {e["sequence"]: e["data"] for e in history if e["kind"] == "broker_intent"}
    expected_intent = {
        "key": operation["key"],
        "identity": broker_identity,
        "operation": operation["operation"],
    }
    proofs = [
        e
        for e in history
        if e["kind"] == "broker_not_started"
        and prior["sequence"] < e["sequence"] < before
        and e["data"].get("key") == operation["key"]
        and e["data"].get("identity") == broker_identity
        and e["data"].get("descriptor_digest") == identity
        and intents.get(e["data"].get("intent_sequence")) == expected_intent
        and e["data"]["intent_sequence"] < e["sequence"]
    ]
    if not proofs:
        raise PolicyError("Target renewal requires its proven-unstarted broker attempt")
    proof = proofs[-1]
    if any(
        proof["sequence"] < e["sequence"] < before
        and (
            (e["kind"] == "effect_attempt" and e["data"].get("operation") == operation)
            or (e["kind"] == "broker_done" and e["data"].get("key") == operation["key"])
        )
        for e in history
    ):
        raise PolicyError("Target attempt advanced after its unstarted proof")
    return proof["sequence"]


def _original(config, operation, actions, wire):
    frame = wire["payload"].get("request", wire["payload"])["proof"]["body"]
    return {
        "schema_version": "aggregate-target-original/v1",
        "identity": digest(operation),
        "config_digest": config_digest(config),
        "transport_digest": config_digest(actions.transport_config),
        "request_digest": digest(wire),
        "writer": copy.deepcopy(frame["native_identity"]),
    }


def _read(config, journal, operation, actions, original, records):
    if not records:
        raise PolicyError("Target recovery requires its original aggregate witness")
    requests = original.write_requests()
    wire = value = None
    for index, event in enumerate(records):
        seal = event["data"]["seal"]
        value = seal.get("body", {})
        if not isinstance(seal.get("mac"), str) or not hmac.compare_digest(
            seal["mac"], contract.signed(value, actions.key)["mac"]
        ):
            raise PolicyError("Target aggregate witness signature changed")
        candidates = [r for r in requests if digest(r) == value.get("request_digest")]
        if len(candidates) != 1:
            raise PolicyError("Target original request cannot be reconstructed uniquely")
        wire = candidates[0]
        expected = _original(config, operation, actions, wire)
        if index:
            prior = records[index - 1]
            expected.update(
                schema_version="aggregate-target-renewal/v1",
                previous=digest(prior["data"]["seal"]),
                unstarted_sequence=_unstarted(journal, operation, prior, before=event["sequence"]),
            )
        else:
            _no_submission(
                journal, operation, {digest(r) for r in requests}, before=event["sequence"]
            )
        if value != expected:
            raise PolicyError("Target aggregate witness changed its canonical scope")
    return wire, value["writer"]


def request(config, journal, operation, actions, *, native=None, prepare=False):
    original = checked(config, journal, operation, actions)
    if native is not None:
        current(actions, native)
    identity = digest(operation)
    records = [
        e
        for e in journal.events(actions.root)
        if e["kind"] == "aggregate_target_witness" and e["data"].get("identity") == identity
    ]
    selected = _read(config, journal, operation, actions, original, records) if records else None
    if prepare:
        if actions.observation_only or native is None:
            raise PolicyError("Only the current target owner may prepare a submission witness")
        wire = {"method": actions.METHOD, "path": actions.path, "payload": actions.payload("write")}
        if wire not in original.write_requests():
            raise PolicyError("Target request is absent from its original signed authorities")
        value = _original(config, operation, actions, wire)
        if value["writer"] != native:
            raise PolicyError("Target request differs from the current native owner")
        if selected is None or selected[0] != wire:
            if records:
                value.update(
                    schema_version="aggregate-target-renewal/v1",
                    previous=digest(records[-1]["data"]["seal"]),
                    unstarted_sequence=_unstarted(
                        journal,
                        operation,
                        records[-1],
                        before=max(e["sequence"] for e in journal.events(actions.root)) + 1,
                    ),
                )
            journal.record(
                actions.root,
                "aggregate_target_witness",
                {"identity": identity, "seal": contract.signed(value, actions.key)},
            )
            records = [
                e
                for e in journal.events(actions.root)
                if e["kind"] == "aggregate_target_witness" and e["data"].get("identity") == identity
            ]
            selected = _read(config, journal, operation, actions, original, records)
    if selected is None:
        raise PolicyError("Target recovery requires its original aggregate witness")
    wire, writer = selected
    if native is not None and (
        actions.observation_only
        or writer != native
        or wire
        != {"method": actions.METHOD, "path": actions.path, "payload": actions.payload("write")}
    ):
        raise PolicyError("Target physical submission changed its original owner or request")
    return wire, writer


def result(actions, body):
    from . import target_revision

    if actions.OPERATION == "epic_target_probe_close":
        expected = {
            "sha": actions.prepared["core"]["head"],
            "ref": actions.revision_policy["integration_branch"],
            "state": "closed",
            "pr": actions.policy["probe"],
        }
    else:
        core = actions.prepared["core"]
        proof = body.get("receipt", {})
        tree = proof.get("body", {}).get("tree")
        contract.sha(tree)
        expected = {
            "sha": target_revision.commit_identity(core, actions.policy, actions.key, tree=tree),
            "ref": actions.policy["integration_branch"],
            "receipt": target_revision.receipt(core, actions.policy, actions.key, tree=tree),
        }
    if any(body.get(k) != v for k, v in expected.items()):
        raise PolicyError("Original target helper result differs from the signed effect")
    return expected

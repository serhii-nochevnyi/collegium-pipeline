"""Typed target requests reuse original signed witnesses without payload duplication."""

import copy
import hmac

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


def request(config, journal, operation, actions, *, native=None, prepare=False):
    original = checked(config, journal, operation, actions)
    if native is not None:
        current(actions, native)
    identity = digest(operation)
    records = [
        e["data"]
        for e in journal.events(actions.root)
        if e["kind"] == "aggregate_target_witness" and e["data"].get("identity") == identity
    ]
    if prepare and not records:
        if actions.observation_only or native is None:
            raise PolicyError("Only the current target owner may prepare a submission witness")
        wire = {"method": actions.METHOD, "path": actions.path, "payload": actions.payload("write")}
        if wire not in original.write_requests():
            raise PolicyError("Target request is absent from its original signed authorities")
        writer = actions.write_authority["body"]["native_identity"]
        if writer != native:
            raise PolicyError("Target request differs from the current native owner")
        value = {
            "schema_version": "aggregate-target-original/v1",
            "identity": identity,
            "config_digest": config_digest(config),
            "transport_digest": config_digest(actions.transport_config),
            "request_digest": digest(wire),
            "writer": copy.deepcopy(writer),
        }
        journal.record(
            actions.root,
            "aggregate_target_witness",
            {"identity": identity, "seal": contract.signed(value, actions.key)},
        )
        records = [
            e["data"]
            for e in journal.events(actions.root)
            if e["kind"] == "aggregate_target_witness" and e["data"].get("identity") == identity
        ]
    if len(records) != 1:
        raise PolicyError("Target recovery requires exactly one original aggregate witness")
    seal = records[0]["seal"]
    value = seal.get("body", {})
    if not isinstance(seal.get("mac"), str) or not hmac.compare_digest(
        seal["mac"], contract.signed(value, actions.key)["mac"]
    ):
        raise PolicyError("Target aggregate witness signature changed")
    candidates = [r for r in original.write_requests() if digest(r) == value.get("request_digest")]
    if len(candidates) != 1:
        raise PolicyError("Target original request cannot be reconstructed uniquely")
    wire = candidates[0]
    frame = wire["payload"].get("request", wire["payload"])["proof"]["body"]
    expected = {
        "schema_version": "aggregate-target-original/v1",
        "identity": identity,
        "config_digest": config_digest(config),
        "transport_digest": config_digest(actions.transport_config),
        "request_digest": digest(wire),
        "writer": frame["native_identity"],
    }
    if value != expected:
        raise PolicyError("Target aggregate witness changed its canonical scope")
    if native is not None and (
        actions.observation_only
        or value["writer"] != native
        or wire
        != {"method": actions.METHOD, "path": actions.path, "payload": actions.payload("write")}
    ):
        raise PolicyError("Target physical submission changed its original owner or request")
    return wire, value["writer"]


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

"""Original signed target witness, write-ahead brokerage and read-only recovery."""

import hmac
import re
import time

from . import epic_integration_contract as contract
from . import target_authority as authority
from . import target_revision as target
from .broker import PRBroker, broker_unstarted
from .config import config_digest
from .domain import PolicyError
from .native_broker import ScriptTransport


def binding_checked(binding):
    if (
        not isinstance(binding, dict)
        or set(binding) != {"automation_id", "approved_digest"}
        or not isinstance(binding["automation_id"], str)
        or not re.fullmatch(r"aut_[a-f0-9]{32}", binding["automation_id"])
    ):
        raise PolicyError("Target helper requires a separately pinned identity")
    contract.sha(binding["approved_digest"], 64)
    return binding


def checked(proof, config, root, key):
    if (
        isinstance(proof, dict)
        and isinstance(proof.get("body"), dict)
        and proof["body"].get("schema_version") == "epic-target-repo-prepared/v1"
    ):
        from .target_repo_witness import checked as repository_checked

        return repository_checked(proof, config, root, key)
    if (
        not key
        or not isinstance(proof, dict)
        or set(proof) != {"body", "mac"}
        or not isinstance(proof["mac"], str)
    ):
        raise PolicyError("Target witness requires its original signature")
    body = proof["body"]
    if (
        not hmac.compare_digest(proof["mac"], contract.signed(body, key)["mac"])
        or not isinstance(body, dict)
        or set(body)
        != {
            "schema_version",
            "profile_digest",
            "binding",
            "policy",
            "prepared",
            "write",
            "observe",
        }
        or body["schema_version"] != "epic-target-prepared/v1"
    ):
        raise PolicyError("Target witness changed after preparation")
    policy, prepared = target.policy_checked(body["policy"]), body["prepared"]
    binding_checked(body["binding"])
    if body["binding"]["automation_id"] in [policy["owner"], *policy["original_helpers"]]:
        raise PolicyError("Target recovery cannot borrow an original namespace or owner helper")
    if (
        body["profile_digest"] != config_digest(config)
        or policy["root_id"] != root
        or policy["config_digest"] != config_digest(config)
        or any(
            policy[k] != config[k] for k in ("server", "project_id", "repository", "repository_id")
        )
        or policy["owner"] != config["recovery_store"]["owner"]
        or not isinstance(prepared, dict)
        or set(prepared) != {"core", "settlement", "children"}
        or contract.identity(prepared["children"]) != prepared["core"]["child_receipts_digest"]
    ):
        raise PolicyError("Target witness belongs to another original admission")
    authority.settlement_checked(prepared["settlement"], prepared["core"], policy)
    for purpose in ("write", "observe"):
        frame = target.verified(body[purpose], policy, key)["body"]
        if frame["purpose"] != purpose or frame["core"] != prepared["core"]:
            raise PolicyError("Target witness changed its original effect or purpose")
    if body["write"]["body"]["native_identity"] != body["observe"]["body"]["native_identity"]:
        raise PolicyError("Target observation substituted another original owner")
    return body


class Actions:
    OPERATION = "epic_target_revision"
    METHOD = "TARGET_REVISION"

    def __init__(self, config, journal, http, root, key, *, observation_only=True):
        self.config, self.journal, self.http, self.root, self.key = config, journal, http, root, key
        self.observation_only = observation_only
        records = [e["data"] for e in journal.events(root) if e["kind"] == "epic_target_prepared"]
        if len(records) != 1:
            raise PolicyError("Target effect needs exactly one original prepared witness")
        self.body = checked(records[0], config, root, key)
        if self.body["schema_version"] != "epic-target-prepared/v1":
            raise PolicyError("Repository target witness requires its versioned action client")
        self.original_digest = contract.identity(records[0])
        self.prepared, self.policy = self.body["prepared"], self.body["policy"]
        self.write_authority = self.body["write"]
        self._write_permit = self._active_hook = None
        retries = [
            e["data"] for e in journal.events(root) if e["kind"] == "epic_target_retry_authority"
        ]
        if not observation_only and retries:
            retry = retries[-1]
            value = retry["body"]
            if (
                retry != contract.signed(value, key)
                or set(value)
                != {"schema_version", "original_digest", "no_effect_sequence", "write"}
                or value["schema_version"] != "epic-target-retry/v1"
                or value["original_digest"] != self.original_digest
                or type(value["no_effect_sequence"]) is not int
            ):
                raise PolicyError("Target retry changed its original prepared witness")
            frame = target.verified(value["write"], self.policy, key)["body"]
            if frame["purpose"] != "write" or frame["core"] != self.prepared["core"]:
                raise PolicyError("Target retry changed its original core")
            self.write_authority = value["write"]
        self.transport_config = {
            **{
                k: v
                for k, v in config.items()
                if k not in {"epic_origin", "epic_delivery", "pr_draft"}
            },
            "native_broker": self.body["binding"],
            "base_branch": self.policy["integration_branch"],
            "allowed_paths": self.policy["allowed_paths"],
        }
        self.transport = ScriptTransport(
            self.transport_config, http, journal, root, control_key=True
        )
        self.path = "/repos/" + config["repository"] + "/epic-target"

    @classmethod
    def prepare(cls, engine, root, policy, binding, identity, key, *, clock=time.time):
        from .target_prepare import prepare

        binding_checked(binding)
        records = [
            e["data"] for e in engine.journal.events(root) if e["kind"] == "epic_target_prepared"
        ]
        if records:
            prior = checked(records[0], engine.config, root, key)
            if prior["policy"] != policy or prior["binding"] != binding:
                raise PolicyError(
                    "Target effect cannot switch its original installed policy/helper"
                )
            core = prior["prepared"]["core"]
            action_key = "target:" + contract.identity(core)
            expected = contract.identity(
                {
                    "run": root,
                    "key": action_key,
                    "operation": "epic_target_revision",
                    "payload": core,
                }
            )
            events = engine.journal.events(root)
            intents = [
                e for e in events if e["kind"] == "broker_intent" and e["data"]["key"] == action_key
            ]
            done = any(
                e["kind"] == "broker_done" and e["data"]["key"] == action_key for e in events
            )
            if (
                intents
                and not done
                and not broker_unstarted(engine.journal, root, action_key, expected)
            ):
                cls(engine.config, engine.journal, engine.http, root, key).reconcile_refusal()
            no_effect = not intents or broker_unstarted(engine.journal, root, action_key, expected)
            if done or not no_effect:
                return cls(engine.config, engine.journal, engine.http, root, key)
            # Only positive no-effect evidence may renew the envelope. The core,
            # intent timestamp, helper and original readback remain unchanged.
            again = prepare(engine, root, policy, intent_timestamp=core["intent_timestamp"])
            if again != prior["prepared"]:
                raise PolicyError("Target retry requires the unchanged settled original graph")
            timestamp = int(clock())
            issued = [prior["write"]["body"]["issued_at"]]
            issued.extend(
                e["data"]["body"]["write"]["body"]["issued_at"]
                for e in events
                if e["kind"] == "epic_target_retry_authority"
            )
            timestamp = max(timestamp, max(issued) + 1)
            frame = target.request(
                core,
                policy,
                key,
                purpose="write",
                native_identity=identity,
                issued_at=timestamp,
                expires_at=timestamp + 900,
            )
            authority.owner_checked(frame["body"], policy, engine.http)
            retry = contract.signed(
                {
                    "schema_version": "epic-target-retry/v1",
                    "original_digest": contract.identity(records[0]),
                    "no_effect_sequence": intents[-1]["sequence"] if intents else 0,
                    "write": frame,
                },
                key,
            )
            engine.journal.record(root, "epic_target_retry_authority", retry)
            return cls(
                engine.config, engine.journal, engine.http, root, key, observation_only=False
            )
        timestamp = int(clock())
        prepared = prepare(engine, root, policy, intent_timestamp=timestamp)
        frames = {
            purpose: target.request(
                prepared["core"],
                policy,
                key,
                purpose=purpose,
                native_identity=identity,
                issued_at=timestamp,
                expires_at=timestamp + 900,
            )
            for purpose in ("write", "observe")
        }
        authority.owner_checked(frames["write"]["body"], policy, engine.http)
        proof = contract.signed(
            {
                "schema_version": "epic-target-prepared/v1",
                "profile_digest": config_digest(engine.config),
                "binding": binding,
                "policy": policy,
                "prepared": prepared,
                **frames,
            },
            key,
        )
        checked(proof, engine.config, root, key)
        engine.journal.record(root, "epic_target_prepared", proof)
        return cls(engine.config, engine.journal, engine.http, root, key, observation_only=False)

    def scope(self):
        return self.transport.scope()

    def payload(self, purpose):
        return {
            "proof": self.write_authority if purpose == "write" else self.body["observe"],
            **{k: self.prepared[k] for k in ("children", "settlement")},
        }

    def before_dispatch(self, descriptor):
        """Additional capability checks after the fresh durable gate."""

    def mutate(self, operation, core):
        if self.observation_only or operation != self.OPERATION or core != self.prepared["core"]:
            raise PolicyError("Only the original prepared target effect may write")
        descriptor = self.descriptor()
        events = self.journal.events(self.root)
        intents = [
            e
            for e in events
            if e["kind"] == "broker_intent" and e["data"]["key"] == descriptor["key"]
        ]
        attempts = [
            e
            for e in events
            if e["kind"] == "effect_attempt" and e["data"]["operation"] == descriptor
        ]
        expected = contract.identity(
            {"run": self.root, "key": descriptor["key"], "operation": operation, "payload": core}
        )
        if (
            self._write_permit is None
            or self.journal.before_effect is not self._active_hook
            or self._write_permit["authority_digest"] != contract.identity(self.write_authority)
            or self._write_permit["descriptor_digest"] != contract.identity(descriptor)
            or not intents
            or not attempts
            or self._write_permit["intent_sequence"] != intents[-1]["sequence"]
            or self._write_permit["attempt_sequence"] != attempts[-1]["sequence"]
            or attempts[-1]["sequence"] <= intents[-1]["sequence"]
            or intents[-1]["data"]
            != {"key": descriptor["key"], "identity": expected, "operation": operation}
            or self.journal.effect_not_started(descriptor)
            or any(
                e["kind"] == "broker_done" and e["data"]["key"] == descriptor["key"] for e in events
            )
        ):
            raise PolicyError(
                "Target write requires its fresh completed checkpoint and current intent"
            )
        self.before_dispatch(descriptor)
        self._write_permit = None  # One permit admits one RPC, including an unknown result.
        return self.transport.request(self.METHOD, self.path, self.payload("write"))[0]

    def observe(self):
        result, _ = self.transport.request("GET", self.path + "/observe", self.payload("observe"))
        if result == {"observed": False}:
            return None
        if (
            not isinstance(result, dict)
            or result.get("observed") is not True
            or set(result)
            != {
                "observed",
                "sha",
                "ref",
                "receipt",
                "already_observed",
                "observed_target",
                "target_current",
            }
            or result["already_observed"] is not True
        ):
            raise PolicyError("Target readback requires an exact original-effect receipt")
        core, proof = self.prepared["core"], result.get("receipt") or {}
        tree = proof.get("body", {}).get("tree")
        if (
            proof != target.receipt(core, self.policy, self.key, tree=tree)
            or result.get("ref") != self.policy["integration_branch"]
            or type(result.get("target_current")) is not bool
        ):
            raise PolicyError("Target readback differs from the original signed effect")
        contract.sha(result["sha"])
        if result["sha"] != target.commit_identity(core, self.policy, self.key, tree=tree):
            raise PolicyError("Target readback changed the canonical Git object identity")
        return {k: v for k, v in result.items() if k != "observed"}

    def write_requests(self):
        frames = [self.body["write"]]
        for event in self.journal.events(self.root):
            if event["kind"] != "epic_target_retry_authority":
                continue
            proof = event["data"]
            value = proof.get("body", {})
            if (
                proof != contract.signed(value, self.key)
                or value.get("original_digest") != self.original_digest
            ):
                raise PolicyError("Target refusal cannot borrow another retry authority")
            frame = target.verified(value["write"], self.policy, self.key)["body"]
            if frame["core"] != self.prepared["core"] or frame["purpose"] != "write":
                raise PolicyError("Target refusal changed its original effect")
            frames.append(value["write"])
        return [
            {
                "method": self.METHOD,
                "path": self.path,
                "payload": {
                    "proof": frame,
                    **{k: self.prepared[k] for k in ("children", "settlement")},
                },
            }
            for frame in frames
        ]

    def reconcile_refusal(self, *, observation_only=False):
        from .integration_refusals import reconcile_requests

        requests = self.write_requests()
        keys = {contract.identity(request) for request in requests}
        if not any(
            e["kind"] in {"broker_rpc_started", "broker_rpc_queued"} and e["data"]["key"] in keys
            for e in self.journal.events(self.root)
        ):
            return None
        return reconcile_requests(
            self.transport,
            self.journal,
            self.descriptor(),
            requests,
            config=self.transport_config,
            observation_only=observation_only,
        )

    def descriptor(self):
        core = self.prepared["core"]
        return {
            "kind": "broker",
            "run_id": self.root,
            "key": "target:" + contract.identity(core),
            "operation": "epic_target_revision",
            "payload": core,
        }

    def perform(self):
        descriptor = self.descriptor()

        def action():
            return PRBroker(
                self.transport_config, self.journal, self, observation_only=self.observation_only
            ).action(
                self.root,
                descriptor["key"],
                descriptor["operation"],
                descriptor["payload"],
                self.observe,
            )

        if self.observation_only:
            return action()
        previous = self.journal.before_effect
        if not callable(previous):
            raise PolicyError("Target write requires the independent write-ahead checkpoint hook")

        def checkpoint(operation):
            if operation == {"kind": "tick", "run_id": self.root}:
                # Aggregate admission persists its root before granting an effect.
                # A tick delegates durability but never creates a target permit.
                return previous(operation)
            if operation != descriptor:
                raise PolicyError("Target checkpoint changed its prepared descriptor")
            self.journal.durable_checkpoint = None
            previous(operation)
            marker = getattr(self.journal, "durable_checkpoint", None)
            if (
                not isinstance(marker, dict)
                or marker.get("operation") != descriptor
                or marker.get("identity") != self.write_authority["body"]["native_identity"]
            ):
                raise PolicyError("Target checkpoint lacks its fresh durable owner receipt")
            contract.sha(marker["checkpoint"], 64)
            events = self.journal.events(self.root)
            intent = next(
                e
                for e in reversed(events)
                if e["kind"] == "broker_intent" and e["data"]["key"] == descriptor["key"]
            )
            attempt = next(
                e
                for e in reversed(events)
                if e["kind"] == "effect_attempt" and e["data"]["operation"] == descriptor
            )
            self._write_permit = {
                "intent_sequence": intent["sequence"],
                "attempt_sequence": attempt["sequence"],
                "checkpoint": marker["checkpoint"],
                "authority_digest": contract.identity(self.write_authority),
                "descriptor_digest": contract.identity(descriptor),
            }

        self._active_hook = checkpoint
        self.journal.before_effect = checkpoint
        try:
            return action()
        finally:
            self._write_permit = self._active_hook = None
            self.journal.before_effect = previous


def reconcile(config, journal, http, operation, *, control_key):
    records = [
        e["data"]
        for e in journal.events(operation["run_id"])
        if e["kind"] == "epic_target_prepared"
    ]
    if (
        len(records) == 1
        and records[0].get("body", {}).get("schema_version") == "epic-target-repo-prepared/v1"
    ):
        from .target_repo_client import reconcile as repository_reconcile

        return repository_reconcile(config, journal, http, operation, control_key=control_key)
    action = Actions(config, journal, http, operation["run_id"], control_key)
    core = action.prepared["core"]
    if (
        operation["kind"] != "broker"
        or operation["operation"] != "epic_target_revision"
        or operation["payload"] != core
        or operation["key"] != "target:" + contract.identity(core)
    ):
        raise PolicyError("Target recovery changed the original operation")
    refused = action.reconcile_refusal(observation_only=True)
    return refused if refused is not None else action.perform()

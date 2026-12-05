"""Durable original close witness and observation through its frozen helper."""

import copy
import json
import time

from . import epic_integration_contract as contract
from . import target_authority as authority
from . import target_client, target_probe, target_state
from .broker import broker_unstarted
from .domain import PolicyError
from .native_broker import ScriptTransport

OPERATION = "epic_target_probe_close"


def descriptor_for(root, core):
    return {
        "kind": "broker",
        "run_id": root,
        "key": "target-probe:" + contract.identity(core),
        "operation": OPERATION,
        "payload": core,
    }


def owned_attempt(journal, root, core):
    descriptor = descriptor_for(root, core)
    expected = contract.identity(
        {"run": root, "key": descriptor["key"], "operation": OPERATION, "payload": core}
    )
    events = journal.events(root)
    intents = [
        e for e in events if e["kind"] == "broker_intent" and e["data"]["key"] == descriptor["key"]
    ]
    attempts = [
        e for e in events if e["kind"] == "effect_attempt" and e["data"]["operation"] == descriptor
    ]
    return bool(
        intents
        and attempts
        and intents[-1]["data"]
        == {"key": descriptor["key"], "identity": expected, "operation": OPERATION}
        and attempts[-1]["sequence"] > intents[-1]["sequence"]
        and not broker_unstarted(journal, root, descriptor["key"], expected)
    )


def document(journal, root):
    row = journal.connection.execute(
        "SELECT document FROM epics WHERE run_id=?", (root,)
    ).fetchone()
    if row is None:
        raise PolicyError("Probe closure needs its canonical epic")
    return json.loads(row[0])


def checked(proof, config, journal, root, key):
    if (
        isinstance(proof, dict)
        and isinstance(proof.get("body"), dict)
        and proof["body"].get("schema_version") == "epic-target-repo-probe-prepared/v1"
    ):
        from .target_repo_probe_witness import checked as repository_checked

        return repository_checked(proof, config, journal, root, key)
    if (
        not key
        or not isinstance(proof, dict)
        or set(proof) != {"body", "mac"}
        or not isinstance(proof["body"], dict)
        or proof != contract.signed(proof["body"], key)
    ):
        raise PolicyError("Probe closure needs its signed original prepared witness")
    body = proof["body"]
    if (
        set(body)
        != {"schema_version", "target_prepared_digest", "policy", "core", "write", "observe"}
        or body["schema_version"] != "epic-target-probe-prepared/v1"
    ):
        raise PolicyError("Probe closure witness fields changed")
    doc = document(journal, root)
    revision = target_state.validated(config, journal, root, doc, key)
    prepared_event, original = target_state.original(config, journal, root, key)
    if revision is None or body["target_prepared_digest"] != contract.identity(
        prepared_event["data"]
    ):
        raise PolicyError("Probe closure differs from its original target adoption")
    policy = target_probe.policy_checked(body["policy"], original["policy"])
    core = target_probe.core_checked(body["core"], policy, original["policy"], key)
    probe = target_state.probe_checked(config, journal, root, doc)
    if (
        probe is None
        or policy["probe"] != probe["pr"]
        or policy["creation_digest"] != contract.identity(probe["core"])
        or core["target_core"] != original["prepared"]["core"]
        or core["receipt"] != doc["target_revision"]["body"]["result"]["receipt"]
        or core["head"] != revision["head"]
    ):
        raise PolicyError("Probe closure changed its original probe or accepted revision")
    for purpose in ("write", "observe"):
        frame = target_probe.verified(body[purpose], policy, original["policy"], key)
        if frame["purpose"] != purpose or frame["core"] != core:
            raise PolicyError("Probe closure changed its original effect or purpose")
    if body["write"]["body"]["native_identity"] != body["observe"]["body"]["native_identity"]:
        raise PolicyError("Probe close readback replaced its original owner")
    final = doc.get("final_pr") or {}
    if (
        core["final_pr"] != {k: final.get("pr", {}).get(k) for k in ("number", "node_id")}
        or final.get("head") != revision["head"]
        or final.get("target_head") != revision["base"]
    ):
        raise PolicyError("Probe closure differs from its original final publication")
    accepted_receipt(journal, root, body, original)
    return body, original


def accepted_receipt(journal, root, body, original):
    core = body["core"]
    descriptor = descriptor_for(root, core)
    events = journal.events(root)
    done = [
        e for e in events if e["kind"] == "broker_done" and e["data"]["key"] == descriptor["key"]
    ]
    if not done:
        return None
    attempts = [
        e for e in events if e["kind"] == "effect_attempt" and e["data"]["operation"] == descriptor
    ]
    expected_identity = contract.identity(
        {"run": root, "key": descriptor["key"], "operation": OPERATION, "payload": core}
    )
    expected = {
        "sha": core["head"],
        "ref": original["policy"]["integration_branch"],
        "state": "closed",
        "pr": body["policy"]["probe"],
    }
    if (
        len(done) != 1
        or not owned_attempt(journal, root, core)
        or done[0]["sequence"] <= attempts[-1]["sequence"]
        or done[0]["data"]
        != {"key": descriptor["key"], "identity": expected_identity, "result": expected}
    ):
        raise PolicyError("Probe close receipt differs from its owned original attempted effect")
    return copy.deepcopy(expected)


def synchronize(engine, root):
    records = [e for e in engine.journal.events(root) if e["kind"] == "epic_target_probe_prepared"]
    if not records:
        return engine.load(root)
    action = action_for(engine.config, engine.journal, engine.http, root, engine.control_key)
    body, original = checked(
        records[0]["data"], engine.config, engine.journal, root, engine.control_key
    )
    result = accepted_receipt(engine.journal, root, body, original)
    if result is None:
        descriptor = action.descriptor()
        intents = [
            e
            for e in engine.journal.events(root)
            if e["kind"] == "broker_intent" and e["data"]["key"] == descriptor["key"]
        ]
        if not intents or broker_unstarted(
            engine.journal,
            root,
            descriptor["key"],
            contract.identity(
                {
                    "run": root,
                    "key": descriptor["key"],
                    "operation": OPERATION,
                    "payload": descriptor["payload"],
                }
            ),
        ):
            return engine.load(root)
        if action.reconcile_refusal() is not None:
            return engine.load(root)
        result = action.perform()  # Original observation only, never a new write.
    doc = engine.load(root)
    before = copy.deepcopy(doc)
    doc["ci_probe"].update(state="closed", closed=result)
    if doc != before:
        engine.save(root, doc)
    if not doc["paused"] and doc["state"] == "closing_integration_probe":
        from .epic_final_pr import publish
        from .epic_profile import publication_policy

        policy = publication_policy(
            engine.config, root, doc, journal=engine.journal, control_key=engine.control_key
        )
        # The receipt proves closure, not current PR readiness. Use the same
        # read-only live target/probe/final-PR gate as every completed repeat.
        publish(engine, root, policy)
        doc = engine.load(root)
    if doc != before:
        engine.journal.checkpoint({"kind": "tick", "run_id": root})
    return doc


class Actions(target_client.Actions):
    OPERATION = OPERATION
    METHOD = "PROBE_CLOSE"

    def __init__(self, config, journal, http, root, key, *, observation_only=True):
        self.config, self.journal, self.http, self.root, self.key = config, journal, http, root, key
        self.observation_only = observation_only
        records = [
            e["data"] for e in journal.events(root) if e["kind"] == "epic_target_probe_prepared"
        ]
        if len(records) != 1:
            raise PolicyError("Probe closure needs exactly one original prepared witness")
        self.body, original = checked(records[0], config, journal, root, key)
        if self.body["schema_version"] != "epic-target-probe-prepared/v1":
            raise PolicyError("Repository probe witness requires its versioned action client")
        self.original_digest = contract.identity(records[0])
        self.prepared, self.policy = {"core": self.body["core"]}, self.body["policy"]
        self.revision_policy = original["policy"]
        self.write_authority = self.body["write"]
        self._write_permit = self._active_hook = None
        retries = [
            e["data"] for e in journal.events(root) if e["kind"] == "epic_target_probe_retry"
        ]
        if not observation_only and retries:
            retry = retries[-1]
            value = retry.get("body", {})
            if (
                retry != contract.signed(value, key)
                or set(value)
                != {"schema_version", "original_digest", "no_effect_sequence", "write"}
                or value["schema_version"] != "epic-target-probe-retry/v1"
                or value["original_digest"] != self.original_digest
                or type(value["no_effect_sequence"]) is not int
            ):
                raise PolicyError("Probe close retry changed its original witness")
            frame = target_probe.verified(value["write"], self.policy, self.revision_policy, key)
            if frame["core"] != self.prepared["core"] or frame["purpose"] != "write":
                raise PolicyError("Probe close retry changed its original effect")
            self.write_authority = value["write"]
        self.transport_config = {
            **{
                k: v
                for k, v in config.items()
                if k not in {"epic_origin", "epic_delivery", "pr_draft"}
            },
            "native_broker": original["binding"],
            "base_branch": self.revision_policy["integration_branch"],
            "allowed_paths": self.revision_policy["allowed_paths"],
        }
        self.transport = ScriptTransport(
            self.transport_config, http, journal, root, control_key=True
        )
        self.path = "/repos/" + config["repository"] + "/epic-target/probe-close"

    @classmethod
    def prepare(cls, engine, root, policy, identity, key, *, clock=time.time, native_event=None):
        doc = engine.load(root)
        revision = target_state.validated(engine.config, engine.journal, root, doc, key)
        if revision is None:
            raise PolicyError("Probe close requires the authenticated target adoption")
        prepared_event, original = target_state.original(engine.config, engine.journal, root, key)
        target_probe.policy_checked(policy, original["policy"])
        records = [
            e["data"]
            for e in engine.journal.events(root)
            if e["kind"] == "epic_target_probe_prepared"
        ]
        prior = None
        if records:
            if len(records) != 1:
                raise PolicyError("Probe closure has duplicate prepared witnesses")
            prior, _ = checked(records[0], engine.config, engine.journal, root, key)
            if prior["policy"] != policy:
                raise PolicyError("Probe closure cannot borrow a new policy/helper")
            action = cls(engine.config, engine.journal, engine.http, root, key)
            descriptor = action.descriptor()
            events = engine.journal.events(root)
            intents = [
                e
                for e in events
                if e["kind"] == "broker_intent" and e["data"]["key"] == descriptor["key"]
            ]
            identity_digest = contract.identity(
                {
                    "run": root,
                    "key": descriptor["key"],
                    "operation": cls.OPERATION,
                    "payload": prior["core"],
                }
            )
            done = any(
                e["kind"] == "broker_done" and e["data"]["key"] == descriptor["key"] for e in events
            )
            if (
                not done
                and intents
                and not broker_unstarted(engine.journal, root, descriptor["key"], identity_digest)
            ):
                action.reconcile_refusal()
            if done or (
                intents
                and not broker_unstarted(engine.journal, root, descriptor["key"], identity_digest)
            ):
                return action  # Unknown/accepted effects retain original observation authority.
            core = prior["core"]
        else:
            final = doc.get("final_pr") or {}
            if (
                final.get("ci", {}).get("state") != "green"
                or final.get("ci", {}).get("head") != revision["head"]
                or final.get("head") != revision["head"]
                or final.get("target_head") != revision["base"]
            ):
                raise PolicyError("Probe closes only after exact adopted final-PR green CI")
            core = {
                "schema_version": "epic-target-probe-close/v1",
                "policy_digest": contract.identity(policy),
                "target_core": copy.deepcopy(original["prepared"]["core"]),
                "receipt": copy.deepcopy(doc["target_revision"]["body"]["result"]["receipt"]),
                "head": revision["head"],
                "final_pr": {k: final["pr"][k] for k in ("number", "node_id")},
            }
        if doc.get("paused") or doc.get("state") != "closing_integration_probe":
            raise PolicyError("A new probe close requires active finalization")
        final = doc.get("final_pr") or {}
        if (
            final.get("ci", {}).get("state") != "green"
            or final.get("ci", {}).get("head") != revision["head"]
        ):
            raise PolicyError("A new probe close requires current final-PR green CI")
        from .epic_profile import publication_policy

        publication = publication_policy(
            engine.config, root, doc, journal=engine.journal, control_key=key
        )
        if final.get("policy_digest") != contract.identity(publication):
            raise PolicyError("Probe close differs from the accepted final publication policy")
        timestamp = int(clock())
        if prior is not None:
            issued = [prior["write"]["body"]["issued_at"]]
            issued.extend(
                e["data"]["body"]["write"]["body"]["issued_at"]
                for e in engine.journal.events(root)
                if e["kind"] == "epic_target_probe_retry"
            )
            timestamp = max(timestamp, max(issued) + 1)
        frames = {
            purpose: target_probe.request(
                core,
                policy,
                original["policy"],
                key,
                purpose=purpose,
                identity=identity,
                issued_at=timestamp,
                expires_at=timestamp + 900,
            )
            for purpose in ("write", "observe")
        }
        cls.authorize_owner(engine, root, original, core, frames, key, native_event)
        if prior is not None:
            engine.journal.record(
                root,
                "epic_target_probe_retry",
                cls.seal_retry(
                    {
                        "schema_version": "epic-target-probe-retry/v1",
                        "original_digest": contract.identity(records[0]),
                        "no_effect_sequence": intents[-1]["sequence"] if intents else 0,
                        "write": frames["write"],
                    },
                    engine,
                    root,
                    original,
                    key,
                    native_event,
                ),
            )
        else:
            proof = cls.seal(
                {
                    "schema_version": "epic-target-probe-prepared/v1",
                    "target_prepared_digest": contract.identity(prepared_event["data"]),
                    "policy": policy,
                    "core": core,
                    **frames,
                },
                engine,
                root,
                original,
                key,
                native_event,
            )
            checked(proof, engine.config, engine.journal, root, key)
            engine.journal.record(root, "epic_target_probe_prepared", proof)
        return cls(engine.config, engine.journal, engine.http, root, key, observation_only=False)

    @classmethod
    def authorize_owner(cls, engine, root, original, core, frames, key, native_event):
        authority.owner_checked(
            {
                "core": core["target_core"],
                "purpose": "write",
                "native_identity": frames["write"]["body"]["native_identity"],
            },
            original["policy"],
            engine.http,
            allow_resume=True,
        )

    @classmethod
    def seal(cls, body, engine, root, original, key, native_event):
        return contract.signed(body, key)

    @classmethod
    def seal_retry(cls, body, engine, root, original, key, native_event):
        return contract.signed(body, key)

    def payload(self, purpose):
        return {"proof": self.write_authority if purpose == "write" else self.body["observe"]}

    def descriptor(self):
        return descriptor_for(self.root, self.prepared["core"])

    def before_dispatch(self, descriptor):
        doc = document(self.journal, self.root)
        from .epic_profile import publication_policy

        revision = target_state.validated(self.config, self.journal, self.root, doc, self.key)
        final = doc.get("final_pr") or {}
        stopped = any(
            e["kind"] == "manual_shutdown" and e["data"].get("mode") in {"cancel", "drain"}
            for e in self.journal.events(self.root)
        )
        if (
            doc.get("paused")
            or doc.get("state") != "closing_integration_probe"
            or stopped
            or final.get("ci", {}).get("state") != "green"
            or final.get("ci", {}).get("head") != revision["head"]
            or final.get("policy_digest")
            != contract.identity(
                publication_policy(
                    self.config, self.root, doc, journal=self.journal, control_key=self.key
                )
            )
        ):
            # The inherited durable gate already verified this exact fresh permit;
            # no RPC has been dispatched for this attempted descriptor.
            expected = contract.identity(
                {
                    "run": self.root,
                    "key": descriptor["key"],
                    "operation": self.OPERATION,
                    "payload": descriptor["payload"],
                }
            )
            with self.journal.transaction():
                self.journal.record(self.root, "effect_not_started", {"operation": descriptor})
                self.journal.record(
                    self.root,
                    "broker_not_started",
                    {
                        "key": descriptor["key"],
                        "identity": expected,
                        "intent_sequence": self._write_permit["intent_sequence"],
                        "descriptor_digest": contract.identity(descriptor),
                    },
                )
            raise PolicyError("Probe close eligibility changed before RPC; effect not started")

    def write_requests(self):
        frames = [self.body["write"]]
        for event in self.journal.events(self.root):
            if event["kind"] != "epic_target_probe_retry":
                continue
            proof = event["data"]
            value = proof.get("body", {})
            if (
                proof != contract.signed(value, self.key)
                or value.get("original_digest") != self.original_digest
            ):
                raise PolicyError("Probe refusal cannot borrow another retry authority")
            frame = target_probe.verified(
                value["write"], self.policy, self.revision_policy, self.key
            )
            if frame["core"] != self.prepared["core"] or frame["purpose"] != "write":
                raise PolicyError("Probe refusal changed its original close effect")
            frames.append(value["write"])
        return [
            {"method": self.METHOD, "path": self.path, "payload": {"proof": frame}}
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
            return None  # A missing provider handle is not positive no-effect evidence.
        return reconcile_requests(
            self.transport,
            self.journal,
            self.descriptor(),
            requests,
            config=self.transport_config,
            observation_only=observation_only,
        )

    def observe(self):
        result, _ = self.transport.request("GET", self.path + "/observe", self.payload("observe"))
        if result == {"observed": False}:
            return None
        if (
            not isinstance(result, dict)
            or set(result) != {"observed", "sha", "ref", "state", "pr"}
            or result["observed"] is not True
            or result["state"] != "closed"
            or result["sha"] != self.prepared["core"]["head"]
            or result["ref"] != self.revision_policy["integration_branch"]
            or result["pr"] != self.policy["probe"]
        ):
            raise PolicyError("Probe close readback differs from its exact original effect")
        if not owned_attempt(self.journal, self.root, self.prepared["core"]):
            raise PolicyError(
                "Closed probe has no potentially started pipeline close; reconcile external closure"
            )
        return {k: v for k, v in result.items() if k != "observed"}


def reconcile(config, journal, http, operation, *, control_key):
    action = action_for(config, journal, http, operation["run_id"], control_key)
    if operation != action.descriptor():
        raise PolicyError("Probe close recovery changed its original descriptor")
    refused = action.reconcile_refusal(observation_only=True)
    return refused if refused is not None else action.perform()


def action_for(config, journal, http, root, key, *, observation_only=True):
    records = [e["data"] for e in journal.events(root) if e["kind"] == "epic_target_probe_prepared"]
    cls = Actions
    if (
        len(records) == 1
        and records[0].get("body", {}).get("schema_version") == "epic-target-repo-probe-prepared/v1"
    ):
        from .target_repo_probe_client import Actions as RepositoryActions

        cls = RepositoryActions
    return cls(config, journal, http, root, key, observation_only=observation_only)

"""Repository target actions reuse original write-ahead and exact Git readback."""

import time

from . import epic_integration_contract as contract
from . import (
    target_client,
    target_prepare,
    target_repo,
    target_repo_authority,
    target_repo_retry,
    target_repo_witness,
    target_revision,
)
from .domain import PolicyError
from .target_repo_transport import Transport


class Actions(target_client.Actions):
    METHOD = "TARGET_REPO_REVISION"

    def __init__(self, config, journal, http, root, key, *, observation_only=True):
        self.config, self.journal, self.http, self.root, self.key = config, journal, http, root, key
        self.observation_only = observation_only
        records = [e["data"] for e in journal.events(root) if e["kind"] == "epic_target_prepared"]
        if len(records) != 1:
            raise PolicyError("Repository target needs one original prepared witness")
        self.body = target_repo_witness.checked(records[0], config, root, key)
        self.original_digest = contract.identity(records[0])
        self.prepared, self.policy = self.body["prepared"], self.body["policy"]
        self.write_authority = self.body["write"]
        self.renewals = target_repo_retry.values(
            self.body, journal, root, target_repo.policy_for_config(config), key
        )
        if not observation_only and self.renewals:
            self.write_authority = self.renewals[-1]["write"]
        self._write_permit = self._active_hook = None
        self.transport = Transport(
            config,
            http,
            journal,
            root,
            key,
            target_repo.policy_for_config(config),
            self.body["capability"],
        )
        self.transport_config = self.transport.config
        self.path = "/repos/" + config["repository"] + "/epic-target-repo"

    @classmethod
    def prepare(cls, engine, root, identity, event, key, *, clock=time.time):
        prior = [e for e in engine.journal.events(root) if e["kind"] == "epic_target_prepared"]
        if prior:
            action = cls(engine.config, engine.journal, engine.http, root, key)
            # Reconcile a possibly submitted original effect before considering
            # a separately signed, proven-no-effect authority transition.
            if target_repo_retry.prepare(engine, action, identity, event, key, timestamp=clock()):
                return cls(
                    engine.config, engine.journal, engine.http, root, key, observation_only=False
                )
            return action
        ceiling = target_repo.policy_for_config(engine.config)
        capability = target_repo.create(engine, root, ceiling, key)
        policy, _ = target_repo.literal_policies(capability, ceiling, key)
        timestamp = int(clock())
        prepared = target_prepare.prepare(engine, root, policy, intent_timestamp=timestamp)
        frames = {
            purpose: target_revision.request(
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
        proof = target_repo_witness.create(
            engine.config, root, capability, prepared, frames, event, key
        )
        wire = target_repo_witness.payload(proof["body"], "write")
        target_repo_authority.owner_checked(wire, ceiling, key, engine.http)
        engine.journal.record(root, "epic_target_prepared", proof)
        return cls(engine.config, engine.journal, engine.http, root, key, observation_only=False)

    def payload(self, purpose):
        if purpose == "write" and not self.observation_only and self.renewals:
            retry = self.renewals[-1]
            return target_repo_retry.wire(self.body, retry["write"], retry["authorization"])
        return target_repo_witness.payload(self.body, purpose)

    def write_requests(self):
        payloads = [target_repo_witness.payload(self.body, "write")]
        payloads.extend(
            target_repo_retry.wire(self.body, r["write"], r["authorization"]) for r in self.renewals
        )
        return [{"method": self.METHOD, "path": self.path, "payload": p} for p in payloads]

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


def reconcile(config, journal, http, operation, *, control_key):
    action = Actions(config, journal, http, operation["run_id"], control_key)
    if operation != action.descriptor():
        raise PolicyError("Repository target recovery changed its original effect")
    refused = action.reconcile_refusal(observation_only=True)
    return refused if refused is not None else action.perform()

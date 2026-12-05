"""Repository probe close reuses final eligibility, write-ahead and exact readback."""

from . import epic_integration_contract as contract
from . import target_probe_client, target_repo, target_repo_authority, target_repo_probe_witness
from .domain import PolicyError
from .target_repo_transport import Transport


class Actions(target_probe_client.Actions):
    METHOD = "TARGET_REPO_PROBE_CLOSE"

    def __init__(self, config, journal, http, root, key, *, observation_only=True):
        self.config, self.journal, self.http, self.root, self.key = config, journal, http, root, key
        self.observation_only = observation_only
        records = [
            e["data"] for e in journal.events(root) if e["kind"] == "epic_target_probe_prepared"
        ]
        if len(records) != 1:
            raise PolicyError("Repository probe needs its one original prepared witness")
        self.body, self.original = target_repo_probe_witness.checked(
            records[0], config, journal, root, key
        )
        self.original_digest = contract.identity(records[0])
        self.prepared, self.policy = {"core": self.body["core"]}, self.body["policy"]
        self.revision_policy = self.original["policy"]
        self.write_authority = self.body["write"]
        self.renewals = target_repo_probe_witness.renewals(
            self.body, self.original, config, journal, root, key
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
            self.original["capability"],
        )
        self.transport_config = self.transport.config
        self.path = "/repos/" + config["repository"] + "/epic-target-repo/probe-close"

    @classmethod
    def authorize_owner(cls, engine, root, original, core, frames, key, native_event):
        auth = target_repo_probe_witness.authorization(
            original, frames["write"], native_event, engine.config, key
        )
        target_repo_authority.owner_checked(
            target_repo_probe_witness.wire(original, frames["write"], auth),
            target_repo.policy_for_config(engine.config),
            key,
            engine.http,
        )

    @classmethod
    def seal(cls, body, engine, root, original, key, native_event):
        return target_repo_probe_witness.seal(body, engine.config, original, native_event, key)

    @classmethod
    def seal_retry(cls, body, engine, root, original, key, native_event):
        value = {**body, "schema_version": "epic-target-repo-probe-retry/v1"}
        value["authorization"] = target_repo_probe_witness.authorization(
            original, body["write"], native_event, engine.config, key
        )
        return contract.signed(value, key)

    def payload(self, purpose):
        auth = self.body["owner_authority"][purpose]
        frame = self.body[purpose]
        if purpose == "write" and not self.observation_only and self.renewals:
            frame, auth = self.renewals[-1]["write"], self.renewals[-1]["authorization"]
        return target_repo_probe_witness.wire(self.original, frame, auth)

    def write_requests(self):
        payloads = [
            target_repo_probe_witness.wire(
                self.original, self.body["write"], self.body["owner_authority"]["write"]
            )
        ]
        payloads.extend(
            target_repo_probe_witness.wire(self.original, r["write"], r["authorization"])
            for r in self.renewals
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

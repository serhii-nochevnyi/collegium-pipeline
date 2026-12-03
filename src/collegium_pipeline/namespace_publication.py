"""Explicit child publication authority; immutable witnesses precede checkpoints."""

import hmac
import json
import time

from . import epic_integration_contract as contract
from . import epic_namespace as namespace
from .artifacts import Artifacts
from .config import config_digest
from .domain import PolicyError, digest
from .namespace_client import Contexts, namespace_policy, role_for_config


def signed_checked(value, key):
    if (
        not isinstance(value, dict)
        or set(value) != {"body", "mac"}
        or not hmac.compare_digest(str(value["mac"]), contract.signed(value["body"], key)["mac"])
    ):
        raise PolicyError("Namespace publication witness authentication differs")
    return value["body"]


class Authority:
    def __init__(
        self, config, journal, http, artifacts, child, key, identity, *, observation_only=False
    ):
        if role_for_config(config) != "child":
            raise PolicyError("Publication authority requires the registered child role")
        self.config, self.journal, self.child = config, journal, child
        self.key, self.identity, self.observation_only = key, identity, observation_only
        self.root = config["epic_origin"]["root_id"]
        if not any(e["kind"] == "epic_context_reference" for e in journal.events(self.root)):
            raise PolicyError("Child publication requires separately prepared graph context")
        self.artifacts = artifacts if isinstance(artifacts, Artifacts) else Artifacts(artifacts)
        self.contexts = Contexts(config, journal, http, self.artifacts, self.root, key, identity)
        doc = self.contexts.reference
        if child not in self.contexts_context()["children"].values():
            raise PolicyError("Publication authority cannot borrow a root or another child")
        if doc["ref"] != self.contexts.ref:
            raise PolicyError("Publication context reference changed")
        self.prepared = None

    def contexts_context(self):
        from .namespace_client import context_value

        return context_value(self.config, self.journal, self.root)

    def delivery(self):
        row = self.journal.connection.execute(
            "SELECT document FROM deliveries WHERE run_id=?", (self.child,)
        ).fetchone()
        if not row:
            raise PolicyError("Child publication lacks its canonical delivery revision")
        return json.loads(row[0])

    def target(self, github):
        doc = json.loads(
            self.journal.connection.execute(
                "SELECT document FROM epics WHERE run_id=?", (self.root,)
            ).fetchone()[0]
        )
        head = contract.sha(github.ref(self.config["base_branch"]))
        if (
            head != doc.get("native_head")
            or doc["epic_publication"]["bootstrap"]["state"] != "ready"
        ):
            raise PolicyError("Child target is not the graph's accepted integration head")
        return head

    def target_for_pr(self, github, branch, head, source_base):
        events = [
            e["data"] for e in self.journal.events(self.child) if e["kind"] == "namespace_pr_target"
        ]
        binding = {
            "schema_version": "namespace-pr-target/v1",
            "origin": self.config["epic_origin"],
            "config_digest": config_digest(self.config),
            "child_id": self.child,
            "branch": branch,
            "head": head,
            "source_base": source_base,
        }
        if events:
            value = signed_checked(events[-1], self.key)
            if {k: v for k, v in value.items() if k != "target_base"} != binding:
                raise PolicyError("Original child PR target or source revision changed")
            return contract.sha(value["target_base"])
        if self.observation_only:
            raise PolicyError("Unknown PR publication has no frozen target")
        if branch != "collegium/" + self.child:
            raise PolicyError("Child PR branch differs from its canonical membership")
        value = {**binding, "target_base": self.target(github)}
        self.journal.record(self.child, "namespace_pr_target", contract.signed(value, self.key))
        return value["target_base"]

    def witness(self, descriptor, sequence):
        matches = [
            e["data"]
            for e in self.journal.events(self.child)
            if e["kind"] == "namespace_publication_prepared"
            and e["data"]["intent_sequence"] == sequence
        ]
        if not matches:
            return None
        if len(matches) != 1:
            raise PolicyError("A child publication intent has conflicting witnesses")
        event = matches[0]
        artifact = self.artifacts.get(event["artifact_digest"])
        if set(artifact) != {"proof", "seal"}:
            raise PolicyError("Unknown child publication artifact")
        seal = signed_checked(artifact["seal"], self.key)
        body = namespace.verified_request(
            artifact["proof"], namespace_policy(self.config, "child"), self.key
        )
        from .native_broker import encode_request, mutation_request

        request = mutation_request(
            self.config["repository"], descriptor["operation"], descriptor["payload"]
        )
        if (
            descriptor["run_id"] != self.child
            or seal
            != {
                "schema_version": "namespace-publication/v1",
                "descriptor_digest": digest(descriptor),
                "intent_sequence": sequence,
                "request_digest": digest(request),
                "proof_digest": digest(artifact["proof"]),
            }
            or event
            != {
                "intent_sequence": sequence,
                "artifact_digest": event["artifact_digest"],
                "descriptor_digest": digest(descriptor),
            }
            or body["operation"] != "child-request"
            or body["purpose"] != "write"
            or body["ref"] != self.contexts.ref
            or body["payload"].get("child_id") != self.child
            or body["payload"].get("request")
            != encode_request(request, compress=self.config.get("broker_compress_requests", False))
        ):
            raise PolicyError("Prepared child request differs from its original intent")
        return artifact["proof"]

    def intent_checked(self, descriptor, sequence):
        if (
            set(descriptor) != {"kind", "run_id", "key", "operation", "payload"}
            or descriptor["kind"] != "broker"
        ):
            raise PolicyError("Child publication requires an exact broker descriptor")
        if (
            descriptor["operation"] in {"draft", "ready"}
            and namespace_policy(self.config, "child").get("child_pr", {}).get("mode_changes")
            is not True
        ):
            raise PolicyError("Child PR mode requires its explicit namespace capability")
        identity = digest(
            {
                "run": self.child,
                "key": descriptor["key"],
                "operation": descriptor["operation"],
                "payload": descriptor["payload"],
            }
        )
        intents = [
            e
            for e in self.journal.events(self.child)
            if e["kind"] == "broker_intent" and e["data"]["key"] == descriptor["key"]
        ]
        if (
            not intents
            or intents[-1]["sequence"] != sequence
            or intents[-1]["data"]
            != {
                "key": descriptor["key"],
                "identity": identity,
                "operation": descriptor["operation"],
            }
        ):
            raise PolicyError("Child publication no longer owns its original broker intent")

    def prepare(self, github, descriptor, sequence):
        if self.observation_only or descriptor["run_id"] != self.child:
            raise PolicyError("Observation authority cannot prepare a child write")
        self.intent_checked(descriptor, sequence)
        proof = self.witness(descriptor, sequence)
        if proof is None:
            from .native_broker import encode_request, mutation_request

            doc = self.delivery()
            request = mutation_request(
                self.config["repository"], descriptor["operation"], descriptor["payload"]
            )
            from .namespace_revisions import model_base

            source = model_base(self, github, doc, self.target(github))
            head = None if descriptor["operation"] == "branch" else contract.sha(doc["head"])
            target = self.target(github)
            if descriptor["operation"] == "pr":
                target = self.target_for_pr(github, doc["branch"], head, source)
            issued = int(time.time())
            proof = namespace.signed_request(
                namespace_policy(self.config, "child"),
                self.contexts.ref,
                "child-request",
                {
                    "child_id": self.child,
                    "revision": {"head": head, "base": target, "source_base": source},
                    "request": encode_request(
                        request, compress=self.config.get("broker_compress_requests", False)
                    ),
                },
                self.identity,
                self.key,
                purpose="write",
                issued_at=issued,
                expires_at=issued + min(7200, self.config.get("max_delivery_seconds", 3600) + 120),
            )
            namespace.verified_request(proof, namespace_policy(self.config, "child"), self.key)
            seal = contract.signed(
                {
                    "schema_version": "namespace-publication/v1",
                    "descriptor_digest": digest(descriptor),
                    "intent_sequence": sequence,
                    "request_digest": digest(request),
                    "proof_digest": digest(proof),
                },
                self.key,
            )
            artifact = self.artifacts.put({"proof": proof, "seal": seal})
            self.journal.record(
                self.child,
                "namespace_publication_prepared",
                {
                    "intent_sequence": sequence,
                    "artifact_digest": artifact,
                    "descriptor_digest": digest(descriptor),
                },
            )
            proof = self.witness(descriptor, sequence)
        self.prepared = (descriptor, sequence, proof)

    def mutate(self, transport, operation, payload):
        if self.observation_only or self.prepared is None:
            raise PolicyError("Child write requires its prepared checkpoint witness")
        descriptor, sequence, _ = self.prepared
        if descriptor["operation"] != operation or descriptor["payload"] != payload:
            raise PolicyError("Child write changed after its checkpoint was prepared")
        self.intent_checked(descriptor, sequence)
        proof = self.witness(descriptor, sequence)
        attempts = [
            e
            for e in self.journal.events(self.child)
            if e["kind"] == "effect_attempt"
            and e["data"]["operation"] == descriptor
            and e["sequence"] > sequence
        ]
        if not attempts or self.journal.effect_not_started(descriptor):
            raise PolicyError("Prepared child publication has not passed its checkpoint boundary")
        return transport.request(
            "NS_ACTION", "/repos/" + self.config["repository"] + "/epic-namespace", proof
        )[0]

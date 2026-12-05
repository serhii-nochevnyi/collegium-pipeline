import base64
import json
import time
from contextlib import nullcontext
from pathlib import Path

from . import epic_namespace as namespace
from .artifacts import Artifacts
from .config import config_digest
from .domain import PolicyError, digest
from .epic_templates import config_origin_checked, validate_membership


def role_for_config(config):
    if not config.get("epic_origin"):
        return None
    config_origin_checked(config)
    spec, active = config["epic_delivery"], config["native_broker"]
    if active == spec["final_broker"]:
        return None
    for role, name in (("child", "native_broker"), ("integration", "integration_broker")):
        if active == spec[name]:
            return role
    raise PolicyError("Derived epic selected an unregistered namespace broker role")


def role_config(config, role):
    if role not in {"child", "integration"}:
        raise PolicyError("Unknown namespace broker role")
    return {
        **config,
        "native_broker": config["epic_delivery"][
            "native_broker" if role == "child" else "integration_broker"
        ],
    }


def namespace_policy(config, role=None):
    from .epic_profile import configured

    role = role or role_for_config(config)
    spec = configured(role_config(config, "child"))
    capabilities = {}
    if config.get("pr_draft") or config.get("repair_pr_mode") == "draft":
        capabilities = {
            "child_pr": {
                "draft": config.get("pr_draft", False),
                "mode_changes": config.get("repair_pr_mode") == "draft",
            }
        }
    return namespace.policy_checked(
        {
            "schema_version": "epic-namespace-policy/v2"
            if capabilities
            else "epic-namespace-policy/v1",
            **capabilities,
            "role": role,
            **{
                k: config[k]
                for k in ("server", "project_id", "repository", "repository_id", "allowed_paths")
            },
            "owner": config["recovery_store"]["owner"],
            "final_branch": spec["final_branch"],
            "integration_namespace": namespace.NAMESPACE,
            "required_checks": [
                {"name": n, "app_slug": spec["required_check_apps"][n]}
                for n in config["required_checks"]
            ],
        }
    )


def idempotent_cache_request(config, method, path, proof):
    role = role_for_config(config)
    if (
        role is None
        or method != "NS_CONTEXT"
        or path != "/repos/" + config["repository"] + "/epic-context"
    ):
        raise PolicyError("Only the typed namespace cache may use idempotent RPC replay")
    policy = namespace_policy(config, role)
    body = proof.get("body") if isinstance(proof, dict) else None
    if (
        not isinstance(body, dict)
        or body.get("schema_version") != "epic-namespace-rpc/v1"
        or body.get("role") != role
        or body.get("purpose") != "context-write"
        or body.get("operation") not in {"context-part", "context-finish"}
    ):
        raise PolicyError("Idempotent cache replay cannot carry repository write authority")
    ref = namespace.ref_checked(body["ref"], policy)
    if ref["origin"] != config["epic_origin"] or ref["config_digest"] != config_digest(
        role_config(config, "child")
    ):
        raise PolicyError("Idempotent cache request belongs to another frozen profile")


def context_value(config, journal, root):
    if config_origin_checked(config)["root_id"] != root or journal.get(root)[
        "config_digest"
    ] != config_digest(config):
        raise PolicyError("Context document belongs to another frozen profile")
    validate_membership(journal, config)
    doc = json.loads(
        journal.connection.execute("SELECT document FROM epics WHERE run_id=?", (root,)).fetchone()[
            0
        ]
    )
    return {
        "schema_version": "epic-context/v1",
        "origin": config["epic_origin"],
        "config_digest": config_digest(config),
        "graph_digest": doc["graph_digest"],
        "ceiling_digest": namespace.ceiling_digest(namespace_policy(config, "child")),
        "target_head": doc["epic_publication"]["target_head"],
        "intake": doc.get("epic_intake", {"source": "snapshot"}),
        "graph": doc["graph"],
        "children": {k: n["run_id"] for k, n in doc["nodes"].items()},
    }


def validated_artifact(config, journal, root, reference, artifacts):
    if artifacts is None:
        raise PolicyError("Context recovery requires its original immutable artifact")
    if not isinstance(artifacts, Artifacts):
        if not Path(artifacts).is_dir():
            raise PolicyError("Context recovery artifact directory is missing")
        artifacts = Artifacts(artifacts)
    try:
        original = artifacts.get(reference["artifact_digest"])
        if (
            set(original) != {"schema_version", "ref", "parts"}
            or original["schema_version"] != "epic-context-artifact/v1"
        ):
            raise PolicyError("Unknown immutable context artifact shape")
        parts = [base64.b64decode(p, validate=True) for p in original["parts"]]
        if reference["ref"] != original["ref"] or reference["part_digests"] != [
            namespace.sha(p) for p in parts
        ]:
            raise PolicyError("Frozen namespace context manifest differs from its artifact")
        if namespace.decoded_context(
            b"".join(parts), original["ref"], namespace_policy(config, "child")
        ) != context_value(config, journal, root):
            raise PolicyError("Frozen context artifact differs from its graph, children or target")
        if (
            any(
                len(p) != min(namespace.PART, original["ref"]["packed_size"] - n * namespace.PART)
                for n, p in enumerate(parts)
            )
            or len(parts) != (original["ref"]["packed_size"] + namespace.PART - 1) // namespace.PART
        ):
            raise PolicyError("Context artifact part boundaries changed")
        return original
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PolicyError("Context recovery artifact is missing or changed") from exc


class Contexts:
    def __init__(self, config, journal, http, artifacts, root, key, identity, *, clock=time.time):
        self.config, self.journal, self.http, self.artifacts = config, journal, http, artifacts
        self.root, self.key, self.identity, self.clock = root, key, identity, clock
        if (
            not key
            or identity.get("automation_id") != config["recovery_store"]["owner"]
            or config_origin_checked(config)["root_id"] != root
            or config_digest(config) != journal.get(root)["config_digest"]
        ):
            raise PolicyError("Namespace cache authority differs from its canonical epic")
        value = context_value(config, journal, root)
        references = [
            e["data"] for e in journal.events(root) if e["kind"] == "epic_context_reference"
        ]
        if references:
            previous = references[-1]
            original = validated_artifact(config, journal, root, previous, artifacts)
            self.ref, self.artifact = original["ref"], previous["artifact_digest"]
            self.reference = previous
        else:
            ref, parts = namespace.packed_context(value, namespace_policy(config, "child"))
            self.ref = ref
            self.artifact = artifacts.put(
                {"schema_version": "epic-context-artifact/v1", "ref": ref, "parts": parts}
            )
            self.reference = {
                "artifact_digest": self.artifact,
                "ref": self.ref,
                "part_digests": [namespace.sha(base64.b64decode(p, validate=True)) for p in parts],
                "observations": {
                    role: self.proof(role, "context-observe", None, purpose="observe")
                    for role in ("child", "integration")
                },
            }
            journal.record(root, "epic_context_reference", self.reference)

    def transport(self, role):
        from .native_broker import ScriptTransport

        return ScriptTransport(
            role_config(self.config, role), self.http, self.journal, self.root, control_key=True
        )

    def proof(self, role, operation, payload, *, purpose):
        issued = int(self.clock())
        return namespace.signed_request(
            namespace_policy(self.config, role),
            self.ref,
            operation,
            payload,
            self.identity,
            self.key,
            purpose=purpose,
            issued_at=issued,
            expires_at=issued + min(7200, self.config.get("max_delivery_seconds", 3600) + 120),
        )

    def observe(self, role):
        proof = self.reference["observations"][role]
        body = namespace.verified_request(proof, namespace_policy(self.config, role), self.key)
        if (
            body["ref"] != self.ref
            or body["purpose"] != "observe"
            or body["operation"] != "context-observe"
            or body["payload"] is not None
        ):
            raise PolicyError("Frozen namespace cache observation authority changed")
        result, _ = self.transport(role).request(
            "GET", "/repos/" + self.config["repository"] + "/epic-context/observe", proof
        )
        complete = namespace.checked_receipt(result, proof["body"], self.key)
        return complete, result["body"]["parts"]

    def descriptor(self, role, index):
        operation = {
            "kind": "epic_context",
            "run_id": self.root,
            "payload": {
                "role": role,
                "artifact_digest": self.artifact,
                "context_digest": self.ref["context_digest"],
                "index": index,
            },
        }
        operation["key"] = "context:" + digest(operation)
        return operation

    def acknowledge(self, operation, *, observed):
        acknowledge(self.journal, operation, observed=observed)

    def prepare_role(self, role):
        complete, known = self.observe(role)
        value = self.artifacts.get(self.artifact)
        for index in [*range(len(value["parts"])), None]:
            operation = self.descriptor(role, index)
            part = value["parts"][index] if index is not None else None
            expected = (
                namespace.sha(base64.b64decode(part, validate=True)) if part is not None else None
            )
            if complete or index is not None and known.get(str(index)) == expected:
                self.acknowledge(operation, observed=True)
                continue
            if index is not None and str(index) in known:
                raise PolicyError("Observed context part differs from its accepted artifact")
            scope = nullcontext()
            if "aggregate_admission" in self.config:
                context = getattr(self.journal, "aggregate_native_controller", None)
                if context is None:
                    raise PolicyError("Graph cache requires its native aggregate controller")
                scope = context.context_scope(self, operation)
            with scope:
                self.journal.record(
                    self.root,
                    "epic_context_intent",
                    {"operation": operation, "idempotency_key": digest(operation)},
                )
                self.journal.checkpoint(operation)
                proof = self.proof(
                    role,
                    "context-part" if index is not None else "context-finish",
                    {"index": index, "data": part} if index is not None else None,
                    purpose="context-write",
                )
                response, _ = self.transport(role).request(
                    "NS_CONTEXT",
                    "/repos/" + self.config["repository"] + "/epic-context",
                    proof,
                    idempotent_context=True,
                )
            accepted = namespace.checked_receipt(response, proof["body"], self.key)
            if not accepted and (
                index is None or response["body"]["parts"].get(str(index)) != expected
            ):
                raise PolicyError("Context write returned no matching immutable acknowledgement")
            self.acknowledge(operation, observed=False)
            complete = accepted
            known.update(response["body"]["parts"])
        if not complete:
            raise PolicyError("Namespace context is not ready for repository actions")
        return {"role": role, "context_digest": self.ref["context_digest"], "complete": True}

    def prepare(self):
        return [self.prepare_role(role) for role in ("child", "integration")]


def acknowledge(journal, operation, *, observed):
    identity = digest(operation)
    rows = journal.connection.execute(
        "SELECT kind,data FROM events WHERE run_id=? "
        "AND kind IN ('epic_context_intent','epic_context_acknowledged') ORDER BY sequence DESC",
        (operation["run_id"],),
    )
    for kind, raw in rows:
        data = json.loads(raw)
        if kind == "epic_context_acknowledged" and data["operation_digest"] == identity:
            return
        if kind == "epic_context_intent" and data["idempotency_key"] == identity:
            break
    journal.record(
        operation["run_id"],
        "epic_context_acknowledged",
        {
            "operation_digest": identity,
            "context_digest": operation["payload"]["context_digest"],
            "role": operation["payload"]["role"],
            "index": operation["payload"]["index"],
            "observed": observed,
            "repository_mutation": False,
        },
    )


def pending(journal):
    found = {}
    for root, kind, raw in journal.connection.execute(
        "SELECT run_id,kind,data FROM events "
        "WHERE kind IN ('epic_context_intent','epic_context_acknowledged') ORDER BY sequence"
    ):
        data = json.loads(raw)
        if kind == "epic_context_intent":
            operation = data["operation"]
            if (
                operation.get("run_id") != root
                or operation.get("kind") != "epic_context"
                or data["idempotency_key"] != digest(operation)
            ):
                raise PolicyError("Cache intent is detached from its canonical run or operation")
            found[(root, data["idempotency_key"])] = operation
        else:
            found.pop((root, data["operation_digest"]), None)
    return list(found.values())


def recovery_request(config, journal, operation, *, key, artifacts):
    if not key or operation.get("kind") != "epic_context":
        raise PolicyError(
            "Context recovery requires its explicit controller key and typed operation"
        )
    root = operation["run_id"]
    validate_membership(journal, config)
    if config_origin_checked(config)["root_id"] != root:
        raise PolicyError("Cache recovery belongs to another canonical root")
    document = json.loads(
        journal.connection.execute("SELECT document FROM epics WHERE run_id=?", (root,)).fetchone()[
            0
        ]
    )
    references = [e["data"] for e in journal.events(root) if e["kind"] == "epic_context_reference"]
    if not references:
        raise PolicyError("Context recovery has no frozen cache reference")
    reference = references[-1]
    validated_artifact(config, journal, root, reference, artifacts)
    if (
        reference["ref"]["graph_digest"] != document["graph_digest"]
        or reference["ref"]["target_head"] != document["epic_publication"]["target_head"]
        or reference["ref"]["intake"] != document.get("epic_intake", {"source": "snapshot"})
    ):
        raise PolicyError("Cache recovery reference differs from its accepted graph or target")
    payload = operation["payload"]
    expected = {"kind": "epic_context", "run_id": root, "payload": payload}
    if operation != {**expected, "key": "context:" + digest(expected)} or set(payload) != {
        "role",
        "artifact_digest",
        "context_digest",
        "index",
    }:
        raise PolicyError("Context recovery descriptor changed")
    role, index = payload["role"], payload["index"]
    if (
        role not in {"child", "integration"}
        or payload["artifact_digest"] != reference["artifact_digest"]
        or payload["context_digest"] != reference["ref"]["context_digest"]
        or index is not None
        and (type(index) is not int or not 0 <= index < len(reference["part_digests"]))
    ):
        raise PolicyError("Context recovery belongs to another role or immutable transfer")
    policy = namespace_policy(config, role)
    proof = reference["observations"][role]
    body = namespace.verified_request(proof, policy, key)
    if (
        body["ref"] != reference["ref"]
        or body["purpose"] != "observe"
        or body["operation"] != "context-observe"
        or body["payload"] is not None
        or body["ref"]["origin"] != config["epic_origin"]
        or body["ref"]["config_digest"] != config_digest(config)
    ):
        raise PolicyError("Context observation authority differs from its frozen profile")
    return (
        role_config(config, role),
        {
            "method": "GET",
            "path": "/repos/" + config["repository"] + "/epic-context/observe",
            "payload": proof,
        },
        body,
        reference,
    )


def reconcile(config, journal, http, operation, *, key, artifacts):
    from .native_broker import ScriptTransport

    profile, request, body, reference = recovery_request(
        config, journal, operation, key=key, artifacts=artifacts
    )
    transport = ScriptTransport(profile, http, journal, operation["run_id"], control_key=True)
    response, _ = transport.request(request["method"], request["path"], request["payload"])
    complete = namespace.checked_receipt(response, body, key)
    index = operation["payload"]["index"]
    observed = (
        complete
        or index is not None
        and response["body"]["parts"].get(str(index)) == reference["part_digests"][index]
    )
    if observed:
        acknowledge(journal, operation, observed=True)
    return {
        "kind": "epic_context",
        "key": operation["key"],
        "observed": observed,
        "complete": complete,
        "repository_mutation": False,
    }

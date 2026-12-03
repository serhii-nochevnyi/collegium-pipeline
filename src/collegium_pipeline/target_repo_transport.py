"""Typed repository-target RPC transport reuses durable native run observation."""

import json

from . import epic_integration_contract as contract
from . import target_repo, target_repo_authority
from .config import config_digest
from .domain import PolicyError, digest
from .native_broker import ScriptTransport, binding_digest


class Transport(ScriptTransport):
    def __init__(self, config, http, journal, root, key, policy, capability, **kwargs):
        cap = target_repo.checked(capability, policy, key)
        if (
            cap["context"]["origin"]["root_id"] != root
            or cap["context"]["config_digest"] != config_digest(config)
            or cap["grant"] != config.get("epic_execution", {}).get("target_policy")
        ):
            raise PolicyError("Repository target transport belongs to another original root")
        if target_repo.policy_for_config(config) != policy:
            raise PolicyError("Repository target transport cannot replace its ceiling")
        self.policy, self.capability, self.key = policy, capability, key
        transport_config = {
            k: v
            for k, v in config.items()
            if k not in {"epic_origin", "epic_delivery", "epic_service_test", "pr_draft"}
        }
        transport_config["native_broker"] = cap["grant"]["helper_binding"]
        super().__init__(transport_config, http, journal, root, control_key=True, **kwargs)

    def scope(self):
        row, _ = self.http.request("GET", self.path)
        code, _ = self.http.request("GET", self.path + "/code")
        target = row.get("target") or {}
        expected = [
            {
                "type": "github_repository",
                "url": "https://github.com/" + self.config["repository"],
                "connection": self.config["github_connection_id"],
                "access": "contributor",
            }
        ]
        if (
            row.get("id") != self.binding["automation_id"]
            or row.get("project_id") != self.config["project_id"]
            or row.get("status") != "paused"
            or binding_digest(row, code) != self.binding["approved_digest"]
            or target.get("kind") != "script"
            or target.get("repositories") != expected
            or target.get("secrets") != ["project/PIPELINE_CONTROL_KEY"]
            or any(target.get(k) for k in ("variables", "mcp_servers"))
        ):
            raise PolicyError("Repository target helper differs from its frozen grant")
        files = code["current"]["files"]
        scopes = [
            p
            for p in files
            if p == "target_repo_scope.json" or p.endswith("/target_repo_scope.json")
        ]
        if len(scopes) != 1 or json.loads(files[scopes[0]]) != self.policy:
            raise PolicyError("Repository target helper ceiling differs")
        connections, _ = self.http.request(
            "GET", "/api/projects/" + self.config["project_id"] + "/github-connections"
        )
        own = [
            c for c in connections["connections"] if c["id"] == self.config["github_connection_id"]
        ]
        if len(own) != 1 or own[0].get("kind") != "github_app":
            raise PolicyError("Repository target helper needs its project's GitHub App")
        self.approved_files_digest = digest(files)
        if "aggregate_admission" in self.config:
            version = code["current"].get("version")
            if type(version) is not int or version < 1:
                raise PolicyError("Aggregate target needs the actual helper code version")
            self.approved_code_ref = "v" + str(version)
        return {"kind": "github_app", "credential_location": "native_egress_proxy"}

    def request(self, method, path, payload=None, *, idempotent_context=False):
        prefix = "/repos/" + self.config["repository"] + "/epic-target-repo"
        routes = {
            ("TARGET_REPO_REVISION", prefix): ("target", "write"),
            ("GET", prefix + "/observe"): ("target", "observe"),
            ("TARGET_REPO_PROBE_CLOSE", prefix + "/probe-close"): ("probe-close", "write"),
            ("GET", prefix + "/probe-close/observe"): ("probe-close", "observe"),
        }
        selected = routes.get((method, path))
        if selected is None or idempotent_context:
            raise PolicyError("Repository target transport permits only its four typed routes")
        auth, _, _ = target_repo_authority.checked(payload, self.policy, self.key)
        if (
            payload["capability"] != self.capability
            or (auth["operation"], auth["purpose"]) != selected
            or contract.identity(payload["capability"]) != auth["capability_digest"]
        ):
            raise PolicyError("Repository target RPC changed original admission or purpose")
        return super().request(method, path, payload)

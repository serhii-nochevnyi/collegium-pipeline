"""Validated operational configuration for the first local prototype."""

import json
import math
import re
from pathlib import Path

from .credentials import DEV_SERVER, MCP_ENDPOINTS
from .domain import PolicyError, digest

FIELDS = {
    "schema_version",
    "mode",
    "server",
    "mcp_endpoint",
    "space_id",
    "project_id",
    "github_connection_id",
    "repository",
    "repository_id",
    "base_branch",
    "required_checks",
    "external_action_checks",
    "external_action_wait_seconds",
    "workers",
    "execution_enabled",
    "max_cost_usd",
    "max_repair_attempts",
    "execution_profile",
    "max_stage_seconds",
    "max_stage_attempts",
    "max_total_tokens",
    "broker_enabled",
    "allowed_paths",
    "validation_commands",
    "ci_timeout_seconds",
    "max_delivery_seconds",
    "max_worker_jobs",
    "broker_transport",
    "native_broker",
    "recovery_store",
    "repair_pr_mode",
    "pr_draft",
    "pr_description",
    "prepare_dependencies",
    "validation_timeout_seconds",
    "model_policy",
    "model_connection",
    "model_connection_id",
    "service_test",
    "repair_validation_commands",
    "broker_reads",
    "reuse_worker_sessions",
    "broker_allow_paused_triggers",
    "broker_compress_requests",
    "scheduling",
    "epic",
    "epic_service_test",
    "epic_delivery",
    "epic_origin",
    "epic_execution",
    "investigation",
    "candidate_export",
    "aggregate_admission",
}


def load_config(path: str | Path) -> dict:
    config = json.loads(Path(path).read_text())
    if "prepare_dependencies" in config and type(config["prepare_dependencies"]) is not bool:
        raise PolicyError("Dependency preparation must be an explicit boolean")
    if "pr_description" in config and (
        not isinstance(config["pr_description"], str)
        or not 1 <= len(config["pr_description"].strip()) <= 8000
    ):
        raise PolicyError("PR description must be bounded nonempty text")
    if not isinstance(config, dict) or set(config) - FIELDS:
        raise PolicyError("Unknown pilot configuration fields")
    if "aggregate_admission" in config:
        from scripts.aggregate.controller import settings_checked

        settings_checked(config)
    if "candidate_export" in config:
        if type(config["candidate_export"]) is not bool:
            raise PolicyError("Candidate export must be an explicit boolean")
        if config["candidate_export"] and (
            config.get("server") != DEV_SERVER
            or config.get("repository") != "serhii-nochevnyi/collegium-pipeline"
            or config.get("model_policy") != "claude"
            or any(b.get("harness") != "claude-code" for b in config.get("workers", {}).values())
        ):
            raise PolicyError("Candidate export requires the DEV pipeline Claude bindings")
    if "epic_service_test" in config:
        spec = config["epic_service_test"]
        if (
            not isinstance(spec, dict)
            or set(spec)
            not in (
                {"suite_id", "hold_seconds", "baseline", "main_sha", "expires_at"},
                {"suite_id", "hold_seconds", "baseline", "main_sha", "expires_at", "revision"},
            )
            or type(spec.get("revision", 1)) is not int
            or spec.get("revision", 1) not in {1, 2}
            or not isinstance(spec["suite_id"], str)
            or not re.fullmatch(r"[a-f0-9-]{36}", spec["suite_id"])
            or type(spec["hold_seconds"]) is not int
            or spec["hold_seconds"] not in {0, 120}
            or any(
                not isinstance(spec[k], str) or not re.fullmatch(r"[a-f0-9]{40}", spec[k])
                for k in ("baseline", "main_sha")
            )
            or type(spec["expires_at"]) is not int
            or config.get("base_branch") != "collegium/" + spec["suite_id"]
        ):
            raise PolicyError("Only the fixed isolated epic service diagnostic is supported")
    if "investigation" in config:
        from .investigation_policy import validate_policy

        validate_policy(config["investigation"])
        if config.get("broker_enabled") is not False:
            raise PolicyError("Investigation never grants publication authority")
        if config.get("model_policy") != "claude":
            raise PolicyError("Investigation requires the configured private Claude policy")
    if config.get("schema_version") != "pilot/v1" or config.get("mode") != "local_serial_prototype":
        raise PolicyError("Only the explicit local serial prototype is supported")
    wait = config.get("external_action_wait_seconds", 0)
    if type(wait) is not int or not 0 <= wait <= config.get("ci_timeout_seconds", 900):
        raise PolicyError("External action wait must fit the CI deadline")
    if config.get("execution_profile", "delivery") not in {"delivery", "readiness"}:
        raise PolicyError("Unknown execution profile")
    if config.get("model_policy", "codex") not in {"codex", "claude"}:
        raise PolicyError("Unknown model policy")
    if config.get("model_policy") == "claude" and (
        not isinstance(config.get("model_connection"), str)
        or not (
            config["model_connection"].startswith("project/")
            or (
                config.get("server") == DEV_SERVER
                and config["model_connection"] == "platform/litellm"
            )
        )
        or not isinstance(config.get("model_connection_id"), str)
        or not config["model_connection_id"].startswith("mcn_")
    ):
        raise PolicyError("Claude requires an explicit project model connection and identity")
    if config.get("server") not in MCP_ENDPOINTS:
        raise PolicyError("No credentials are forwarded to an unverified server")
    if config.get("mcp_endpoint") != MCP_ENDPOINTS[config["server"]]:
        raise PolicyError("Unverified Collegium MCP endpoint")
    for field in ("space_id", "project_id", "github_connection_id", "repository", "base_branch"):
        if not isinstance(config.get(field), str) or not config[field].strip():
            raise PolicyError(f"Missing configuration: {field}")
    if type(config.get("repository_id")) is not int or config["repository_id"] <= 0:
        raise PolicyError("Immutable repository ID is required")
    if type(config.get("execution_enabled")) is not bool:
        raise PolicyError("execution_enabled must be a boolean")
    if not isinstance(config.get("workers"), dict):
        raise PolicyError("workers must be an explicit role mapping")
    checks = config.get("required_checks")
    if (
        not isinstance(checks, list)
        or not checks
        or any(not isinstance(c, str) or not c for c in checks)
    ):
        raise PolicyError("An explicit nonempty CI check list is required")
    external = config.get("external_action_checks", [])
    if (
        not isinstance(external, list)
        or any(not isinstance(c, str) or c not in checks for c in external)
        or len(external) != len(set(external))
    ):
        raise PolicyError("External action checks must be unique required CI checks")
    if type(config.get("max_repair_attempts")) is not int or config["max_repair_attempts"] < 0:
        raise PolicyError("Invalid repair limit")
    limit = config.get("max_cost_usd")
    if limit is not None and (
        type(limit) not in (int, float) or not math.isfinite(limit) or limit <= 0
    ):
        raise PolicyError("Cost ceiling must be positive")
    if config["execution_enabled"] and (limit is None or not config["workers"]):
        raise PolicyError("Execution requires workers and an explicit cost ceiling")
    for field in (
        "max_stage_seconds",
        "validation_timeout_seconds",
        "max_stage_attempts",
        "max_total_tokens",
        "ci_timeout_seconds",
        "max_delivery_seconds",
        "max_worker_jobs",
    ):
        if field in config and (type(config[field]) is not int or config[field] <= 0):
            raise PolicyError(f"{field} must be a positive integer")
    if "broker_enabled" in config:
        if type(config["broker_enabled"]) is not bool:
            raise PolicyError("broker_enabled must be boolean")
        paths = config.get("allowed_paths")
        commands = config.get("validation_commands")
        if (
            not isinstance(paths, list)
            or not paths
            or any(
                not isinstance(p, str)
                or not p
                or p.startswith("/")
                or ".." in p.split("/")
                or ".git" in p.split("/")
                for p in paths
            )
        ):
            raise PolicyError("Explicit allowed file paths/prefixes are required")
        if (
            not isinstance(commands, list)
            or not commands
            or any(
                not isinstance(c, list)
                or not c
                or any(not isinstance(v, str) or not v or "\x00" in v for v in c)
                for c in commands
            )
        ):
            raise PolicyError("Explicit validation argv commands are required")
        if "repair_validation_commands" in config:
            commands = config["repair_validation_commands"]
            if (
                not isinstance(commands, list)
                or not commands
                or any(
                    not isinstance(c, list)
                    or not c
                    or any(not isinstance(v, str) or not v or "\x00" in v for v in c)
                    for c in commands
                )
            ):
                raise PolicyError("Explicit repair validation argv commands are required")
        if config["broker_enabled"] and (
            not config["execution_enabled"]
            or config.get("execution_profile", "delivery") != "delivery"
        ):
            raise PolicyError("Write broker requires enabled delivery profile")
    transport = config.get("broker_transport", "environment")
    if transport not in {"environment", "collegium_script"}:
        raise PolicyError("Unknown broker transport")
    if config.get("broker_reads", "native_script") not in {"native_script", "local_gh"}:
        raise PolicyError("Unknown broker read transport")
    if type(config.get("reuse_worker_sessions", False)) is not bool:
        raise PolicyError("reuse_worker_sessions must be boolean")
    if config.get("reuse_worker_sessions") and (
        "aggregate_admission" not in config or transport != "collegium_script"
    ):
        raise PolicyError("Session reuse requires the metered native worker route")
    if type(config.get("broker_allow_paused_triggers", False)) is not bool:
        raise PolicyError("broker_allow_paused_triggers must be boolean")
    if type(config.get("broker_compress_requests", False)) is not bool:
        raise PolicyError("broker_compress_requests must be boolean")
    if type(config.get("pr_draft", False)) is not bool:
        raise PolicyError("pr_draft must be boolean")
    if config.get("repair_pr_mode", "draft") not in {"draft", "keep_ready"}:
        raise PolicyError("Unknown repair PR mode")
    if transport == "collegium_script":
        binding = config.get("native_broker")
        if (
            not isinstance(binding, dict)
            or set(binding) != {"automation_id", "approved_digest"}
            or not isinstance(binding["automation_id"], str)
            or not binding["automation_id"].startswith("aut_")
            or not isinstance(binding["approved_digest"], str)
            or len(binding["approved_digest"]) != 64
        ):
            raise PolicyError("A pinned native broker binding is required")
        if config.get("repair_pr_mode") not in {"keep_ready", "draft"}:
            raise PolicyError("Native egress requires an explicit repair PR mode")
    if "recovery_store" in config:
        binding = config["recovery_store"]
        if (
            not isinstance(binding, dict)
            or set(binding) != {"automation_id", "approved_digest", "owner"}
            or not re.fullmatch(r"aut_[A-Za-z0-9]+", str(binding.get("automation_id", "")))
            or not re.fullmatch(r"aut_[A-Za-z0-9]+", str(binding.get("owner", "")))
            or not re.fullmatch(r"[a-f0-9]{64}", str(binding.get("approved_digest", "")))
            or binding["automation_id"] == binding["owner"]
        ):
            raise PolicyError("A distinct pinned independent recovery store is required")
    if "service_test" in config:
        gate = config["service_test"]
        if (
            not isinstance(gate, dict)
            or set(gate)
            != {
                "initial_changes_digest",
                "repaired_changes_digest",
                "check_name",
                "failure_signature",
                "test_name",
            }
            or any(not isinstance(v, str) or not v for v in gate.values())
            or any(
                not re.fullmatch(r"[0-9a-f]{64}", gate[k])
                for k in ("initial_changes_digest", "repaired_changes_digest")
            )
            or gate["initial_changes_digest"] == gate["repaired_changes_digest"]
            or gate["check_name"] not in config["required_checks"]
            or not config.get("repair_validation_commands")
        ):
            raise PolicyError(
                "Service test requires exact distinct fixture digests and CI diagnostic"
            )
    if "scheduling" in config:
        from .capacity import limits

        limits(config)
    if "epic" in config:
        policy = config["epic"]
        if not isinstance(policy, dict) or set(policy) != {
            "max_tickets",
            "max_total_tokens",
            "integration_token_reserve",
            "jira",
            "scopes",
        }:
            raise PolicyError("Invalid epic settings")
        if (
            any(
                type(policy[k]) is not int or policy[k] <= 0
                for k in ("max_tickets", "max_total_tokens", "integration_token_reserve")
            )
            or policy["max_tickets"] > 100
            or policy["integration_token_reserve"] >= policy["max_total_tokens"]
        ):
            raise PolicyError("Invalid epic budgets")
        if not isinstance(policy["scopes"], dict):
            raise PolicyError("Epic scopes must be an explicit issue-key mapping")
        for scope in policy["scopes"].values():
            from .capacity import checked_paths

            if not isinstance(scope, dict) or set(scope) != {"paths", "resources"}:
                raise PolicyError("Invalid Jira ticket scope")
            checked_paths(scope["paths"], config["allowed_paths"])
            if scope["resources"] is not None and (
                not isinstance(scope["resources"], list)
                or any(not isinstance(r, str) or not r for r in scope["resources"])
            ):
                raise PolicyError("Invalid Jira shared resource scope")
        jira = policy["jira"]
        if jira is not None and (
            not isinstance(jira, dict)
            or set(jira)
            not in (
                {"cloud_id", "epic_type_id", "blocks_link_type_id"},
                {"cloud_id", "epic_type_id", "blocks_link_type_id", "dependency_links"},
            )
            or any(
                not isinstance(v, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,100}", v)
                for k, v in jira.items()
                if k != "dependency_links"
            )
        ):
            raise PolicyError("Jira needs explicit cloud/type/block-link identities")
        if jira is not None and "dependency_links" in jira:
            links = jira["dependency_links"]
            if (
                not isinstance(links, list)
                or len(links) > 16
                or any(
                    not isinstance(link, dict)
                    or set(link) != {"type_id", "direction"}
                    or not isinstance(link["type_id"], str)
                    or not re.fullmatch(r"[a-zA-Z0-9-]{1,100}", link["type_id"])
                    or link["direction"] not in {"inward", "outward"}
                    for link in links
                )
            ):
                raise PolicyError("Jira dependencies need explicit link IDs and directions")
    if "epic_execution" in config:
        from .epic_drive import policy_checked

        policy_checked(config["epic_execution"])
        if not config.get("epic_delivery") or not config.get("candidate_export"):
            raise PolicyError("Epic execution requires its artifact/profile binding")
    if "epic_delivery" in config:
        from .epic_profile import configured

        configured(config)
    if "epic_origin" in config:
        from .epic_templates import config_origin_checked

        config_origin_checked(config)
    return config


def config_digest(config: dict) -> str:
    return digest(config)

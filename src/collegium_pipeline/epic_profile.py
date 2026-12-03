"""Installed epic integration policy, independent of fixed service fixtures."""

import json
import re
from uuid import UUID

from .domain import PolicyError, digest


def checked(spec, config):
    fields = {
        "schema_version",
        "repository",
        "repository_id",
        "strategy",
        "integration_branch",
        "final_branch",
        "child_target",
        "child_merges",
        "final_target",
        "native_broker",
        "final_broker",
    }
    native = isinstance(spec, dict) and spec.get("schema_version") == "epic-delivery/v2"
    if native:
        fields |= {"integration_broker", "required_check_apps"}
    if not isinstance(spec, dict) or set(spec) != fields:
        raise PolicyError("Configure an explicit versioned epic-delivery profile")
    if native and (
        config.get("server") != "https://agentic-platform.infrateam-dev.xyz"
        or config.get("broker_transport") != "collegium_script"
    ):
        raise PolicyError("Native integration requires the installed DEV script transport")
    if native and (
        not isinstance(spec["required_check_apps"], dict)
        or set(spec["required_check_apps"]) != set(config["required_checks"])
        or any(not isinstance(a, str) or not a for a in spec["required_check_apps"].values())
    ):
        raise PolicyError("Native integration requires explicit CI provider pins")
    try:
        branch_id = spec["integration_branch"].removeprefix("collegium-integration/")
        canonical = "collegium-integration/" + str(UUID(branch_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise PolicyError("Epic integration branch needs an explicit owned UUID") from exc
    if (
        spec["schema_version"] not in {"epic-delivery/v1", "epic-delivery/v2"}
        or spec["repository"] != config["repository"]
        or type(spec["repository_id"]) is not int
        or spec["repository_id"] != config["repository_id"]
        or spec["strategy"] != "integration_branch"
        or spec["integration_branch"] != canonical
        or spec["final_branch"] == canonical
        or not isinstance(spec["final_branch"], str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", spec["final_branch"])
        or any(p in {"", ".", ".."} for p in spec["final_branch"].split("/"))
        or spec["final_branch"].endswith(("/", ".lock", "."))
        or ".." in spec["final_branch"]
        or spec["child_target"] != "reviewed_pr"
        or spec["child_merges"] != ("signed_integration" if native else "external_reviewed")
        or spec["final_target"] != "reviewed_pr"
        or spec["native_broker"] == spec["final_broker"]
    ):
        raise PolicyError("Epic profile scope, strategy or target authority differs")
    if native and spec["integration_broker"] in (spec["native_broker"], spec["final_broker"]):
        raise PolicyError("Integration authority requires its own separate App broker")
    for key in ("native_broker", "final_broker", *(["integration_broker"] if native else [])):
        value = spec[key]
        if (
            not isinstance(value, dict)
            or set(value) != {"automation_id", "approved_digest"}
            or not isinstance(value["automation_id"], str)
            or not re.fullmatch(r"aut_[a-f0-9]{32}", value["automation_id"])
            or not isinstance(value["approved_digest"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", value["approved_digest"])
        ):
            raise PolicyError("Epic brokers need explicit immutable identity/code pins")
    return spec


def settings(parent, spec):
    checked(spec, parent)
    if (
        parent["execution_enabled"]
        or parent["broker_enabled"]
        or "service_test" in parent
        or "epic_service_test" in parent
        or spec["final_branch"] != parent["base_branch"]
    ):
        raise PolicyError("Epic profile requires its disabled ordinary final-target settings")
    return {
        **parent,
        "base_branch": spec["integration_branch"],
        "native_broker": spec["native_broker"],
        "epic_delivery": spec,
    }


def configured(config):
    spec = checked(config["epic_delivery"], config)
    if (
        config["base_branch"] != spec["integration_branch"]
        or config["native_broker"] != spec["native_broker"]
    ):
        raise PolicyError("Epic execution differs from its frozen integration profile")
    return spec


def bind(engine, root, graph):
    spec = configured(engine.config)
    # One explicit integration ref is leased to one graph until owner closure.
    for row in engine.journal.connection.execute("SELECT run_id,document FROM epics"):
        if row[0] == root:
            continue
        prior = json.loads(row[1])
        binding = prior.get("epic_publication") or {}
        if binding.get("integration_branch") == spec["integration_branch"] and prior[
            "state"
        ] not in {"cancelled", "drained"}:
            raise PolicyError("Integration branch is already owned by another epic")
    github = engine.github_factory(root)
    github.scope()
    initial = github.ref(spec["integration_branch"])
    target = github.ref(spec["final_branch"])
    native = spec["schema_version"] == "epic-delivery/v2"
    if any(
        not isinstance(x, str) or not re.fullmatch(r"[a-f0-9]{40}", x)
        for x in ([target] if native and initial is None else [initial, target])
    ):
        raise PolicyError(
            "Create or explicitly adopt the configured integration and final refs first"
        )
    if not native and engine.contains(github, initial, target) is not True:
        raise PolicyError("Integration ref does not contain its current final target")
    # Native ensure performs the complete Git ancestry/CAS check after the durable
    # admission checkpoint; never issue a write inside this admission transaction.
    return {
        "profile_digest": digest(spec),
        "graph_digest": digest(graph),
        "integration_branch": spec["integration_branch"],
        "initial_head": initial,
        "target_branch": spec["final_branch"],
        "target_head": target,
        **(
            {"bootstrap": {"state": "pending", "expected_head": initial, "target_head": target}}
            if native
            else {}
        ),
    }


def integration_policy(config):
    spec = configured(config)
    if spec["schema_version"] != "epic-delivery/v2":
        raise PolicyError("Native actions require the explicit signed integration profile")
    return {
        "schema_version": "epic-integration-policy/v2",
        "child_refresh": True,
        "ci_probe": True,
        "server": config["server"],
        "project_id": config["project_id"],
        "owner": config["recovery_store"]["owner"],
        "repository": config["repository"],
        "repository_id": config["repository_id"],
        "integration_branch": spec["integration_branch"],
        "final_branch": spec["final_branch"],
        "allowed_paths": config["allowed_paths"],
        "required_checks": [
            {"name": name, "app_slug": spec["required_check_apps"][name]}
            for name in config["required_checks"]
        ],
    }


def publication_policy(config, root, doc, *, journal=None, control_key=None):
    spec = configured(config)
    binding = doc.get("epic_publication") or {}
    if (
        binding.get("profile_digest") != digest(spec)
        or binding.get("graph_digest") != doc["graph_digest"]
        or binding.get("integration_branch") != spec["integration_branch"]
        or binding.get("target_branch") != spec["final_branch"]
        or not isinstance(binding.get("target_head"), str)
        or not re.fullmatch(r"[a-f0-9]{40}", binding["target_head"])
    ):
        raise PolicyError("Final epic target differs from frozen admission")
    from .target_state import validated

    revision = validated(config, journal, root, doc, control_key)
    return {
        "epic_id": root,
        "repository": config["repository"],
        "base_branch": spec["final_branch"],
        "source_branch": spec["integration_branch"],
        "head": doc["integration_head"],
        "target_head": revision["base"] if revision else binding["target_head"],
        "allowed_paths": config["allowed_paths"],
        "native_broker": spec["final_broker"],
    }


def publication_config(config, policy):
    """Use one exact derived final-helper profile for execution and recovery."""
    actual = {
        **config,
        "execution_enabled": True,
        "broker_enabled": True,
        **{k: policy[k] for k in ("base_branch", "allowed_paths", "native_broker")},
    }
    actual.pop("epic_service_test", None)
    return actual


def recovery_base_compatible(left, right):
    """Only exact registry profiles may cross the explicitly paired base refs."""
    definitions = []
    for value in (left, right):
        if "epic_delivery" in value:
            definitions.append(configured(value))
    if not definitions:
        return False
    if len(definitions) == 1:
        spec = definitions[0]
        return {left["base_branch"], right["base_branch"]} == {
            spec["integration_branch"],
            spec["final_branch"],
        }
    return all(
        s["final_branch"] == definitions[0]["final_branch"]
        and s["final_broker"] == definitions[0]["final_broker"]
        for s in definitions
    )


def reconcile_publication(
    config, journal, github, operation, *, http=None, control_key=None, artifacts=None
):
    """Recover a final branch/PR using the frozen epic target, never mutate."""
    from .broker import PRBroker

    row = journal.connection.execute(
        "SELECT document FROM epics WHERE run_id=?", (operation["run_id"],)
    ).fetchone()
    if not row:
        raise PolicyError("Recovery final epic document is missing")
    doc = json.loads(row[0])
    final = doc.get("final_pr") or {}
    policy = publication_policy(
        config, operation["run_id"], doc, journal=journal, control_key=control_key
    )
    if (
        final.get("policy_digest") != digest(policy)
        or final.get("head") != policy["head"]
        or final.get("target_head") != policy["target_head"]
    ):
        raise PolicyError("Recovery final epic policy differs")
    actual = publication_config(config, policy)
    from .recovery_clients import observation_client

    github = observation_client(
        actual,
        journal,
        operation["run_id"],
        http=http,
        provided=github,
        control_key=control_key,
        artifacts=artifacts,
        canonical_config=config,
    )
    broker = PRBroker(actual, journal, github, observation_only=True)
    root = operation["run_id"]
    payload = operation["payload"]
    branch = "collegium/" + root
    if operation["operation"] == "branch":
        if operation["key"] != "branch" or payload != {
            "ref": "refs/heads/" + branch,
            "sha": final["head"],
        }:
            raise PolicyError("Recovery final branch differs")
        return {"branch": broker.branch(root, final["head"])}
    prefix = "<!-- collegium-run:" + root + " -->\n\n"
    if (
        operation["operation"] != "pr"
        or operation["key"] != "pr"
        or payload.get("head") != branch
        or payload.get("base") != policy["base_branch"]
        or payload.get("draft") is not False
        or not payload.get("body", "").startswith(prefix)
        or payload.get("title") != "[Collegium epic] " + doc["graph"]["epic"]["title"][:150]
    ):
        raise PolicyError("Recovery final PR differs")
    return broker.open_pr(
        root,
        branch,
        final["head"],
        final["target_head"],
        payload["title"],
        description=payload["body"][len(prefix) :],
    )


def verify_scopes(config, http):
    from .native_broker import ScriptTransport

    spec = configured(config)
    ScriptTransport(config, http, None, None).scope()
    final = {**config, "base_branch": spec["final_branch"], "native_broker": spec["final_broker"]}
    ScriptTransport(final, http, None, None).scope()
    native = spec["schema_version"] == "epic-delivery/v2"
    if native:
        ScriptTransport(
            {**config, "native_broker": spec["integration_broker"]},
            http,
            None,
            None,
            control_key=True,
        ).scope()
    from .config import config_digest
    from .domain import Task
    from .native_broker import NativeGithubApp
    from .store import Journal

    journal = Journal(":memory:")
    try:
        root = journal.admit(
            Task(
                "text",
                "epic-profile-preflight",
                final["repository"],
                "Verify final PR CI reader",
                "Read-only capability verification; no workers or repository writes.",
            ),
            config_digest(final),
        )
        github = NativeGithubApp(final, http, journal, root)
        target = github.ref(spec["final_branch"])
        if not isinstance(target, str) or not re.fullmatch(r"[a-f0-9]{40}", target):
            raise PolicyError("Final epic target is missing or inaccessible")
        github.pages("/actions/runs?event=pull_request&head_sha=" + target, "workflow_runs")
    finally:
        journal.close()
    return {
        "strategy": spec["strategy"],
        "integration_branch": spec["integration_branch"],
        "final_branch": spec["final_branch"],
        "child_target": spec["child_target"],
        "child_merges": spec["child_merges"],
        "final_target": spec["final_target"],
        "broker_scopes_verified": 3 if native else 2,
        "final_pr_ci_read_verified": True,
        "reference_check": "on admission before worker dispatch",
    }

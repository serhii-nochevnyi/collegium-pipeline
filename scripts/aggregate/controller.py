"""Explicit native source bootstrap; no installed profile enables this yet."""

import json
import re
import sqlite3
from contextlib import closing, contextmanager

from collegium_pipeline.config import config_digest

from . import admission, bindings, client_hold, origin, pool_route
from .ledger import STAGES, Denied, Ledger, digest, encoded, uint

SOURCE_VARIABLE = "PIPELINE_AGGREGATE_SOURCE"


def settings_checked(config):
    settings = config.get("aggregate_admission")
    if (
        not isinstance(settings, dict)
        or set(settings) != {"schema_version", "authority_project", "policy", "budgets"}
        or settings["schema_version"] != "aggregate-source/v1"
        or config.get("server") != origin.DEV
        or type(config.get("repository_id")) is not int
        or config["repository_id"] <= 0
        or not isinstance(settings["budgets"], dict)
        or not settings["budgets"]
        or set(settings["budgets"]) - {"delivery", "epic", "investigation"}
    ):
        raise Denied("aggregate_native_settings_differ")
    with closing(sqlite3.connect(":memory:")) as db:
        Ledger(db, settings["policy"], bootstrap=False)
    for purpose, budget in settings["budgets"].items():
        if (
            not isinstance(budget, dict)
            or set(budget) != {"tokens", "maximum"}
            or any(
                not isinstance(budget[k], dict)
                or set(budget[k]) != set(STAGES)
                or any(not uint(v) or not v for v in budget[k].values())
                for k in ("tokens", "maximum")
            )
        ):
            raise Denied("aggregate_native_budget_differ")
        limit = (
            (config.get("epic") or {}).get("integration_token_reserve")
            if purpose == "epic"
            else config.get("max_total_tokens")
        )
        if (
            not uint(limit)
            or sum(budget["tokens"].values()) > limit
            or any(budget["maximum"][k] > budget["tokens"][k] for k in STAGES)
            or any(
                budget["tokens"][k] < settings["policy"]["quality_reserve"][k]
                for k in ("validation", "review")
            )
        ):
            raise Denied("aggregate_native_budget_exceeds_profile")
    return json.loads(encoded(settings))


def configure(config, journal, environ, http, identity, *, control_key=None, artifacts=None):
    if "aggregate_admission" not in config:
        return None
    return Controller(
        config, journal, environ, http, identity, control_key=control_key, artifacts=artifacts
    )


def migrate_cloud(event, state, config, environ, http, *, profiles=None):
    from collegium_pipeline.aggregate_migration import migrate_cloud as migrate

    return migrate(event, state, config, environ, http, profiles=profiles)


def prepare_cloud(config, journal, environ, http, identity, operation, key, artifacts):
    """Public native entries check fresh admission, while control/reconciliation stays available."""
    if operation in {
        "start",
        "start-jira",
        "resume",
        "tick",
        "review-findings",
        "refresh-final-target",
    }:
        bindings.preflight(config, environ, http)
    return configure(config, journal, environ, http, identity, control_key=key, artifacts=artifacts)


class Controller:
    def __init__(
        self, config, journal, environ, http, identity, *, control_key=None, artifacts=None
    ):
        if getattr(journal, "aggregate_native_controller", None) is not None:
            raise Denied("aggregate_native_controller_already_configured")
        self.http, self.key, self.artifacts = http, control_key, artifacts
        self.config = json.loads(encoded(config))
        self.settings = settings_checked(config)
        if journal.connection.in_transaction or http.origin != origin.DEV:
            raise Denied("aggregate_native_requires_idle_dev_source")
        raw = environ.get(SOURCE_VARIABLE)
        if not isinstance(raw, str) or not 0 < len(raw.encode()) <= 4096:
            raise Denied("aggregate_native_source_pin_missing")
        pin = json.loads(raw)
        if not isinstance(identity, dict) or set(identity) != {
            "automation_id",
            "run_id",
            "attempt_id",
        }:
            raise Denied("aggregate_native_identity_differ")
        writer = {"project_id": config["project_id"], **identity}
        if (
            not isinstance(pin, dict)
            or set(pin)
            != {"schema_version", "project_id", "automation_id", "approved_digest", "policy_digest"}
            or pin["schema_version"] != "aggregate-source-pin/v1"
            or any(pin[k] != writer[k] for k in ("project_id", "automation_id"))
            or pin["policy_digest"] != digest(self.settings["policy"])
            or not isinstance(pin["approved_digest"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", pin["approved_digest"])
        ):
            raise Denied("aggregate_native_source_pin_differ")
        binding = bindings.from_environment(
            environ, self.settings["policy"], self.settings["authority_project"]
        )
        origin.current_source(http, "/api/automations/" + writer["automation_id"], pin, writer)
        self.source_pin = json.loads(encoded(pin))
        self.client = client_hold.Holds(
            journal, binding, self.settings["policy"], self.settings["authority_project"], writer
        )
        if bindings.has_client_history(journal.connection):
            bindings.authorize_client_history(self.client, http)
        self.flow = admission.WorkerAdmissions(self.client, http)
        self.client.source_pin = self.source_pin
        self.client.continuations_enabled = self.config.get("reuse_worker_sessions") is True
        before = journal.before_effect

        def guarded(operation):
            if operation.get("kind") != "tick":
                if operation.get("kind") == "broker":
                    scope = getattr(journal, "aggregate_broker_scope", None)
                    if (
                        not isinstance(scope, dict)
                        or scope.get("context") is not self
                        or scope.get("operation") != operation
                    ):
                        raise Denied("aggregate_native_requires_scoped_broker")
                    return before(operation)
                if operation.get("kind") == "epic_context":
                    scope = getattr(journal, "aggregate_context_scope", None)
                    if (
                        not isinstance(scope, dict)
                        or scope.get("context") is not self
                        or scope.get("operation") != operation
                    ):
                        raise Denied("aggregate_native_requires_scoped_context_cache")
                    from .broker_http import cache_checked

                    cache_checked(self, scope["cache"], operation)
                    return before(operation)
                if operation.get("kind") not in {"session_create", "prompt"}:
                    raise Denied("aggregate_native_boundary_not_integrated")
                if getattr(journal, "aggregate_worker_scope", None) != (
                    self.flow,
                    operation.get("run_id"),
                ):
                    raise Denied("aggregate_native_requires_routed_worker")
            return before(operation)

        journal.before_effect = guarded
        journal.aggregate_native_controller = self

    def prepare_root(self, root):
        journal, policy = self.client.journal, self.settings["policy"]
        row = journal.get(root)
        purposes = [
            e["data"].get("purpose") for e in journal.events(root) if e["kind"] == "admitted"
        ]
        if (
            row["repository"] != self.config["repository"]
            or row["config_digest"] != config_digest(self.config)
            or len(purposes) != 1
            or purposes[0] not in self.settings["budgets"]
        ):
            raise Denied("aggregate_native_root_profile_differ")
        budget = self.settings["budgets"][purposes[0]]
        domains = [
            "global",
            "project:" + self.config["project_id"],
            "repository:" + str(self.config["repository_id"]),
        ]
        epic = origin.canonical_epic(journal.connection, root)
        if epic:
            domains.append("epic:" + epic)
        admission.require_fresh_registration(journal, root)
        bindings.pin(
            journal,
            root,
            self.client.binding,
            policy,
            self.settings["authority_project"],
            self.client.native,
        )
        return self.flow.register_root(
            root, {"root": root, "domains": domains, "tokens": budget["tokens"]}, budget["maximum"]
        )

    def initialize(self, pool):
        """Pure pool wiring; root registration happens before actual dispatch."""
        return pool_route.attach(pool, self.flow, prepare_root=self.prepare_root)

    def prepare_broker(
        self,
        operation,
        *,
        namespace_authority=None,
        integration_actions=None,
        publication_authority=None,
        target_actions=None,
    ):
        from collegium_pipeline.domain import AdmissionHeld, PolicyError
        from collegium_pipeline.namespace_client import role_for_config

        from . import writes

        role = role_for_config(self.config)
        if target_actions is not None:
            from collegium_pipeline.aggregate_targets import checked, current

            checked(self.config, self.client.journal, operation, target_actions)
            current(target_actions, self.client.native)
        elif publication_authority is not None:
            from .broker_http import final_checked

            final_checked(self, operation, publication_authority)
        elif operation.get("operation") == "epic_integration":
            from .broker_http import integration_checked

            integration_checked(self.config, self.client.journal, operation, integration_actions)
            if integration_actions.identity != self.client.native:
                raise Denied("integration_requires_current_owner_authority")
        elif role == "child":
            from .broker_http import namespace_authority_checked

            namespace_authority_checked(self, namespace_authority, operation)
        elif role is not None:
            raise Denied("aggregate_namespace_write_not_integrated")
        root = operation["run_id"]
        writes.guard(self.client.journal, root, writes.identity(root, operation))
        self.prepare_root(root)
        prior = writes.flush(self.flow, root, exclude=writes.identity(root, operation))
        result = writes.prepare(self.flow, root, operation) if prior["state"] == "ready" else prior
        if result["state"] == "denied":
            raise PolicyError("Aggregate broker admission denied")
        if result["state"] != "ready":
            raise AdmissionHeld(result.get("reason", "aggregate_write_pending"))
        return result["request_digest"]

    @contextmanager
    def broker_scope(
        self,
        operation,
        wanted,
        *,
        namespace_authority=None,
        integration_actions=None,
        publication_authority=None,
        target_actions=None,
    ):
        journal = self.client.journal
        if getattr(journal, "aggregate_broker_scope", None) is not None:
            raise Denied("aggregate_broker_scope_nested")
        scope = {"context": self, "operation": json.loads(encoded(operation)), "wanted": wanted}
        if namespace_authority is not None:
            from .broker_http import namespace_authority_checked

            namespace_authority_checked(self, namespace_authority, operation)
            scope["namespace_authority"] = namespace_authority
        if integration_actions is not None:
            from .broker_http import prepare_integration_witness

            prepare_integration_witness(self, operation, integration_actions)
            scope["integration_actions"] = integration_actions
        if publication_authority is not None:
            from .broker_http import final_checked, final_request

            final_checked(self, operation, publication_authority)
            final_request(
                self.config,
                journal,
                operation,
                publication_authority,
                native=self.client.native,
                prepare=True,
            )
            scope["publication_authority"] = publication_authority
        if target_actions is not None:
            from collegium_pipeline.aggregate_targets import request

            request(
                self.config,
                journal,
                operation,
                target_actions,
                native=self.client.native,
                prepare=True,
            )
            scope["target_actions"] = target_actions
        journal.aggregate_broker_scope = scope
        try:
            yield
        finally:
            journal.aggregate_broker_scope = None

    @contextmanager
    def context_scope(self, cache, operation):
        from .broker_http import cache_checked

        journal = self.client.journal
        if getattr(journal, "aggregate_context_scope", None) is not None:
            raise Denied("aggregate_context_scope_nested")
        cache_checked(self, cache, operation)
        self.prepare_root(operation["run_id"])
        scope = {"context": self, "cache": cache, "operation": json.loads(encoded(operation))}
        journal.aggregate_context_scope = scope
        try:
            yield
        finally:
            journal.aggregate_context_scope = None

    def before_context_http(self, transport, request, wire):
        from .broker_http import authorize_cache

        return authorize_cache(self, transport, request, wire)

    def before_broker_http(self, transport, request, wire):
        from . import broker_http

        return broker_http.authorize(self, transport, request, wire)

    def observe_broker(self, github, operation, observed=None):
        from . import broker_observation

        return broker_observation.verify(
            self.config,
            self.client.journal,
            github.http,
            operation,
            observed,
            namespace_authority=github.namespace_authority,
            publication_authority=github.publication_authority,
        )

"""One-time write consumption at the actual native broker enqueue boundary."""

import json

from collegium_pipeline.config import config_digest
from collegium_pipeline.native_broker import encode_request, mutation_request

from . import consumption, native_reply, origin
from .ledger import Denied
from .transport import JsonHttp


def namespace_authority_checked(context, authority, operation):
    from collegium_pipeline.epic_templates import validate_membership
    from collegium_pipeline.namespace_publication import Authority

    if (
        type(authority) is not Authority
        or authority.observation_only
        or authority.config != context.config
        or authority.journal is not context.client.journal
        or authority.child != operation.get("run_id")
        or authority.identity != context.client.native
        or operation.get("operation") not in {"branch", "commit", "pr", "draft", "ready"}
        or (
            operation.get("operation") in {"draft", "ready"}
            and context.config.get("repair_pr_mode") != "draft"
        )
    ):
        raise Denied("namespace_requires_exact_publication_authority")
    validate_membership(context.client.journal, context.config)


def namespace_request(config, journal, operation, authority, *, native=None):
    from collegium_pipeline import epic_namespace as namespace
    from collegium_pipeline.namespace_client import namespace_policy, role_for_config
    from collegium_pipeline.namespace_publication import Authority

    if (
        role_for_config(config) != "child"
        or type(authority) is not Authority
        or authority.config != config
        or authority.journal is not journal
        or authority.child != operation.get("run_id")
        or operation.get("operation") not in {"branch", "commit", "pr", "draft", "ready"}
        or (
            operation.get("operation") in {"draft", "ready"}
            and config.get("repair_pr_mode") != "draft"
        )
    ):
        raise Denied("namespace_original_authority_differ")
    intents = [
        e
        for e in journal.events(operation["run_id"])
        if e["kind"] == "broker_intent" and e["data"].get("key") == operation["key"]
    ]
    if not intents:
        raise Denied("namespace_original_intent_missing")
    sequence = intents[-1]["sequence"]
    authority.intent_checked(operation, sequence)
    proof = authority.witness(operation, sequence)
    if proof is None:
        raise Denied("namespace_original_witness_missing")
    body = namespace.verified_request(proof, namespace_policy(config, "child"), authority.key)
    if native is not None:
        if (
            authority.observation_only
            or authority.identity != native
            or body["native_identity"] != native
        ):
            raise Denied("namespace_current_writer_differ")
        namespace.current_authority(body)
    return {
        "method": "NS_ACTION",
        "path": "/repos/" + config["repository"] + "/epic-namespace",
        "payload": proof,
    }


def literal_integration_checked(config, journal, actions):
    """The literal profile has its own complete canonical membership contract."""
    from collegium_pipeline.config import config_digest
    from collegium_pipeline.epic_integration_contract import uuid
    from collegium_pipeline.epic_profile import configured, integration_policy
    from collegium_pipeline.epic_templates import _admitted
    from collegium_pipeline.epics import graph_checked

    from .ledger import digest

    spec, root = configured(config), uuid(actions.root)
    if (
        config.get("epic_origin")
        or actions.namespaced
        or actions.contexts is not None
        or spec["schema_version"] != "epic-delivery/v2"
        or spec["child_merges"] != "signed_integration"
        or config["base_branch"] != spec["integration_branch"]
        or config["server"] != origin.DEV
        or actions.policy != integration_policy(config)
        or origin.canonical_epic(journal.connection, root) != root
    ):
        raise Denied("literal_integration_profile_or_root_differ")
    tables = {
        r[0]
        for r in journal.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if (
        "epic_profile_origins" in tables
        and journal.connection.execute(
            "SELECT 1 FROM epic_profile_origins WHERE run_id=?", (root,)
        ).fetchone()
    ):
        raise Denied("literal_integration_cannot_borrow_derived_origin")
    doc = actions.document()
    graph = graph_checked(doc["graph"], config)
    publication = doc["epic_publication"]
    if (
        graph != doc["graph"]
        or publication["graph_digest"] != digest(graph)
        or publication["integration_branch"] != spec["integration_branch"]
        or publication["target_branch"] != spec["final_branch"]
        or set(doc["nodes"]) != {n["key"] for n in graph["tickets"]}
    ):
        raise Denied("literal_integration_graph_or_publication_differ")
    expected = config_digest(config)
    _admitted(journal, root, graph["epic"], expected, "epic")
    children, members = {}, {root}
    for node in graph["tickets"]:
        child = uuid(doc["nodes"][node["key"]]["run_id"])
        if child in members:
            raise Denied("literal_integration_repeated_member")
        _admitted(journal, child, node["task"], expected, "delivery")
        owners = journal.connection.execute(
            "SELECT epic_id,ticket_key FROM epic_nodes WHERE run_id=?", (child,)
        ).fetchall()
        if [tuple(row) for row in owners] != [(root, node["key"])]:
            raise Denied("literal_integration_child_owner_differ")
        members.add(child)
        children[node["key"]] = child
    if (
        dict(
            journal.connection.execute(
                "SELECT ticket_key,run_id FROM epic_nodes WHERE epic_id=?", (root,)
            )
        )
        != children
    ):
        raise Denied("literal_integration_membership_differ")
    return doc


def integration_checked(config, journal, operation, actions):
    from collegium_pipeline.epic_integration import Actions, action_id
    from collegium_pipeline.epic_templates import validate_membership

    if (
        type(actions) is not Actions
        or actions.config != config
        or actions.journal is not journal
        or actions.root != operation.get("run_id")
        or operation.get("kind") != "broker"
        or operation.get("operation") != "epic_integration"
        or operation.get("key") != "integration:" + action_id(operation["payload"])
    ):
        raise Denied("integration_requires_exact_root_actions")
    if actions.namespaced:
        if actions.contexts is None or actions.root != config.get("epic_origin", {}).get("root_id"):
            raise Denied("integration_namespace_origin_differ")
        validate_membership(journal, config)
    else:
        literal_integration_checked(config, journal, actions)
    actions._proof(operation["payload"])


def prepare_integration_witness(context, operation, actions):
    from collegium_pipeline import epic_integration_contract as contract
    from collegium_pipeline.artifacts import Artifacts

    from .ledger import digest

    integration_checked(context.config, context.client.journal, operation, actions)
    if (
        actions.identity != context.client.native
        or not actions.write_authority
        or actions.write_authority["native_identity"] != context.client.native
    ):
        raise Denied("integration_requires_current_owner_authority")
    journal, root = context.client.journal, operation["run_id"]
    original = consumption._broker_identity(operation)
    previous = [
        e
        for e in journal.events(root)
        if e["kind"] == "aggregate_integration_witness" and e["data"].get("identity") == original
    ]
    request = {
        "method": "NS_ACTION" if actions.namespaced else "EPIC_ACTION",
        "path": actions.path,
        "payload": actions._proof(operation["payload"], actions.write_authority, purpose="write"),
    }
    artifacts = (
        actions.artifacts
        if isinstance(actions.artifacts, Artifacts)
        else Artifacts(actions.artifacts)
    )
    prior_request = (
        integration_witness(context.config, journal, operation, actions.key, artifacts)
        if previous
        else None
    )
    # A new owner cannot reuse an old attempt's authority. Renew only with
    # positive pre-submission proof; any consumed/uncertain effect keeps its wire.
    renew = prior_request is not None and (
        prior_request["payload"]["body"]["native_identity"] != context.client.native
        or prior_request["payload"]["body"]["expires_at"] <= request["payload"]["body"]["issued_at"]
    )
    if not previous or renew:
        value = {
            "descriptor_digest": digest(operation),
            "request_digest": digest(request),
            "config_digest": config_digest(context.config),
        }
        if renew:
            prior = previous[-1]
            prior_seal = artifacts.get(prior["data"]["artifact_digest"])["seal"]
            value.update(
                previous=digest(prior_seal),
                unstarted_sequence=integration_unstarted(
                    journal,
                    operation,
                    prior,
                    prior_seal,
                    before=max(e["sequence"] for e in journal.events(root)) + 1,
                ),
            )
        seal = contract.signed(value, actions.key)
        artifact = artifacts.put({"request": request, "seal": seal})
        journal.record(
            root,
            "aggregate_integration_witness",
            {"identity": original, "artifact_digest": artifact},
        )
    return integration_request(
        context.config, journal, operation, actions, native=context.client.native
    )


def integration_witness(config, journal, operation, key, artifacts):
    """Authenticate the durable original envelope without a live action adapter."""
    from pathlib import Path

    from collegium_pipeline.artifacts import Artifacts
    from collegium_pipeline.namespace_publication import signed_checked

    from .ledger import digest

    if not isinstance(artifacts, Artifacts) and (artifacts is None or not Path(artifacts).is_dir()):
        raise Denied("integration_original_artifacts_missing")
    original = consumption._broker_identity(operation)
    saved = [
        e["data"]
        for e in journal.events(operation["run_id"])
        if e["kind"] == "aggregate_integration_witness" and e["data"].get("identity") == original
    ]
    if not saved:
        raise Denied("integration_original_witness_missing")
    artifacts = artifacts if isinstance(artifacts, Artifacts) else Artifacts(artifacts)
    events = [
        e
        for e in journal.events(operation["run_id"])
        if e["kind"] == "aggregate_integration_witness" and e["data"].get("identity") == original
    ]
    prior = prior_seal = request = None
    for event in events:
        value = artifacts.get(event["data"]["artifact_digest"])
        if set(value) != {"request", "seal"}:
            raise Denied("integration_original_witness_differ")
        request = value["request"]
        expected = {
            "descriptor_digest": digest(operation),
            "request_digest": digest(request),
            "config_digest": config_digest(config),
        }
        if prior is not None:
            expected.update(
                previous=digest(prior_seal),
                unstarted_sequence=integration_unstarted(
                    journal, operation, prior, prior_seal, before=event["sequence"]
                ),
            )
        if signed_checked(value["seal"], key) != expected:
            raise Denied("integration_original_seal_differ")
        prior, prior_seal = event, value["seal"]
    return request


def integration_unstarted(journal, operation, prior, seal, *, before):
    """Share the target adapter's full no-submission/non-consumption proof."""
    from collegium_pipeline.aggregate_targets import _unstarted

    return _unstarted(journal, operation, {**prior, "data": {"seal": seal}}, before=before)


def integration_request(config, journal, operation, actions, *, native=None):
    from collegium_pipeline import epic_namespace as namespace
    from collegium_pipeline.namespace_client import namespace_policy

    integration_checked(config, journal, operation, actions)
    request = integration_witness(config, journal, operation, actions.key, actions.artifacts)
    if set(request) != {"method", "path", "payload"} or request["path"] != actions.path:
        raise Denied("integration_original_request_differ")
    if actions.namespaced:
        body = namespace.verified_request(
            request["payload"], namespace_policy(config, "integration"), actions.key
        )
        if (
            request["method"] != "NS_ACTION"
            or body["operation"] != "integration-action"
            or body["ref"] != actions.contexts.ref
            or body["payload"] != operation["payload"]
        ):
            raise Denied("integration_original_request_differ")
    else:
        from collegium_pipeline import epic_integration_contract as contract

        body = contract.verified(request["payload"], actions.policy, actions.key)
        doc = literal_integration_checked(config, journal, actions)
        if (
            request["method"] != "EPIC_ACTION"
            or {k: body[k] for k in operation["payload"]} != operation["payload"]
            or body["graph"] != doc["graph"]
            or body["children"] != {k: n["run_id"] for k, n in doc["nodes"].items()}
        ):
            raise Denied("integration_original_literal_request_differ")
    if body["purpose"] != "write":
        raise Denied("integration_original_request_differ")
    if native is not None:
        if actions.identity != native or body["native_identity"] != native:
            raise Denied("integration_current_writer_differ")
        namespace.current_authority(body)
    return request


def namespace_observation_identity(config, journal, operation, control_key):
    """Existing namespace recovery is DEV-only, like its v2 profile contract."""
    from collegium_pipeline.domain import PolicyError

    references = [
        e["data"]
        for e in journal.events(operation["run_id"])
        if e["kind"] == "epic_context_reference"
    ]
    if not references or not control_key:
        raise PolicyError("Namespace observation requires its frozen context and explicit key")
    # Read authority remains valid after its original owner has stopped.
    from collegium_pipeline import epic_namespace as namespace
    from collegium_pipeline.namespace_client import namespace_policy

    frame = namespace.verified_request(
        references[-1]["observations"]["integration"],
        namespace_policy(config, "integration"),
        control_key,
    )
    return frame["native_identity"]


def reconcile_integration(config, journal, http, operation, key, artifacts):
    """Pure original-producer recovery for both canonical integration contracts."""
    from collegium_pipeline import epic_integration_contract as contract
    from collegium_pipeline import epic_namespace as namespace
    from collegium_pipeline.domain import PolicyError
    from collegium_pipeline.epic_integration import Actions
    from collegium_pipeline.epic_profile import integration_policy
    from collegium_pipeline.integration_refusals import reconcile_requests
    from collegium_pipeline.namespace_client import namespace_policy

    from .broker_observation import verify

    if not key:
        raise PolicyError("Aggregate integration recovery requires its explicit control key")
    request = integration_witness(config, journal, operation, key, artifacts)
    namespaced = bool(config.get("epic_origin"))
    method = "NS_ACTION" if namespaced else "EPIC_ACTION"
    suffix = "/epic-namespace" if namespaced else "/epic-integration"
    if (
        set(request) != {"method", "path", "payload"}
        or request["method"] != method
        or request["path"] != "/repos/" + config["repository"] + suffix
    ):
        raise PolicyError("Integration recovery original helper route differs")
    body = (
        namespace.verified_request(request["payload"], namespace_policy(config, "integration"), key)
        if namespaced
        else contract.verified(request["payload"], integration_policy(config), key)
    )
    if body["purpose"] != "write":
        raise PolicyError("Integration recovery needs its original write authority")
    actions = Actions(
        config,
        journal,
        http,
        operation["run_id"],
        key,
        body["native_identity"],
        artifacts=artifacts,
    )
    # This validates the complete frozen typed payload and, for namespace
    # profiles, the existing immutable context reference without preparing it.
    integration_request(config, journal, operation, actions)
    refused = reconcile_requests(
        actions.transport,
        journal,
        operation,
        [request],
        config=config,
        observation_only=True,
    )
    if refused is not None:
        return refused
    return verify(config, journal, actions.transport, operation, integration_actions=actions)[
        "result"
    ]


def target_refusal(config, journal, http, operation, key, artifacts):
    """Reconstruct the original versioned target wire without performing its action."""
    from collegium_pipeline import aggregate_targets, target_client, target_probe_client
    from collegium_pipeline.integration_refusals import reconcile_requests

    root = operation["run_id"]
    if operation.get("operation") == "epic_target_revision":
        records = [e["data"] for e in journal.events(root) if e["kind"] == "epic_target_prepared"]
        cls = target_client.Actions
        if (
            len(records) == 1
            and records[0].get("body", {}).get("schema_version") == "epic-target-repo-prepared/v1"
        ):
            from collegium_pipeline.target_repo_client import Actions

            cls = Actions
        actions = cls(config, journal, http, root, key, observation_only=True)
    elif operation.get("operation") == "epic_target_probe_close":
        actions = target_probe_client.action_for(config, journal, http, root, key)
    else:
        raise Denied("write_retirement_target_not_integrated")
    request, _ = aggregate_targets.request(config, journal, operation, actions)
    result = reconcile_requests(
        actions.transport,
        journal,
        operation,
        [request],
        config=actions.transport_config,
        observation_only=True,
    )
    if result is None:
        raise Denied("write_retirement_requires_authenticated_refusal")
    return result


def publication_refusal(config, journal, http, operation, key, artifacts):
    """GET-only original typed refusal; never publish, renew or infer provider absence."""
    from collegium_pipeline.integration_refusals import reconcile_requests
    from collegium_pipeline.namespace_client import role_for_config
    from collegium_pipeline.native_broker import NativeGithubApp
    from collegium_pipeline.recovery_clients import observation_client

    if operation.get("operation") not in {"branch", "commit", "pr", "draft", "ready"}:
        raise Denied("write_retirement_publication_not_integrated")
    root = operation["run_id"]
    if config.get("epic_origin", {}).get("root_id") == root:
        from collegium_pipeline.epic_final_pr import FinalAuthority

        authority = FinalAuthority(
            config, journal, artifacts, root, key, None, observation_only=True
        )
        request, _ = final_request(config, journal, operation, authority)
        client = NativeGithubApp(authority.transport_config, http, journal, root)
    else:
        client = NativeGithubApp(config, http, journal, root)
        if role_for_config(config) == "child":
            observer = observation_client(
                config,
                journal,
                root,
                http=http,
                provided=None,
                control_key=key,
                artifacts=artifacts,
            )
            client = observer._client
            request = namespace_request(config, journal, operation, client.namespace_authority)
        elif role_for_config(config) is not None:
            raise Denied("write_retirement_publication_role_differ")
        else:
            request = mutation_request(
                config["repository"], operation["operation"], operation["payload"]
            )
    result = reconcile_requests(
        client.http, journal, operation, [request], config=config, observation_only=True
    )
    if result is None:
        raise Denied("write_retirement_requires_authenticated_refusal")
    return result


def final_checked(context, operation, authority):
    from collegium_pipeline.epic_final_pr import FinalAuthority

    if (
        type(authority) is not FinalAuthority
        or authority.config != context.config
        or authority.journal is not context.client.journal
        or authority.root != operation.get("run_id")
    ):
        raise Denied("final_requires_exact_publication_authority")
    if authority.observation_only or authority.identity != context.client.native:
        raise Denied("final_requires_current_root_authority")
    authority.checked(operation, write=True)


def final_request(config, journal, operation, authority, *, native=None, prepare=False):
    from collegium_pipeline.epic_final_pr import FinalAuthority

    if (
        type(authority) is not FinalAuthority
        or authority.config != config
        or authority.journal is not journal
        or authority.root != operation.get("run_id")
    ):
        raise Denied("final_requires_exact_publication_authority")
    return authority.witness(operation, prepare=prepare, native=native)


def authorize(context, transport, request, wire):
    journal, client = context.client.journal, context.client
    scope = getattr(journal, "aggregate_broker_scope", None)
    if not isinstance(scope, dict) or scope.get("context") is not context:
        raise Denied("broker_http_requires_scoped_write")
    operation = scope["operation"]
    root = operation["run_id"]
    from collegium_pipeline.namespace_client import role_for_config

    role = role_for_config(context.config)
    transport_config = context.config
    if scope.get("target_actions") is not None:
        from collegium_pipeline.aggregate_targets import request as target_request

        actions = scope["target_actions"]
        expected, _ = target_request(
            context.config, journal, operation, actions, native=client.native
        )
        transport_config = actions.transport_config
    elif scope.get("publication_authority") is not None:
        authority = scope["publication_authority"]
        final_checked(context, operation, authority)
        expected, _ = final_request(
            context.config, journal, operation, authority, native=client.native
        )
        transport_config = authority.transport_config
    elif operation.get("operation") == "epic_integration":
        from collegium_pipeline.namespace_client import role_config

        expected = integration_request(
            context.config,
            journal,
            operation,
            scope.get("integration_actions"),
            native=client.native,
        )
        transport_config = role_config(context.config, "integration")
    elif role == "child":
        authority = scope.get("namespace_authority")
        namespace_authority_checked(context, authority, operation)
        expected = namespace_request(
            context.config, journal, operation, authority, native=client.native
        )
    elif role is not None:
        raise Denied("aggregate_namespace_role_not_integrated")
    else:
        expected = mutation_request(
            context.config["repository"], operation["operation"], operation["payload"]
        )
    if (
        transport.journal is not journal
        or transport.run_id != root
        or transport.config != transport_config
        or journal.get(root)["config_digest"] != config_digest(context.config)
        or context.config.get("project_id") != client.writer["project_id"]
        or transport.binding != transport_config["native_broker"]
        or transport.path
        != "/api/automations/" + transport_config["native_broker"]["automation_id"]
        or getattr(transport.http, "origin", None) != origin.DEV
        or getattr(transport.http, "headers", None) != context.flow.access.headers
        or request != expected
        or wire
        != encode_request(request, compress=context.config.get("broker_compress_requests", False))
    ):
        raise Denied("broker_http_request_scope_differ")
    http = JsonHttp(context.flow.access.origin, context.flow.access.headers, timeout=30)
    claimed = client.consume_permit(root, scope["wanted"], operation, http)
    if not claimed["claimed"]:
        raise Denied("broker_http_consumed_write_requires_reconciliation")
    # The helper and grant both remain pinned after the source checkpoint.
    before_ref = transport.approved_code_ref
    transport.scope()
    if transport.approved_code_ref != before_ref:
        raise Denied("broker_http_helper_changed_before_post")
    origin.current_source(
        http,
        "/api/automations/" + client.writer["automation_id"],
        context.source_pin,
        client.writer,
    )
    document, observed = consumption._observed(client, root, scope["wanted"])
    identity = document["request"]["command"]["arguments"]["identity"]
    stored = journal.connection.execute(
        "SELECT document FROM aggregate_permit_consumptions "
        "WHERE kind='submit_write' AND identity=?",
        (identity,),
    ).fetchone()
    if stored is None:
        raise Denied("broker_http_consumption_missing")
    stored = json.loads(stored[0])
    native_reply.current_permit(
        client.binding,
        client.policy,
        client.binding["authority"]["project_id"],
        http,
        document["request"],
        observed["receipt"],
        stored["native"]["native"]["version"],
    )
    with journal.transaction():
        latest, _ = consumption._observed(client, root, scope["wanted"])
        kind, action, events = consumption._scope(client, root, latest, operation)
        consumption._first_attempt(
            client, kind, action, events, operation, stored["attempt_sequence"]
        )
        if getattr(journal, "aggregate_broker_scope", None) is not scope:
            raise Denied("broker_http_scope_changed_before_post")
    guard = getattr(journal, "aggregate_rpc_guard", None)
    if guard is not None:
        guard(root)
    return transport.approved_code_ref


def cache_checked(context, cache, operation):
    from collegium_pipeline.namespace_client import Contexts, validated_artifact

    if (
        type(cache) is not Contexts
        or cache.config != context.config
        or cache.journal is not context.client.journal
        or cache.http is not context.flow.access
        or cache.identity != context.client.native
        or cache.root != operation.get("run_id")
        or operation.get("kind") != "epic_context"
    ):
        raise Denied("cache_requires_exact_native_context")
    payload = operation.get("payload", {})
    role, index = payload.get("role"), payload.get("index")
    artifact = validated_artifact(
        cache.config, cache.journal, cache.root, cache.reference, cache.artifacts
    )
    if (
        role not in {"child", "integration"}
        or index is not None
        and (type(index) is not int or not 0 <= index < len(artifact["parts"]))
        or operation != cache.descriptor(role, index)
    ):
        raise Denied("cache_actual_artifact_differ")
    return artifact


def authorize_cache(context, transport, request, wire):
    from collegium_pipeline.epic_namespace import verified_request
    from collegium_pipeline.namespace_client import namespace_policy, role_config

    from .ledger import digest

    journal = context.client.journal
    scope = getattr(journal, "aggregate_context_scope", None)
    if not isinstance(scope, dict) or scope.get("context") is not context:
        raise Denied("cache_http_requires_typed_scope")
    cache, operation = scope["cache"], scope["operation"]
    artifact = cache_checked(context, cache, operation)
    role, index = operation["payload"]["role"], operation["payload"]["index"]
    config = role_config(cache.config, role)
    if (
        transport.journal is not journal
        or transport.run_id != cache.root
        or transport.config != config
        or transport.http is not context.flow.access
        or getattr(transport.http, "origin", None) != origin.DEV
        or transport.binding != config["native_broker"]
        or transport.path != "/api/automations/" + config["native_broker"]["automation_id"]
        or set(request) != {"method", "path", "payload"}
        or request["method"] != "NS_CONTEXT"
        or request["path"] != "/repos/" + config["repository"] + "/epic-context"
        or wire != encode_request(request, compress=config.get("broker_compress_requests", False))
    ):
        raise Denied("cache_http_request_scope_differ")
    body = verified_request(request["payload"], namespace_policy(config, role), cache.key)
    if (
        body["ref"] != cache.ref
        or body["native_identity"] != context.client.native
        or body["purpose"] != "context-write"
        or body["operation"] != ("context-finish" if index is None else "context-part")
        or body["payload"]
        != (None if index is None else {"index": index, "data": artifact["parts"][index]})
    ):
        raise Denied("cache_http_signed_body_differ")
    before = transport.approved_code_ref
    transport.scope()
    if transport.approved_code_ref != before:
        raise Denied("cache_http_helper_changed")
    origin.current_source(
        context.flow.access,
        "/api/automations/" + context.client.writer["automation_id"],
        context.source_pin,
        context.client.writer,
    )
    cache_checked(context, cache, operation)
    if getattr(journal, "aggregate_context_scope", None) is not scope:
        raise Denied("cache_http_scope_changed")
    journal.record(
        cache.root,
        "aggregate_context_http_authorized",
        {
            "operation_digest": digest(operation),
            "wire_digest": digest(wire),
            "helper_code_ref": before,
            "repository_mutation": False,
            "paid_dispatch": False,
        },
    )
    guard = getattr(journal, "aggregate_rpc_guard", None)
    if guard is not None:
        guard(cache.root)
    return before

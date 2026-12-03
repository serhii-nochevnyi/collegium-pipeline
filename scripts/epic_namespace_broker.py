"""Per-root signed child/integration App roles; no unsigned repository writes."""

import contextlib
import fcntl
import json
import os
import subprocess
import time
from pathlib import Path

import epic_integration_broker as integration
import native_github_broker as native

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import epic_namespace as namespace
from collegium_pipeline.transport import JsonHttp


class NamespaceOutcomeUnknown(RuntimeError):
    """An effect may have started; only authoritative observation can settle it."""


def child_request(body, context, policy):
    payload = body["payload"]
    if (
        body["purpose"] != "write"
        or body["operation"] != "child-request"
        or not isinstance(payload, dict)
        or set(payload) != {"child_id", "revision", "request"}
    ):
        raise ValueError("Child role requires its exact signed node request")
    child = contract.uuid(payload["child_id"])
    selected = [k for k, v in context["children"].items() if v == child]
    if len(selected) != 1:
        raise ValueError("Child request belongs to another accepted graph")
    node = next(n for n in context["graph"]["tickets"] if n["key"] == selected[0])
    request = native.decode_request(payload["request"])
    if set(request) != {"method", "path", "payload"}:
        raise ValueError("Child request contains unexpected authority fields")
    branch = "collegium/" + child
    prefix = "/repos/" + policy["repository"]
    data = request["payload"]
    if not isinstance(data, dict):
        raise ValueError("Child mutation requires its typed immutable payload")
    if request["method"] == "POST" and request["path"] == prefix + "/git/refs":
        if set(data) != {"ref", "sha"} or data["ref"] != "refs/heads/" + branch:
            raise ValueError("Child branch differs from its admitted node")
    elif request["method"] == "GIT_COMMIT" and request["path"] == prefix + "/git/commit-on-branch":
        if set(data) != {"branch", "expectedHeadOid", "message", "fileChanges"} or data[
            "branch"
        ] != {"repositoryNameWithOwner": policy["repository"], "branchName": branch}:
            raise ValueError("Candidate commit differs from its admitted child branch")
    elif request["method"] == "POST" and request["path"] == prefix + "/pulls":
        if (
            set(data) != {"title", "body", "head", "base", "draft", "maintainer_can_modify"}
            or data["head"] != branch
            or data["maintainer_can_modify"] is not False
        ):
            raise ValueError("Child PR differs from its admitted node")
    elif request["method"] == "PR_MODE" and request["path"] == prefix + "/pull-mode":
        if (
            policy.get("child_pr", {}).get("mode_changes") is not True
            or data.get("branchName") != branch
        ):
            raise ValueError("Child PR mode is outside its explicit capability or branch")
    else:
        raise ValueError("Only the selected child branch, candidate commit or PR can be written")
    scope = {
        "repository": policy["repository"],
        "base_branch": namespace.NAMESPACE + context["origin"]["root_id"],
        "allowed_paths": node["paths"],
    }
    capability = policy.get("child_pr", {})
    if capability.get("draft"):
        scope["pr_draft"] = True
    if capability.get("mode_changes"):
        scope["pr_mode_changes"] = True
    native.check_scope(scope, request)
    if request["method"] == "GIT_COMMIT":
        native.decode_changes(scope, data)
    return scope, request


def child_revision(body, context, policy, scope, request, read, remote):
    revision = body["payload"]["revision"]
    if not isinstance(revision, dict) or set(revision) != {"head", "base", "source_base"}:
        raise ValueError("Child request needs exact accepted source and target revisions")
    for key in ("base", "source_base"):
        contract.sha(revision[key])
    creating = request["path"].endswith("/git/refs")
    if creating:
        if revision["head"] is not None or request["payload"]["sha"] != revision["source_base"]:
            raise ValueError("Child branch seed differs from the accepted source revision")
    else:
        contract.sha(revision["head"])
        if (
            request["method"] == "GIT_COMMIT"
            and request["payload"]["expectedHeadOid"] != revision["head"]
        ):
            raise ValueError("Candidate CAS differs from its accepted child revision")
    if request["method"] == "PR_MODE" and request["payload"]["expectedHeadOid"] != revision["head"]:
        raise ValueError("Child PR mode differs from its accepted candidate revision")
    # A slow sibling may still publish a candidate based on an earlier accepted
    # integration revision. It must remain on this graph's exact target lineage;
    # final integration still requires its fresh quality and serial merge checks.
    edges = [
        (context["target_head"], revision["source_base"]),
        (revision["source_base"], revision["base"]),
    ]
    if revision["head"] is not None:
        edges.append((revision["source_base"], revision["head"]))
    if any(a != b for a, b in edges):
        with integration.repository(
            namespace.literal_policy(policy, context["origin"]["root_id"]), body, remote
        ) as git:
            if any(
                git("merge-base", "--is-ancestor", a, b, check=False).returncode != 0
                for a, b in edges
            ):
                raise ValueError("Child revision leaves its graph's accepted target lineage")
    branch = "collegium/" + body["payload"]["child_id"]
    prefix = "/repos/" + policy["repository"]

    def live_refs():
        repository = read(prefix)
        if not isinstance(repository, dict) or repository.get("id") != policy["repository_id"]:
            raise ValueError("Child publication repository identity changed")
        base = read(prefix + "/git/ref/heads/" + scope["base_branch"])
        child = read(prefix + "/git/ref/heads/" + branch)
        if (
            not isinstance(base, dict)
            or base.get("ref") != "refs/heads/" + scope["base_branch"]
            or base.get("object", {}).get("type") != "commit"
            or base["object"].get("sha") != revision["base"]
        ):
            raise ValueError("Child target ref changed before publication")
        if creating:
            if child is not None:
                raise ValueError("Child branch already exists before its create action")
        elif (
            not child
            or child.get("ref") != "refs/heads/" + branch
            or child.get("object", {}).get("type") != "commit"
            or child["object"].get("sha") != revision["head"]
        ):
            raise ValueError("Child head changed before publication")
        if request["method"] == "PR_MODE":
            data = request["payload"]
            pr = read(prefix + "/pulls/" + str(data["number"]))
            if (
                not isinstance(pr, dict)
                or pr.get("number") != data["number"]
                or pr.get("node_id") != data["pullRequestId"]
                or pr.get("state") != "open"
                or pr.get("head", {}).get("ref") != branch
                or pr.get("base", {}).get("ref") != scope["base_branch"]
                or any(
                    pr.get(side, {}).get("repo", {}).get("id") != policy["repository_id"]
                    for side in ("head", "base")
                )
                or "<!-- collegium-run:" + body["payload"]["child_id"] + " -->"
                not in (pr.get("body") or "")
                or pr.get("head", {}).get("sha") != revision["head"]
                or pr.get("base", {}).get("sha") != revision["base"]
            ):
                raise ValueError("Child PR mode snapshot differs before mutation")

    return live_refs


def child_readback(result, body, context, policy, request, read):
    status, value = result
    if not 200 <= status < 300:
        return result
    branch = "collegium/" + body["payload"]["child_id"]
    prefix = "/repos/" + policy["repository"]
    if request["path"].endswith("/git/refs"):
        ref = read(prefix + "/git/ref/heads/" + branch)
        if (
            not ref
            or ref.get("ref") != "refs/heads/" + branch
            or ref.get("object", {}).get("type") != "commit"
            or ref["object"].get("sha") != body["payload"]["revision"]["source_base"]
        ):
            raise NamespaceOutcomeUnknown("Child branch publication requires reconciliation")
    elif request["method"] == "PR_MODE" or request["path"].endswith("/pulls"):
        mode = request["method"] == "PR_MODE"
        data = request["payload"]
        number = data["number"] if mode else value.get("number")
        if type(number) is not int or number <= 0:
            raise NamespaceOutcomeUnknown("Child PR response has no authoritative identity")
        pr = read(prefix + "/pulls/" + str(number))
        revision = body["payload"]["revision"]
        if (
            not isinstance(pr, dict)
            or pr.get("state") != "open"
            or (mode and pr.get("number") != number)
            or pr.get("draft") is not data["draft"]
            or (
                mode
                and (
                    pr.get("node_id") != data["pullRequestId"]
                    or value.get("pullRequest")
                    != {"id": data["pullRequestId"], "isDraft": data["draft"]}
                )
            )
            or pr.get("head", {}).get("ref") != branch
            or pr["head"].get("sha") != revision["head"]
            or pr["head"].get("repo", {}).get("id") != policy["repository_id"]
            or pr.get("base", {}).get("ref") != namespace.NAMESPACE + context["origin"]["root_id"]
            or pr["base"].get("sha") != revision["base"]
            or pr["base"].get("repo", {}).get("id") != policy["repository_id"]
        ):
            raise NamespaceOutcomeUnknown("Child PR published revision requires reconciliation")
    return result


def integration_body(body, context, policy, key):
    core = body["payload"]
    if (
        body["operation"] != "integration-action"
        or body["purpose"] not in {"observe", "write"}
        or not isinstance(core, dict)
        or set(core)
        != {
            "epic_id",
            "graph_digest",
            "config_digest",
            "policy_digest",
            "bootstrap",
            "action",
            "action_id",
        }
    ):
        raise ValueError("Integration role requires its exact typed action core")
    literal = namespace.literal_policy(policy, context["origin"]["root_id"])
    if (
        core["epic_id"] != context["origin"]["root_id"]
        or core["graph_digest"] != context["graph_digest"]
        or core["config_digest"] != context["config_digest"]
        or core["policy_digest"] != contract.identity(literal)
        or core.get("bootstrap", {}).get("target_head") != context["target_head"]
        or core.get("bootstrap", {}).get("previous_closed") is not None
    ):
        raise ValueError("Integration core leaves its immutable root context or final target")
    inflated = {
        "schema_version": "epic-integration-action/v2",
        "owner": policy["owner"],
        **core,
        "graph": context["graph"],
        "children": context["children"],
        **{k: body[k] for k in ("native_identity", "issued_at", "expires_at", "purpose")},
    }
    # The bounded context was authenticated and decoded locally; it is not an
    # enlarged v2 RPC. Existing literal v2 helpers keep their 180KB wire cap.
    verified = contract.verified(contract.signed(inflated, key), literal, key, max_bytes=64_000_000)
    return verified, literal


def handle(
    policy, request, directory, key, http, *, read=None, write=None, remote=None, now=time.time
):
    policy = namespace.policy_checked(policy)
    directory = Path(directory)
    prefix = "/repos/" + policy["repository"]
    context_path, action_path = prefix + "/epic-context", prefix + "/epic-namespace"
    if set(request) != {"method", "path", "payload"}:
        raise ValueError("Namespace RPC contains unexpected authority fields")
    if request["method"] == "GET" and request["path"] not in {
        context_path + "/observe",
        action_path + "/observe",
    }:
        if request["payload"] is not None:
            raise ValueError("Ordinary repository read takes no signed write payload")
        return native.execute(
            {
                "repository": policy["repository"],
                "base_branch": policy["final_branch"],
                "allowed_paths": policy["allowed_paths"],
            },
            request,
        )
    body = namespace.verified_request(request["payload"], policy, key)

    def authorize(frame):
        namespace.current_authority(frame, now=now)
        namespace.parent_checked(frame, policy, http)
        namespace.current_authority(frame, now=now)

    cache = namespace.ContextCache(directory / "contexts", policy)
    if request["path"] in {context_path, context_path + "/observe"}:
        observing = request["method"] == "GET" and request["path"] == context_path + "/observe"
        if not observing and (request["method"] != "NS_CONTEXT" or request["path"] != context_path):
            raise ValueError("Only signed typed context transfers are permitted")
        if (body["operation"] == "context-observe") != observing:
            raise ValueError("Context write cannot borrow its read endpoint")
        return 200, cache.handle(request["payload"], key, authorize, now=now)
    observing = request["method"] == "GET" and request["path"] == action_path + "/observe"
    if not observing and (request["method"] != "NS_ACTION" or request["path"] != action_path):
        raise ValueError("Only signed typed namespace actions are permitted")
    if body["purpose"] != ("observe" if observing else "write"):
        raise ValueError("Read authority cannot be promoted into a namespace write")
    context = cache.load(body["ref"])
    if context is None:
        if observing:
            raise NamespaceOutcomeUnknown(
                "Missing context cannot settle an earlier repository effect"
            )
        raise native.PreEffectRefused("Namespace graph context must be observed before an action")
    effect_started = False
    revision_guard = None
    revision_after_owner = False

    def before_effect():
        nonlocal effect_started
        try:
            if revision_guard and not revision_after_owner:
                revision_guard()
            authorize(body)
            if revision_guard and revision_after_owner:
                revision_guard()
            namespace.current_authority(body, now=now)
        except ValueError as exc:
            if not effect_started:
                raise native.PreEffectRefused(
                    "Current native namespace authority was refused"
                ) from exc
            raise NamespaceOutcomeUnknown(
                "Namespace authority changed after an effect boundary"
            ) from exc
        effect_started = True

    if policy["role"] == "child":
        scope, child = child_request(body, context, policy)
        # PR creation addresses mutable refs rather than immutable SHAs/CAS.
        # Fence those refs after slow owner reads, then check time immediately
        # before POST. Post-write readback still handles the unavoidable API gap.
        revision_after_owner = child["method"] == "PR_MODE" or (
            child["method"] == "POST" and child["path"].endswith("/pulls")
        )

        def child_read(path):
            if read is not None:
                return read(path)
            status, value = native.http_request("GET", path)
            if status == 404:
                return None
            if status != 200:
                raise ValueError("Child publication provider read failed")
            return value

        revision_guard = child_revision(body, context, policy, scope, child, child_read, remote)
        try:
            result = native.execute(scope, child, before_effect=before_effect)
            return child_readback(result, body, context, policy, child, child_read)
        except ValueError as exc:
            if effect_started:
                raise NamespaceOutcomeUnknown(
                    "Child publication outcome requires reconciliation"
                ) from exc
            raise
    inflated, literal = integration_body(body, context, policy, key)
    state = directory / "integration" / context["origin"]["root_id"]
    if not observing:
        authorize(body)
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = state / "lock"
    if state.is_symlink() or lock_path.is_symlink():
        raise ValueError("Integration lease must remain in owned per-root state")
    # Readback never creates a lock, directory or lease. The Git/CAS read itself
    # conservatively holds if a concurrent provider view is not yet authoritative.
    lock_context = (
        lock_path.open("r" if observing else "a")
        if lock_path.exists() or not observing
        else contextlib.nullcontext()
    )
    with lock_context as lock:
        if lock is not None:
            fcntl.flock(lock, fcntl.LOCK_SH if observing else fcntl.LOCK_EX)
        commit_lease = integration.prepare_lease(inflated, state, now=now)
        if observing and not commit_lease.reconcile and inflated["action"]["kind"] == "ensure":
            return 200, {"observed": False}

        def guarded_effect():
            before_effect()
            commit_lease()

        def github_read(path):
            status, value = native.http_request("GET", path)
            if status != 200:
                raise ValueError("Namespace integration provider read failed")
            return value

        def github_write(method, path, payload):
            status, value = native.http_request(method, path, payload)
            if status not in {200, 201}:
                raise NamespaceOutcomeUnknown("Namespace probe outcome requires reconciliation")
            return value

        try:
            result = integration.apply(
                inflated,
                literal,
                key,
                read or github_read,
                remote=remote,
                now=now,
                before_effect=guarded_effect,
                reconcile=commit_lease.reconcile,
                observation_only=observing,
                write=write or github_write,
            )
        except ValueError as exc:
            if effect_started:
                raise NamespaceOutcomeUnknown(
                    "Integration publication outcome requires reconciliation"
                ) from exc
            raise
        return 200, ({"observed": result is not None, **(result or {})} if observing else result)


def main():
    request = {}
    try:
        policy = json.loads(Path("namespace_scope.json").read_text())
        request = native.decode_request(json.loads(Path("/job/event.json").read_text())["data"])
        key = os.environ.get("PIPELINE_CONTROL_KEY", "")
        http = JsonHttp(policy["server"], {"X-Api-Key": key}, timeout=30)
        status, body = handle(
            policy,
            request,
            Path(os.environ.get("ARANARIUM_STATE_DIR", "/state")) / "epic-namespace",
            key,
            http,
        )
    except native.PreEffectRefused as exc:
        status, body = (
            400,
            {"code": "broker_pre_effect_refused", "effect_not_started": True, "message": str(exc)},
        )
    except ValueError as exc:
        status, body = 400, {"code": "broker_scope_refused", "message": str(exc)}
    except (
        OSError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
        native.RefPublicationUnresolved,
        NamespaceOutcomeUnknown,
    ):
        status, body = 500, {"code": "broker_operation_unresolved"}
    print(
        native.MARKER
        + json.dumps({"request_digest": native.identity(request), "status": status, "body": body})
    )


if __name__ == "__main__":
    main()

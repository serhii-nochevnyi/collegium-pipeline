"""Durable final epic publication, following accepted combined integration."""

import re
import time

from .broker import PRBroker, commit_evidence
from .ci import inspect_ci
from .domain import PolicyError, digest
from .native_broker import NativeGithubApp

TARGET_REASON = "Final target differs from admission; target revision requires explicit policy"


class FinalAuthority:
    """Canonical root accounting for one exact derived final-publication role."""

    def __init__(self, config, journal, artifacts, root, key, identity, *, observation_only=False):
        from .artifacts import Artifacts
        from .epic_profile import publication_config, publication_policy
        from .epic_templates import validate_membership

        if (
            not config.get("epic_origin")
            or root != config["epic_origin"]["root_id"]
            or not key
            or artifacts is None
        ):
            raise PolicyError("Final authority needs its canonical namespace root and key")
        validate_membership(journal, config)
        self.config, self.journal, self.root = config, journal, root
        self.key, self.identity, self.observation_only = key, identity, observation_only
        self.artifacts = artifacts if isinstance(artifacts, Artifacts) else Artifacts(artifacts)
        self.policy = publication_policy(
            config, root, self.document(), journal=journal, control_key=key
        )
        self.transport_config = publication_config(config, self.policy)

    def document(self):
        import json

        from .config import config_digest

        row = self.journal.connection.execute(
            "SELECT document FROM epics WHERE run_id=?", (self.root,)
        ).fetchone()
        if not row or self.journal.get(self.root)["config_digest"] != config_digest(self.config):
            raise PolicyError("Final authority differs from canonical root admission")
        return json.loads(row[0])

    def checked(self, operation, *, write=False):
        import json

        from .config import config_digest
        from .domain import Task
        from .epic_profile import publication_config, publication_policy
        from .native_broker import mutation_request
        from .shutdown import requested

        doc = self.document()
        policy = publication_policy(
            self.config, self.root, doc, journal=self.journal, control_key=self.key
        )
        final = doc.get("final_pr") or {}
        expected = {
            "head": policy["head"],
            "base": policy["target_head"],
            "config_digest": config_digest(self.config),
            "acceptance_digest": Task(
                **json.loads(self.journal.get(self.root)["task"])
            ).acceptance_digest,
        }
        if (
            policy != self.policy
            or self.transport_config != publication_config(self.config, policy)
            or doc["graph_digest"] != digest(doc["graph"])
            or doc.get("native_head") != policy["head"]
            or final.get("policy_digest") != digest(policy)
            or final.get("head") != policy["head"]
            or final.get("target_head") != policy["target_head"]
            or not doc["nodes"]
            or not all(
                n.get("merged") and n["state"] == "merged" and n.get("native_merge")
                for n in doc["nodes"].values()
            )
            or any(
                (doc.get(stage) or {}).get("revision") != expected
                or (doc.get(stage) or {}).get("verdict") != "pass"
                or not (doc.get(stage) or {}).get("session_id")
                for stage in ("validation", "review")
            )
            or doc["validation"]["session_id"] == doc["review"]["session_id"]
        ):
            raise PolicyError("Final authority lacks its exact accepted combined revision")
        if write and (
            self.observation_only
            or doc.get("paused")
            or requested(self.journal, self.root)
            or self.config.get("execution_enabled") is not True
            or self.config.get("broker_enabled") is not True
            or self.config.get("execution_profile", "delivery") != "delivery"
            or not self.identity
            or self.identity.get("automation_id") != self.config["recovery_store"]["owner"]
        ):
            raise PolicyError("Final write lacks current active root authority")
        if (
            set(operation) != {"kind", "run_id", "key", "operation", "payload"}
            or operation["kind"] != "broker"
            or operation["run_id"] != self.root
            or operation["operation"] not in {"branch", "pr"}
            or operation["key"] != operation["operation"]
        ):
            raise PolicyError("Final authority requires its exact branch or PR action")
        payload = operation["payload"]
        branch = "collegium/" + self.root
        if operation["operation"] == "branch":
            if payload != {"ref": "refs/heads/" + branch, "sha": policy["head"]}:
                raise PolicyError("Final authority cannot create another ref or candidate")
        elif (
            set(payload) != {"title", "body", "head", "base", "draft", "maintainer_can_modify"}
            or payload["head"] != branch
            or payload["base"] != policy["base_branch"]
            or payload["draft"] is not False
            or payload["maintainer_can_modify"] is not False
            or payload["title"] != "[Collegium epic] " + doc["graph"]["epic"]["title"][:150]
            or not payload["body"].startswith("<!-- collegium-run:" + self.root + " -->\n\n")
        ):
            raise PolicyError("Final PR leaves its accepted target or identity")
        return mutation_request(self.config["repository"], operation["operation"], payload)

    def witness(self, operation, *, prepare=False, native=None):
        from . import epic_integration_contract as contract
        from .namespace_publication import signed_checked

        request = self.checked(operation, write=native is not None)
        identity = digest(operation)
        saved = [
            e["data"]
            for e in self.journal.events(self.root)
            if e["kind"] == "aggregate_final_witness"
            and e["data"].get("descriptor_digest") == identity
        ]
        if prepare and not saved:
            if native is None or self.observation_only or native != self.identity:
                raise PolicyError("Final witness needs its current original writer")
            body = self._binding(operation, request, native)
            artifact = self.artifacts.put(
                {"request": request, "seal": contract.signed(body, self.key)}
            )
            self.journal.record(
                self.root,
                "aggregate_final_witness",
                {"descriptor_digest": identity, "artifact_digest": artifact},
            )
            saved = [{"artifact_digest": artifact}]
        if len(saved) != 1:
            raise PolicyError("Final observation needs one original immutable witness")
        value = self.artifacts.get(saved[0]["artifact_digest"])
        if set(value) != {"request", "seal"}:
            raise PolicyError("Final original witness differs")
        body = signed_checked(value["seal"], self.key)
        writer = body.get("native_identity")
        if (
            not isinstance(writer, dict)
            or set(writer) != {"automation_id", "run_id", "attempt_id"}
            or writer.get("automation_id") != self.config["recovery_store"]["owner"]
            or body != self._binding(operation, request, writer)
            or value["request"] != request
            or native is not None
            and (writer != native or native != self.identity)
        ):
            raise PolicyError("Final original request or writer differs")
        return request, writer

    def _binding(self, operation, request, writer):
        from .config import config_digest

        return {
            "schema_version": "aggregate-final-witness/v1",
            "config_digest": config_digest(self.config),
            "transport_config_digest": config_digest(self.transport_config),
            "policy_digest": digest(self.policy),
            "graph_digest": self.document()["graph_digest"],
            "descriptor_digest": digest(operation),
            "request_digest": digest(request),
            "native_identity": writer,
        }


def hold_changed_target(engine, root, doc, github, head, *, clear_paused=False):
    """Expose a frozen-target mismatch without granting target-refresh authority."""
    from .shutdown import requested

    if not engine.config.get("epic_delivery") or requested(engine.journal, root):
        return None
    from .epic_profile import publication_policy

    policy = publication_policy(
        engine.config, root, doc, journal=engine.journal, control_key=engine.control_key
    )
    actual = github.ref(policy["base_branch"])
    expected = policy["target_head"]
    if actual == expected:
        previous = doc.get("finalization_hold")
        if previous and (not doc["paused"] or clear_paused):
            with engine.journal.transaction():
                doc.pop("finalization_hold")
                if doc.get("reason") in {
                    TARGET_REASON,
                    "Target action requires reconciliation; original request retained",
                }:
                    doc.pop("reason")
                if clear_paused:
                    doc["paused"] = False
                    doc.pop("target_policy_hold", None)
                if doc["state"] == "waiting_final_target_refresh":
                    doc["state"] = "queued"
                engine.journal.record(
                    root,
                    "epic_finalization_hold_cleared",
                    {"previous_hold_digest": digest(previous), "observed_target": expected},
                )
                engine.save(root, doc)
        return None
    if actual is None and policy.get("create_target"):
        return None  # Preserve an explicitly installed literal target-creation policy.
    observed = actual if isinstance(actual, str) and re.fullmatch(r"[a-f0-9]{40}", actual) else None
    hold = {
        "schema_version": "epic-finalization-hold/v1",
        "code": "final_target_changed" if observed else "final_target_unavailable",
        "expected_target": expected,
        "observed_target": observed,
        "source_head": head,
        "required_action": "review_target_revision" if observed else "check_target_access",
    }
    if "target_revision" in doc:
        hold["required_action"] = "review_new_target_policy" if observed else "check_target_access"
    previous = doc.get("finalization_hold")
    if previous and doc.get("integration_head") is None:
        # A retry cannot replace a held source anchor merely by observing again.
        hold["source_head"] = previous.get("source_head")
    # Resolve a first source pin before taking the SQLite write lock. Existing
    # signed target witnesses and revisions always retain their original source.
    nodes = list(doc["nodes"].values())
    pin_candidate = (
        observed
        and engine.config.get("epic_origin")
        and doc.get("integration_head") is None
        and not doc.get("target_revision")
        and not doc.get("final_pr")
        and not any(e["kind"] == "epic_target_prepared" for e in engine.journal.events(root))
        and (not previous or previous.get("source_head") == head)
        and doc.get("native_head") == head
        and nodes
        and all(
            node["state"] == "merged"
            and node.get("merged")
            and (node.get("native_merge") or {}).get("ref") == engine.config["base_branch"]
            for node in nodes
        )
        and head in {node["native_merge"].get("sha") for node in nodes}
        and github.ref(engine.config["base_branch"]) == head
    )
    with engine.journal.transaction():
        if pin_candidate:
            # This is the reconciled accepted candidate, not a quality verdict,
            # worker admission, target revision or replacement authority.
            doc["integration_head"] = head
            engine.journal.record(
                root,
                "epic_target_candidate_pinned",
                {"head": head, "graph_digest": doc["graph_digest"]},
            )
        doc.update(
            state="waiting_final_target_refresh",
            finalization_hold=hold,
            reason=TARGET_REASON,
        )
        engine.save(root, doc)
        engine.pause(root, True)
        if previous != hold:
            engine.journal.record(root, "epic_finalization_hold", hold)
        # Capacity checks retain unresolved effects; the separate Git lease and
        # original admission/worker/publication witnesses are never rewritten.
        engine.capacity.release(root)
    return {"run_id": root, **engine.load(root)}


def publish(engine, root, policy):
    """All publication entry points share readiness and target-drift handling."""
    if root != policy["epic_id"] or engine.config["repository"] != policy["repository"]:
        raise PolicyError("No installed final PR policy for this epic")
    doc = engine.load(root)
    if engine.config.get("epic_delivery"):
        from .epic_profile import publication_policy

        if (
            publication_policy(
                engine.config, root, doc, journal=engine.journal, control_key=engine.control_key
            )
            != policy
        ):
            raise PolicyError("Final policy differs from its configured epic target")
    if doc["paused"]:
        if doc["state"] == "waiting_final_target_refresh" and doc.get("finalization_hold"):
            return {"run_id": root, **doc}
        raise PolicyError("Final PR requires the accepted integrated graph and distinct target")
    if (
        not isinstance(doc["integration_head"], str)
        or not re.fullmatch(r"[a-f0-9]{40}", doc["integration_head"])
        or policy["head"] != doc["integration_head"]
        or not all(n["merged"] and n["state"] == "merged" for n in doc["nodes"].values())
    ):
        raise PolicyError("Final PR requires the accepted integrated graph and distinct target")
    completed = (
        engine.config.get("epic_delivery", {}).get("schema_version") == "epic-delivery/v2"
        and doc.get("ci_probe", {}).get("state") == "closed"
        and bool(doc.get("final_pr", {}).get("pr"))
        and doc["final_pr"].get("head") == doc["integration_head"]
        and doc["final_pr"].get("policy_digest") == digest(policy)
    )
    if not completed:
        doc["state"] = "publishing_final_pr"
        engine.save(root, doc)
    github = engine.github_factory(root)
    github.scope()
    held = hold_changed_target(engine, root, doc, github, doc["integration_head"])
    if held is not None:
        return held
    from .epic_integration import ProbeProjectionPending

    try:
        if completed:
            return _publish(engine, root, policy, observation_only=True)
        return _publish(engine, root, policy)
    except ProbeProjectionPending as exc:
        doc = engine.load(root)
        doc.update(state="waiting_integration_probe", reason=str(exc))
        return engine.save(root, doc)
    except PolicyError:
        held = hold_changed_target(engine, root, engine.load(root), github, doc["integration_head"])
        if held is not None:
            return held
        if completed:
            doc = engine.load(root)
            doc.update(
                state="blocked",
                reason="Completed final publication requires current proof reconciliation",
            )
            engine.save(root, doc)
        raise  # The persisted state remains pending, never fabricated green readiness.


def _publish(engine, root, policy, *, observation_only=False):
    doc = engine.load(root)
    if root != policy["epic_id"] or engine.config["repository"] != policy["repository"]:
        raise PolicyError("No installed final PR policy for this epic")
    if doc["graph"]["epic"]["source"] == "jira" and (
        engine.config.get("epic_delivery") or engine.config.get("epic", {}).get("jira")
    ):
        from .jira_epics import read_graph

        if read_graph(doc["graph"]["epic"]["source_id"], engine.config) != doc["graph"]:
            raise PolicyError("Jira acceptance/dependencies changed before final publication")
    head = doc["integration_head"]
    if (
        head != policy["head"]
        or engine.config["base_branch"] != policy["source_branch"]
        or policy["base_branch"] == policy["source_branch"]
        or doc.get("paused")
        or not all(n["merged"] and n["state"] == "merged" for n in doc["nodes"].values())
    ):
        raise PolicyError("Final PR requires the accepted integrated graph and distinct target")
    if engine.config.get("epic_delivery"):
        import json

        from .config import config_digest
        from .domain import Task
        from .epic_profile import publication_policy

        if (
            publication_policy(
                engine.config, root, doc, journal=engine.journal, control_key=engine.control_key
            )
            != policy
        ):
            raise PolicyError("Final policy differs from its configured epic target")
        task = Task(**json.loads(engine.journal.get(root)["task"]))
        expected = {
            "head": head,
            "base": policy["target_head"],
            "acceptance_digest": task.acceptance_digest,
            "config_digest": config_digest(engine.config),
        }
        if any(
            (doc.get(stage) or {}).get("revision") != expected for stage in ("validation", "review")
        ):
            raise PolicyError("Final epic lacks current-profile combined evidence")
    for stage in ("validation", "review"):
        receipt = doc.get(stage) or {}
        if receipt.get("verdict") != "pass" or receipt.get("revision", {}).get("head") != head:
            raise PolicyError("Final PR lacks accepted exact-head integration evidence")
    if doc["validation"]["session_id"] == doc["review"]["session_id"]:
        raise PolicyError("Final integration review must be independent")
    original = engine.github_factory(root)
    if original.ref(policy["source_branch"]) != head:
        raise PolicyError("Integrated source ref changed before final publication")
    for node in doc["nodes"].values():
        if not engine.merged(
            node["run_id"], engine.driver(node["run_id"])._load(node["run_id"]), head
        ):
            raise PolicyError("Final PR child merge evidence is no longer satisfied")
    if engine.config.get("epic_delivery", {}).get("schema_version") == "epic-delivery/v2":
        from .epic_integration import Actions

        actions = engine.native_actions or Actions(
            engine.config,
            engine.journal,
            engine.http,
            root,
            engine.control_key,
            engine.native_identity or {},
            artifacts=engine.artifacts,
        )
        if observation_only:
            # Re-observe the original owned closed object. This lane cannot
            # create/repair resources; exact current final-PR CI is checked below.
            actions.current_probe(engine, head, allow_closed=True)
            checks, statuses = None, None
        else:
            checks, statuses = actions.combined_evidence(engine, head)
    else:
        checks, statuses = commit_evidence(original, head)
    if not observation_only and (
        inspect_ci(
            checks,
            statuses,
            head=head,
            required=engine.config["required_checks"],
            external_action_checks=engine.config.get("external_action_checks", []),
        )["state"]
        != "green"
    ):
        raise PolicyError("Combined head is not currently green")
    from .epic_profile import publication_config

    config = publication_config(engine.config, policy)
    github = NativeGithubApp(config, engine.http, engine.journal, root)
    github.scope()
    from .recovery_clients import ObservationGithub

    broker = PRBroker(
        config,
        engine.journal,
        ObservationGithub(github) if observation_only else github,
        observation_only=observation_only,
    )
    final = doc.setdefault(
        "final_pr",
        {
            "policy_digest": digest(policy),
            "head": head,
            "target_head": policy["target_head"],
            "started_at": time.time(),
        },
    )
    if final["policy_digest"] != digest(policy):
        raise PolicyError("Final publication policy changed after admission")
    if "aggregate_admission" in engine.config:
        github.publication_authority = FinalAuthority(
            engine.config,
            engine.journal,
            engine.artifacts,
            root,
            engine.control_key,
            engine.native_identity,
            observation_only=observation_only,
        )

    def observe_target():
        value = github.ref(policy["base_branch"])
        if value is None:
            return None
        if value != policy["target_head"]:
            raise PolicyError("Final PR target base drifted")
        return {"head": value}

    target = observe_target()
    if target is None:
        if not policy.get("create_target"):
            raise PolicyError("Final PR target is missing")
        engine.save(root, doc)
        target = broker.action(
            root,
            "epic-final-target",
            "branch",
            {"ref": "refs/heads/" + policy["base_branch"], "sha": policy["target_head"]},
            observe_target,
        )
    base = target["head"]

    def tree(sha):
        commit = github.read("/git/commits/" + sha)
        result = github.read("/git/trees/" + commit["tree"]["sha"] + "?recursive=1")
        if result.get("truncated"):
            raise PolicyError("Final diff tree is incomplete")
        return {e["path"]: (e["mode"], e["sha"]) for e in result["tree"] if e["type"] != "tree"}

    if engine.contains(github, head, base) is not True:
        raise PolicyError("Final target is not a verified ancestor of the integrated head")
    before, after = tree(base), tree(head)
    changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
    claimed = [p for n in doc["graph"]["tickets"] for p in n["paths"]]
    if not changed or any(
        not any(
            p == allowed or (allowed.endswith("/") and p.startswith(allowed)) for allowed in ceiling
        )
        for p in changed
        for ceiling in (claimed, policy["allowed_paths"])
    ):
        raise PolicyError("Final diff includes unclaimed or forbidden files")
    if github.ref(policy["source_branch"]) != head or github.ref(policy["base_branch"]) != base:
        raise PolicyError("Final refs changed during diff verification")
    engine.save(root, doc)
    branch = broker.branch(root, head)
    description = (
        "Combined epic integration has independent validation/review at "
        + head
        + ".\n\n"
        + "Children: "
        + ", ".join(str(n["merged"]["pr"]["number"]) for n in doc["nodes"].values())
        + ".\nFiles: "
        + ", ".join(changed)
        + ".\nFinal merge requires owner acceptance."
    )
    pr = broker.open_pr(
        root,
        branch,
        head,
        base,
        "[Collegium epic] " + doc["graph"]["epic"]["title"][:150],
        description=description,
    )
    current = github.read("/pulls/" + str(pr["number"]))
    if (
        current["head"]["sha"] != head
        or current["base"]["sha"] != base
        or current["base"].get("ref") != policy["base_branch"]
        or current["head"].get("ref") != branch
        or any(
            current[side].get("repo", {}).get("id") != config["repository_id"]
            for side in ("head", "base")
        )
        or f"<!-- collegium-run:{root} -->" not in (current.get("body") or "")
        or current.get("state") != "open"
        or current.get("draft") is not False
    ):
        raise PolicyError("Final PR no longer matches its exact revision")
    # A previous child/integration workflow on this SHA is not the final PR's CI.
    runs = github.pages("/actions/runs?event=pull_request&head_sha=" + head, "workflow_runs")
    runs = [
        r
        for r in runs
        if r.get("head_sha") == head
        and r.get("event") == "pull_request"
        and any(p.get("number") == pr["number"] for p in r.get("pull_requests", []))
    ]
    checks, statuses = commit_evidence(github, head)
    suites = {r["check_suite_id"] for r in runs}
    selected = [c for c in checks if c.get("check_suite", {}).get("id") in suites]
    external = config.get("external_action_checks", [])
    statuses = [s for s in statuses if s["context"] in external]
    ci = inspect_ci(
        selected,
        statuses,
        head=head,
        required=config["required_checks"],
        external_action_checks=external,
    )
    latest = github.read("/pulls/" + str(pr["number"]))
    if (
        latest["head"]["sha"] != head
        or latest["base"]["sha"] != base
        or latest["base"].get("ref") != policy["base_branch"]
        or latest["head"].get("ref") != branch
        or any(
            latest[side].get("repo", {}).get("id") != config["repository_id"]
            for side in ("head", "base")
        )
        or f"<!-- collegium-run:{root} -->" not in (latest.get("body") or "")
        or latest.get("state") != "open"
        or latest.get("draft") is not False
        or github.ref(branch) != head
        or github.ref(policy["base_branch"]) != base
        or github.ref(policy["source_branch"]) != head
        or latest.get("mergeable") is False
    ):
        raise PolicyError("Final PR or refs changed while collecting CI")
    if ci["state"] == "green" and latest.get("mergeable") is not True:
        ci["state"] = "waiting"
    final.update(
        pr=pr,
        branch=branch,
        changed_paths=changed,
        ci={
            "head": head,
            "state": ci["state"],
            **({"external_actions": ci["external_actions"]} if ci.get("external_actions") else {}),
            "evidence": engine.artifacts.put(
                {"runs": runs, "checks": selected, "statuses": statuses}
            ),
        },
    )
    doc.update(
        state=(
            "closing_integration_probe"
            if engine.config.get("epic_delivery", {}).get("schema_version") == "epic-delivery/v2"
            and doc.get("ci_probe", {}).get("state") != "closed"
            else "ready_for_acceptance"
        )
        if ci["state"] == "green"
        else "waiting_final_pr_ci"
        if ci["state"] == "waiting"
        else "blocked",
        delivered=False,
    )
    if ci["state"] == "green":
        doc.pop("reason", None)
    if ci["state"] == "waiting" and time.time() - final["started_at"] > config.get(
        "ci_timeout_seconds", 900
    ):
        doc.update(state="blocked", reason="Final PR CI deadline exceeded")
    result = engine.save(root, doc)
    engine.journal.checkpoint({"kind": "tick", "run_id": root})
    return result

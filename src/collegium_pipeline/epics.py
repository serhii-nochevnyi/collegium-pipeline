"""Immutable epic DAGs over the existing ticket engine; no merge authority."""

import json
import re
import time
from dataclasses import asdict

from .artifacts import Artifacts
from .broker import commit_evidence
from .capacity import Capacity, checked_paths
from .ci import inspect_ci
from .config import config_digest
from .delivery import Delivery
from .delivery_workers import NativeJobs
from .domain import PolicyError, Task, digest
from .effort import runtime_evidence, tool_result
from .platform import confirmed_pending_launch
from .store import CheckpointError


class AncestryPending(PolicyError):
    """A bounded read has not exhausted the immutable commit graph yet."""


def task_checked(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"source", "source_id", "repository", "title", "requirements"}
        or any(not isinstance(v, str) for v in value.values())
    ):
        raise PolicyError("Malformed task snapshot")
    return Task(**value)


def graph_checked(value, config):
    if "epic_delivery" in config:
        from .epic_profile import configured

        configured(config)
    if not isinstance(value, dict) or set(value) != {
        "schema_version",
        "version",
        "strategy",
        "epic",
        "tickets",
    }:
        raise PolicyError("Expected an explicit epic/v1 graph")
    if (
        value["schema_version"] != "epic/v1"
        or type(value["version"]) is not int
        or value["version"] != 1
        or value["strategy"] != config.get("epic_delivery", {}).get("strategy", "direct_to_base")
    ):
        raise PolicyError("Graph strategy must match the installed immutable version1 profile")
    if len(json.dumps(value).encode()) > 1_000_000:
        raise PolicyError("Epic graph exceeds snapshot budget")
    epic = task_checked(value["epic"])
    if epic.repository != config["repository"]:
        raise PolicyError("Epic repository mapping differs")
    nodes = value["tickets"]
    if not isinstance(nodes, list) or not 1 <= len(nodes) <= config.get("epic", {}).get(
        "max_tickets", 100
    ):
        raise PolicyError("An epic needs1..max_tickets children")
    keys, identities = set(), {(epic.source, epic.source_id)}
    normalized = []
    for node in nodes:
        if not isinstance(node, dict) or set(node) != {
            "key",
            "task",
            "depends_on",
            "paths",
            "resources",
        }:
            raise PolicyError("Invalid epic ticket fields")
        task = task_checked(node["task"])
        key, deps = node["key"], node["depends_on"]
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", key)
            or key in keys
        ):
            raise PolicyError("Duplicate or invalid ticket key")
        identity = (task.source, task.source_id)
        if identity in identities or task.repository != epic.repository:
            raise PolicyError("Duplicate ticket identity or unknown repository mapping")
        if (
            not isinstance(deps, list)
            or any(not isinstance(d, str) for d in deps)
            or len(set(deps)) != len(deps)
        ):
            raise PolicyError("Invalid dependency list")
        paths = checked_paths(node["paths"] or config["allowed_paths"], config["allowed_paths"])
        resources = node["resources"]
        if resources is not None and (
            not isinstance(resources, list)
            or any(not isinstance(r, str) or not r or len(r) > 200 for r in resources)
        ):
            raise PolicyError("Invalid ticket resource claims")
        normalized.append(
            {
                **node,
                "task": asdict(task),
                "paths": paths,
                "depends_on": sorted(deps),
                "resources": None if resources is None else sorted(set(resources)),
            }
        )
        keys.add(key)
        identities.add(identity)
    pending = {n["key"]: set(n["depends_on"]) for n in normalized}
    if any(deps - keys for deps in pending.values()):
        raise PolicyError("Unknown prerequisite in epic graph")
    visited = set()
    while pending:
        ready = {key for key, deps in pending.items() if deps <= visited}
        if not ready:
            raise PolicyError("Epic dependency cycle")
        visited |= ready
        pending = {key: deps for key, deps in pending.items() if key not in ready}
    return {**value, "epic": asdict(epic), "tickets": sorted(normalized, key=lambda n: n["key"])}


class Epics:
    def __init__(
        self,
        config,
        journal,
        github_factory,
        http,
        artifacts,
        *,
        clock=None,
        final_policy=None,
        native_identity=None,
        control_key=None,
        target_registry=None,
        worker_initializer=None,
    ):
        self.config, self.journal, self.github_factory, self.http = (
            config,
            journal,
            github_factory,
            http,
        )
        self.artifacts = Artifacts(artifacts)
        self.clock = clock
        if worker_initializer is not None and not callable(worker_initializer):
            raise PolicyError("Epic worker initializer must be callable")
        self.worker_initializer = worker_initializer
        self.final_policy = final_policy
        self.native_actions = None
        self.target_registry = target_registry
        self.native_identity, self.control_key = native_identity, control_key
        self.capacity = Capacity(journal, config)
        journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS epics "
            "(run_id TEXT PRIMARY KEY REFERENCES runs(id), document TEXT NOT NULL)"
        )
        journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS epic_nodes "
            "(epic_id TEXT NOT NULL REFERENCES epics(run_id), "
            "ticket_key TEXT NOT NULL, run_id TEXT NOT NULL REFERENCES runs(id), "
            "PRIMARY KEY(epic_id,ticket_key))"
        )
        journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS ancestry "
            "(identity TEXT PRIMARY KEY, document TEXT NOT NULL)"
        )

    def save(self, root, doc):
        with self.journal.transaction():
            self.journal.connection.execute(
                "INSERT INTO epics VALUES(?,?) "
                "ON CONFLICT(run_id) DO UPDATE SET document=excluded.document",
                (root, json.dumps(doc, sort_keys=True)),
            )
            self.journal._event(
                root, "epic_tick", {"state": doc["state"], "graph_digest": doc["graph_digest"]}
            )
        return {"run_id": root, **doc}

    def load(self, root):
        row = self.journal.connection.execute(
            "SELECT document FROM epics WHERE run_id=?", (root,)
        ).fetchone()
        if not row or self.journal.get(root)["config_digest"] != config_digest(self.config):
            raise PolicyError("Epic missing or its configuration changed")
        return json.loads(row[0])

    def admit(self, graph, *, approved_decision=False):
        graph = graph_checked(graph, self.config)
        with self.journal.transaction():
            root = self.journal.admit(
                Task(**graph["epic"]),
                config_digest(self.config),
                purpose="epic",
                approved_decision=approved_decision,
            )
            exists = self.journal.connection.execute(
                "SELECT document FROM epics WHERE run_id=?", (root,)
            ).fetchone()
            if exists:
                doc = json.loads(exists[0])
                if doc["graph_digest"] != digest(graph):
                    raise PolicyError("Epic graph changed; explicit paused replan is required")
                return {"run_id": root, **doc}
            doc = {
                "graph": graph,
                "graph_digest": digest(graph),
                "version": 1,
                "paused": False,
                "state": "queued",
                "cursor": 0,
                "base": None,
                "integration_head": None,
                "integration_attempt": 0,
                "validation": None,
                "review": None,
                "tokens": 0,
                "nodes": {},
                "delivered": False,
            }
            if "epic_delivery" in self.config:
                from .epic_profile import bind

                doc["epic_publication"] = bind(self, root, graph)
            self.save(root, doc)
            self.capacity.register(root, resources=["repository:*"], epic=root, dormant=True)
            for node in graph["tickets"]:
                child = self.journal.admit(
                    Task(**node["task"]),
                    config_digest(self.config),
                    approved_decision=approved_decision,
                )
                self.capacity.register(
                    child, paths=node["paths"], resources=node["resources"], epic=root, dormant=True
                )
                self.journal.connection.execute(
                    "INSERT INTO epic_nodes VALUES(?,?,?)", (root, node["key"], child)
                )
                doc["nodes"][node["key"]] = {
                    "run_id": child,
                    "state": "queued",
                    "reason": "dependencies",
                    "merged": None,
                }
            return self.save(root, doc)

    def pause(self, root, paused):
        if type(paused) is not bool:
            raise PolicyError("Pause must be boolean")
        doc = self.load(root)
        from .shutdown import requested

        if not paused and requested(self.journal, root):
            raise PolicyError("A cancelled/drained epic cannot resume")
        with self.journal.transaction():
            doc["paused"] = paused
            if paused:
                for run in [root, *[n["run_id"] for n in doc["nodes"].values()]]:
                    self.journal.connection.execute(
                        "UPDATE ticket_claims SET state='dormant' "
                        "WHERE run_id=? AND state='waiting'",
                        (run,),
                    )
            return self.save(root, doc)

    def jobs(self):
        jobs = NativeJobs(
            self.config,
            self.journal,
            self.http,
            self.artifacts,
            **({"clock": self.clock} if self.clock else {}),
        )
        if self.worker_initializer is not None:
            self.worker_initializer(jobs)
        return jobs

    def driver(self, root):
        github = self.github_factory(root)
        if self.config.get("epic_origin"):
            from .namespace_publication import Authority
            from .native_broker import NativeGithubApp

            if (
                isinstance(github, NativeGithubApp)
                and self.control_key
                and self.native_identity
                and any(
                    e["kind"] == "epic_context_reference"
                    for e in self.journal.events(self.config["epic_origin"]["root_id"])
                )
            ):
                github.namespace_authority = Authority(
                    self.config,
                    self.journal,
                    self.http,
                    self.artifacts,
                    root,
                    self.control_key,
                    self.native_identity or {},
                )
        return Delivery(
            self.config,
            self.journal,
            github,
            self.http,
            self.artifacts.directory,
            workers=self.jobs(),
            **({"clock": self.clock} if self.clock else {}),
        )

    def settle(self, root, doc=None):
        jobs = self.jobs()
        result = jobs.drain(root)
        if doc is not None:
            doc["tokens"] += result["tokens"] - doc.get("drained_tokens", 0)
            doc["drained_tokens"] = result["tokens"]
            doc["settlement"] = result
        self.capacity.release(root)
        return result

    def defer_waiters(self, root, doc):
        for run in [root, *[n["run_id"] for n in doc["nodes"].values()]]:
            self.capacity.defer(run, root)

    def budget(self, doc):
        spent, reserved = doc["tokens"], 0
        for node in doc["nodes"].values():
            driver = self.driver(node["run_id"])
            delivery = driver._load(node["run_id"]) or {}
            if delivery:
                driver.account_usage(node["run_id"], delivery)
            used = delivery.get("tokens", 0)
            spent += used
            if self.capacity.get(node["run_id"])["state"] in {"active", "parked"}:
                reserved += max(0, self.config["max_total_tokens"] - used)
        return spent, reserved

    def contains(self, github, base, merge):
        identity = digest([self.config["repository_id"], base, merge])
        row = self.journal.connection.execute(
            "SELECT document FROM ancestry WHERE identity=?", (identity,)
        ).fetchone()
        state = json.loads(row[0]) if row else {"pending": [base], "seen": [], "result": None}
        if state["result"] is not None:
            return state["result"]
        pending, seen = state["pending"], set(state["seen"])
        for _ in range(32):
            if not pending or merge in seen:
                break
            commit = pending.pop()
            if commit in seen:
                continue
            seen.add(commit)
            if commit == merge:
                break
            parents = github.read("/git/commits/" + commit).get("parents")
            if not isinstance(parents, list) or any(
                not re.fullmatch(r"[a-f0-9]{40}", p.get("sha", "")) for p in parents
            ):
                raise PolicyError("Incomplete Git ancestry response")
            if any(p["sha"] == merge for p in parents):
                seen.add(merge)
                break
            # Prefer mainline while retaining every alternate parent for completeness.
            pending.extend(p["sha"] for p in reversed(parents))
        result = True if merge in seen else None if pending else False
        self.journal.connection.execute(
            "INSERT INTO ancestry VALUES(?,?) "
            "ON CONFLICT(identity) DO UPDATE SET document=excluded.document",
            (identity, json.dumps({"pending": pending, "seen": sorted(seen), "result": result})),
        )
        return result

    def needs_worker(self, child, delivery):
        delivery = delivery or {"state": "planning", "cycle": 0, "plan_attempt": 0}
        stage = delivery["state"]
        if stage not in {
            "planning",
            "plan_review",
            "implementing",
            "validating",
            "reviewing",
            "fixing",
        }:
            return False
        key = f"{delivery['cycle']}:{stage}:{delivery['plan_attempt']}"
        row = self.journal.connection.execute(
            "SELECT id FROM runs WHERE source_id=?", (child + ":" + key,)
        ).fetchone()
        return self.job_needs_admission(row[0] if row else None)

    def job_needs_admission(self, job):
        if job is None:
            return True
        if any(e["kind"] == "worker_completed" for e in self.journal.events(job)):
            return False
        # A durable intent or named session is not proof that its paid prompt began.
        # Unknown intents retain their claims, but cannot bypass budget admission.
        return confirmed_pending_launch(self.journal, job) is None

    def merged(self, root, delivery, base):
        if (
            not delivery
            or delivery["state"] != "ready_for_acceptance"
            or not delivery.get("ci_green")
        ):
            return None
        github = self.github_factory(root)
        pr = github.read(f"/pulls/{delivery['pr']['number']}")
        if (
            pr.get("node_id") != delivery["pr"]["node_id"]
            or pr.get("head", {}).get("sha") != delivery["head"]
            or pr.get("head", {}).get("ref") != delivery["branch"]
            or pr.get("base", {}).get("repo", {}).get("id") != self.config["repository_id"]
            or pr.get("base", {}).get("ref") != self.config["base_branch"]
            or any(
                not delivery.get(s) or delivery[s]["revision"]["head"] != delivery["head"]
                for s in ("validation", "review")
            )
        ):
            raise PolicyError("Prerequisite PR identity or accepted revision changed")
        if pr.get("merged") is not True:
            if pr.get("state") != "open":
                raise PolicyError("Prerequisite PR was closed without merge")
            return None
        merge = pr.get("merge_commit_sha")
        if (
            pr.get("state") != "closed"
            or not pr.get("merged_at")
            or (merge is not None and not re.fullmatch(r"[a-f0-9]{40}", merge))
        ):
            raise PolicyError("Merged prerequisite identity differs")
        checks, statuses = commit_evidence(github, delivery["head"])
        if (
            inspect_ci(
                checks,
                statuses,
                head=delivery["head"],
                required=self.config["required_checks"],
                external_action_checks=self.config.get("external_action_checks", []),
            )["state"]
            != "green"
        ):
            raise PolicyError("Merged prerequisite exact-head CI is no longer green")
        # REST 2026-03-10 removed merge_commit_sha. For a head-preserving merge,
        # actual merged lifecycle plus accepted-head ancestry is sufficient. A
        # squash/rebase whose accepted head is absent remains fail-closed.
        contained = self.contains(github, base, merge or delivery["head"])
        if contained is None:
            raise AncestryPending("Continuing bounded ancestry verification at the selected base")
        if not contained:
            raise PolicyError("Prerequisite merge is not contained in the selected base")
        return {
            "pr": delivery["pr"],
            "head": delivery["head"],
            "merge_commit": merge,
            "contained_commit": merge or delivery["head"],
            "ancestry_proof": "merge_commit" if merge else "accepted_head",
            "observed_base": base,
        }

    def step(self, root, *, expected_base=None):
        if "aggregate_admission" in self.config:
            context = getattr(self.journal, "aggregate_native_controller", None)
            if (
                context is None
                or context.config != self.config
                or self.worker_initializer != context.initialize
            ):
                raise PolicyError(
                    "Aggregate epic execution requires its verified native pool route"
                )
        from .shutdown import requested

        if requested(self.journal, root):
            return {"run_id": root, **self.load(root)}
        if not self.config.get("execution_enabled") or not self.config.get("broker_enabled"):
            raise PolicyError("Epic execution and broker are disabled")
        doc = self.load(root)
        github = self.github_factory(root)
        if self.config.get("epic_delivery", {}).get("schema_version") == "epic-delivery/v2":
            from .epic_integration import Actions

            self.native_actions = Actions(
                self.config,
                self.journal,
                self.http,
                root,
                self.control_key,
                self.native_identity or {},
                artifacts=self.artifacts,
            )
            if doc["paused"]:
                return self.save(root, doc)
        if doc["state"] in {"failed", "blocked"}:
            self.settle(root, doc)
            for status in doc["nodes"].values():
                self.driver(status["run_id"]).workers.drain(status["run_id"])
                self.capacity.release(status["run_id"])
            return self.save(root, doc)
        if self.native_actions:
            doc = self.native_actions.synchronize(self)
        if "target_revision" in doc:
            from .epic_final_pr import hold_changed_target
            from .epic_integration import ProbeProjectionPending
            from .target_state import validated

            revision = validated(self.config, self.journal, root, doc, self.control_key)
            github.scope()
            head = github.ref(self.config["base_branch"])
            if head != revision["head"] or expected_base is not None and head != expected_base:
                raise PolicyError("Adopted integration ref changed; reconcile before new work")
            held = hold_changed_target(self, root, doc, github, head)
            if held is not None:
                return held
            if doc.get("ci_probe", {}).get("state") == "closed" and doc.get("final_pr", {}).get(
                "pr"
            ):
                from .epic_final_pr import publish
                from .epic_profile import publication_policy

                policy = publication_policy(
                    self.config, root, doc, journal=self.journal, control_key=self.control_key
                )
                return publish(self, root, policy)
            if not all(n["state"] == "merged" and n.get("merged") for n in doc["nodes"].values()):
                raise PolicyError(
                    "Adopted target requires its original accepted children; no child redispatch"
                )
            try:
                self.native_actions.probe(self)
            except ProbeProjectionPending as exc:
                doc.update(state="waiting_integration_probe", reason=str(exc))
                return self.save(root, doc)
            # The signed target merge preserves every accepted child and modeled
            # byte. Revalidate only combined work; no old cache/bootstrap/child RPC.
            return self.integrate(root, doc, github, head, self.budget(doc)[0])
        if (
            self.native_actions
            and doc.get("ci_probe", {}).get("state") == "closed"
            and doc.get("final_pr", {}).get("pr")
        ):
            from .epic_final_pr import publish
            from .epic_profile import publication_policy

            policy = publication_policy(
                self.config, root, doc, journal=self.journal, control_key=self.control_key
            )
            return publish(self, root, policy)
        if self.native_actions:
            self.native_actions.prepare_context()
        if self.native_actions and doc["epic_publication"]["bootstrap"]["state"] != "ready":
            self.native_actions.ensure(self)
            doc = self.load(root)
        github.scope()
        base = github.ref(self.config["base_branch"])
        if self.native_actions and base != doc.get("native_head"):
            raise PolicyError("Integration ref differs from its accepted native history")
        if self.native_actions and any(n.get("native_merge") for n in doc["nodes"].values()):
            self.native_actions.probe(self)
            doc = self.load(root)
        if expected_base is not None and base != expected_base:
            raise PolicyError("Base changed after service verification; no dispatch")
        if not isinstance(base, str) or not re.fullmatch(r"[a-f0-9]{40}", base):
            raise PolicyError("Epic requires an exact configured base SHA")
        if doc["base"] is None:
            doc["base"] = (
                doc["epic_publication"]["target_head"] if self.config.get("epic_delivery") else base
            )
        if doc["integration_head"] not in {None, base}:
            doc.update(state="blocked", reason="Integration base changed; explicit replan required")
            self.settle(root, doc)
            self.defer_waiters(root, doc)
            return self.save(root, doc)
        if self.native_actions:
            deliveries = {
                k: self.driver(n["run_id"])._load(n["run_id"]) for k, n in doc["nodes"].items()
            }
            active = [
                d
                for k, d in deliveries.items()
                if self.capacity.get(doc["nodes"][k]["run_id"])["state"] == "active"
                or d
                and d["state"] not in {"ready_for_acceptance", "failed", "blocked"}
                and not doc["nodes"][k].get("native_merge")
            ]
            pending = any(
                self.journal.connection.execute(
                    "SELECT 1 FROM runs WHERE source_id LIKE ? AND pending_intent IS NOT NULL",
                    (n["run_id"] + ":%",),
                ).fetchone()
                for n in doc["nodes"].values()
            )
            if self.config.get("epic_origin") or (
                not pending
                and all(
                    d and d["state"] in {"ready_for_acceptance", "failed", "blocked"}
                    for d in active
                )
            ):
                for key, delivery in deliveries.items():
                    node = doc["nodes"][key]
                    if (
                        delivery
                        and delivery["state"] == "ready_for_acceptance"
                        and not node.get("native_merge")
                        and not self.journal.connection.execute(
                            "SELECT 1 FROM runs WHERE source_id LIKE ? "
                            "AND pending_intent IS NOT NULL",
                            (node["run_id"] + ":%",),
                        ).fetchone()
                    ):
                        if delivery["base"] != base:
                            self.native_actions.refresh(self, key, base)
                            return {"run_id": root, **self.load(root)}
                        node["native_merge"] = self.native_actions.merge(key)
                        doc["native_head"] = node["native_merge"]["sha"]
                        return self.save(root, doc)
        documents, failures = {}, {}
        # Refresh ALL prerequisite proofs against ONE head before any admission.
        for key, status in doc["nodes"].items():
            child = status["run_id"]
            delivery = self.driver(child)._load(child)
            if (
                delivery
                and delivery["state"] != "ready_for_acceptance"
                and self.capacity.get(child)["state"] == "active"
                and delivery["base"] != base
                and not self.config.get("epic_origin")
            ):
                driver = self.driver(child)
                delivery.update(state="blocked", reason="Base changed during active ticket work")
                driver.workers.drain(child)
                driver.account_usage(child, delivery)
                driver._save(child, delivery)
                self.capacity.release(child)
                status.update(state="blocked", reason=delivery["reason"])
            documents[key] = delivery
            status["merged"] = None
            if (
                delivery
                and delivery["state"] == "ready_for_acceptance"
                and status["state"] != "blocked"
            ):
                try:
                    # Readiness is durable even if an older dispatcher stopped before
                    # updating the capacity row. Recover that boundary before drift checks.
                    self.capacity.hold_ready(child)
                    status["merged"] = self.merged(child, delivery, base)
                    status.update(
                        state="merged" if status["merged"] else "awaiting_merge", reason=None
                    )
                    if not status["merged"]:
                        self.capacity.hold_ready(child)
                except AncestryPending as exc:
                    status.update(state="waiting_prerequisite_evidence", reason=str(exc))
                except PolicyError as exc:
                    failures[key] = str(exc)
        if github.ref(self.config["base_branch"]) != base:
            doc["state"] = "waiting_base_refresh"
            self.defer_waiters(root, doc)
            return self.save(root, doc)
        for key, reason in failures.items():
            doc["nodes"][key].update(state="blocked", reason=reason, merged=None)
        for status in doc["nodes"].values():
            if status["merged"]:
                self.capacity.release(status["run_id"])
        if not all(n["merged"] for n in doc["nodes"].values()):
            self.capacity.defer(root, root)
            if self.capacity.get(root)["state"] == "active":
                doc.update(
                    state="blocked", reason="Integration prerequisites changed during active work"
                )
                self.settle(root, doc)
                return self.save(root, doc)
        nodes = doc["graph"]["tickets"]
        order = nodes[doc["cursor"] :] + nodes[: doc["cursor"]]
        doc["cursor"] = (doc["cursor"] + 1) % len(nodes)
        policy = self.config.get("epic", {})
        for node in order:
            status = doc["nodes"][node["key"]]
            child, delivery = status["run_id"], documents[node["key"]]
            if status["merged"] or status["state"] == "awaiting_merge":
                continue
            if (delivery and delivery["state"] in {"failed", "blocked"}) or status[
                "state"
            ] == "blocked":
                self.driver(child).workers.drain(child)
                if delivery:
                    self.driver(child).account_usage(child, delivery)
                    if delivery["state"] in {"failed", "blocked"}:
                        status.update(state=delivery["state"], reason=delivery.get("reason"))
                self.capacity.release(child)
                continue
            if delivery and delivery["state"] == "ready_for_acceptance":
                self.capacity.hold_ready(child)
                continue
            claim = self.capacity.get(child)
            if claim["state"] != "active":
                dependencies = [doc["nodes"][d] for d in node["depends_on"]]
                if any(
                    d["state"] in {"failed", "blocked", "blocked_dependency"} for d in dependencies
                ):
                    status.update(state="blocked_dependency", reason="failed prerequisite")
                    self.capacity.defer(child, root)
                    continue
                if not all(d["merged"] for d in dependencies):
                    status.update(
                        state="queued", reason="prerequisite must be merged, not merely PR-ready"
                    )
                    self.capacity.defer(child, root)
                    continue
                if doc["paused"]:
                    status.update(reason="epic paused")
                    self.capacity.defer(child, root)
                    continue
                spent, reserved = self.budget(doc)
                # A parked admission retains its original remaining token reservation.
                # Reacquire only compute; existing worker/per-ticket gates still apply.
                if claim["state"] != "parked" and spent + reserved + self.config[
                    "max_total_tokens"
                ] + policy.get(
                    "integration_token_reserve", self.config["max_total_tokens"]
                ) > policy.get(
                    "max_total_tokens", self.config["max_total_tokens"] * (len(nodes) + 1)
                ):
                    status.update(reason="epic token reservation exhausted")
                    self.capacity.defer(child, root)
                    continue
                self.capacity.activate(child, root)
                if not self.capacity.acquire(child, epic_owner=root):
                    status.update(reason="capacity or resource conflict")
                    continue
            spent, _ = self.budget(doc)
            if self.needs_worker(child, delivery) and spent >= policy.get(
                "max_total_tokens", self.config["max_total_tokens"] * (len(nodes) + 1)
            ):
                status.update(
                    state="blocked", reason="Actual epic token admission budget exhausted"
                )
                self.capacity.release(child)
                continue
            self.save(root, doc)
            self.journal.checkpoint({"kind": "tick", "run_id": root, "child": child})
            try:
                result = self.driver(child).step(child, epic_owner=root, expected_base=base)
                status.update(
                    state=result["state"], reason=result.get("reason") or result.get("action")
                )
            except CheckpointError:
                raise
            except PolicyError as exc:
                status.update(state="blocked", reason=str(exc))
                self.capacity.release(child)
            self.save(root, doc)
        if all(n["merged"] for n in doc["nodes"].values()):
            if not doc["paused"] or self.capacity.get(root)["state"] == "active":
                # Re-read observed usage after this tick; prior reservations are estimates.
                spent = doc["tokens"] + sum(
                    (self.driver(n["run_id"])._load(n["run_id"]) or {}).get("tokens", 0)
                    for n in doc["nodes"].values()
                )
                return self.integrate(root, doc, github, base, spent)
        doc["state"] = (
            "paused"
            if doc["paused"]
            else "blocked_children"
            if any(
                n["state"] in {"failed", "blocked", "blocked_dependency"}
                for n in doc["nodes"].values()
            )
            else "running"
        )
        return self.save(root, doc)

    def integration_key(self, doc, head, stage):
        key = "epic:" + head + ":" + stage
        return key + (":" + str(doc["integration_attempt"]) if doc["integration_attempt"] else "")

    def retry_integration_json(self, root, doc, key):
        rows = self.journal.connection.execute(
            "SELECT id FROM runs WHERE source_id=?", (root + ":" + key,)
        ).fetchall()
        if len(rows) != 1:
            raise PolicyError("JSON retry needs exactly one existing integration job")
        job = rows[0]["id"]
        if job in doc.get("integration_json_retries", []):
            return self.save(root, doc)
        self.settle(root, doc)
        events = self.journal.events(job)
        drained = [e["data"] for e in events if e["kind"] == "worker_drained"]
        if (
            self.journal.get(job)["state"] != "failed"
            or len(drained) != 1
            or doc["settlement"]["pending"]
        ):
            raise PolicyError("JSON retry cannot replace an uncertain integration turn")
        observed = self.artifacts.get(drained[0]["artifact_digest"])
        packet = json.loads(json.loads(self.journal.get(job)["task"])["requirements"])
        stage = packet["stage"]
        admission = self.journal.get(root)
        if (
            stage not in {"validating", "reviewing"}
            or packet["revision"]
            != {
                "head": doc["integration_head"],
                "base": doc["base"],
                "acceptance_digest": Task(**json.loads(admission["task"])).acceptance_digest,
                "config_digest": admission["config_digest"],
            }
            or admission["config_digest"] != config_digest(self.config)
        ):
            raise PolicyError("JSON retry differs from its pinned integration revision")
        jobs = self.jobs()
        from .domain import select_model

        binding = jobs.binding(
            select_model(
                "executor" if stage == "validating" else "code_reviewer",
                profile=self.config.get("model_policy", "codex"),
            )
        )
        runtime_evidence(observed, binding, **{k: drained[0][k] for k in ("session_id", "turn_id")})
        user = next(e for e in observed["events"] if e.get("type") == "user.message")
        if (
            json.loads(
                "".join(p.get("text", "") for p in user["content"] if p.get("type") == "text")
            )
            != packet
        ):
            raise PolicyError("JSON retry original prompt differs")
        _, result = tool_result(
            observed, packet["checkout_command"], index=1, harness=binding.harness
        )
        markers = [
            s for s in result.get("output", "").splitlines() if s.startswith("COLLEGIUM_CHECKOUT=")
        ]
        if (
            len(markers) != 1
            or json.loads(markers[0].split("=", 1)[1])["head"] != doc["integration_head"]
        ):
            raise PolicyError("JSON retry has no pinned checkout evidence")
        checkout = json.loads(markers[0].split("=", 1)[1])
        if stage == "validating" and (
            [r.get("argv") for r in checkout.get("results", [])]
            != self.config["validation_commands"]
            or any(
                type(r.get("exit_code")) is not int or r["exit_code"] != 0
                for r in checkout["results"]
            )
        ):
            raise PolicyError("JSON retry cannot replace failed validation commands")
        try:
            json.loads(observed["turn"].get("answer"))
        except (ValueError, TypeError):
            pass
        else:
            raise PolicyError("JSON retry cannot replace a syntactically valid verdict")
        if doc["integration_attempt"] >= self.config["max_repair_attempts"]:
            doc.update(state="blocked", reason="Integration JSON retry limit exhausted")
        else:
            doc["integration_attempt"] += 1
            doc.setdefault("integration_json_retries", []).append(job)
            doc.update(
                state="retrying_integration_" + stage,
                reason=None,
                integration_feedback={
                    "kind": "invalid_result_json",
                    "instructions": (
                        "Return exactly one valid result_schema JSON object. No Markdown or prose "
                        "corrections. Correct values inside that object before returning."
                    ),
                },
            )
        return self.save(root, doc)

    def integrate(self, root, doc, github, head, spent):
        if doc["integration_head"] not in {None, head}:
            doc.update(state="blocked", reason="Integration base changed; explicit replan required")
            self.settle(root, doc)
            return self.save(root, doc)
        policy = self.final_policy
        if "epic_delivery" in self.config:
            from .epic_profile import publication_policy

            policy = publication_policy(
                self.config, root, doc, journal=self.journal, control_key=self.control_key
            )
        finalizing = bool(policy and root == policy["epic_id"])
        if finalizing and doc["state"] == "ready_for_acceptance" and not doc.get("final_pr"):
            # Migrate old premature readiness before any fallible provider read.
            doc["state"] = "publishing_final_pr"
            self.save(root, doc)
        if github.ref(self.config["base_branch"]) != head:
            doc["state"] = "waiting_base_refresh"
            return self.save(root, doc)
        from .epic_final_pr import hold_changed_target

        held = hold_changed_target(self, root, doc, github, head)
        if held is not None:
            return held
        stage = "validating" if not doc["validation"] else "reviewing"
        if not doc["review"]:
            self.capacity.activate(root, root)
            if not self.capacity.acquire(root, epic_owner=root):
                doc["state"] = "waiting_integration_capacity"
                return self.save(root, doc)
            key = self.integration_key(doc, head, stage)
            existing = self.journal.connection.execute(
                "SELECT id FROM runs WHERE source_id=?", (root + ":" + key,)
            ).fetchone()
            policy = self.config.get("epic", {})
            if self.job_needs_admission(existing[0] if existing else None) and (
                doc["tokens"]
                >= policy.get("integration_token_reserve", self.config["max_total_tokens"])
                or spent
                >= policy.get(
                    "max_total_tokens", self.config["max_total_tokens"] * (len(doc["nodes"]) + 1)
                )
            ):
                doc.update(
                    state="blocked",
                    reason="Total epic or integration token admission budget exhausted",
                )
                self.settle(root, doc)
                return self.save(root, doc)
            if github.ref(self.config["base_branch"]) != head:
                self.capacity.release(root)
                doc["state"] = "waiting_base_refresh"
                return self.save(root, doc)
            # Queueing holds no revision-specific work. Pin only after admission,
            # and preserve this SHA once a native effect might have started.
            doc["integration_head"] = head
            self.save(root, doc)
            self.journal.checkpoint({"kind": "tick", "run_id": root, "head": head})
            jobs = self.jobs()
            context = {
                "plan": {"graph": doc["graph"], "merged": doc["nodes"]},
                "candidate": {"head": head},
                "validation": doc["validation"],
                "feedback": doc.get("integration_feedback"),
            }
            try:
                result = jobs.step(root, key, stage, head, doc["base"], context)
            except CheckpointError:
                raise
            except PolicyError as exc:
                rejected = any(
                    e["kind"] == "integration_json_rejected" and e["data"]["key"] == key
                    for e in self.journal.events(root)
                )
                if str(exc) == "Invalid worker result JSON" or rejected:
                    if not rejected:
                        self.journal.record(root, "integration_json_rejected", {"key": key})
                    return self.retry_integration_json(root, doc, key)
                doc.update(state="blocked", reason=str(exc))
                self.settle(root, doc)
                return self.save(root, doc)
            doc["state"] = "integrating_" + stage
            if result:
                doc["tokens"] += result["observed_tokens"]
                if result["verdict"] != "pass":
                    doc.update(state="blocked", reason="Combined epic validation/review failed")
                    self.settle(root, doc)
                else:
                    doc["validation" if stage == "validating" else "review"] = result
            return self.save(root, doc)
        # Existing ready evidence is rechecked without entering the dispatch queue.
        if doc["review"]["session_id"] == doc["validation"]["session_id"]:
            raise PolicyError("Epic integration review is not independent")
        from .epic_integration import ProbeProjectionPending

        try:
            checks, statuses = (
                self.native_actions.combined_evidence(self, head)
                if self.native_actions
                else commit_evidence(github, head)
            )
        except ProbeProjectionPending as exc:
            doc.update(state="waiting_integration_probe", reason=str(exc))
            return self.save(root, doc)
        ci = inspect_ci(
            checks,
            statuses,
            head=head,
            required=self.config["required_checks"],
            external_action_checks=self.config.get("external_action_checks", []),
        )
        if github.ref(self.config["base_branch"]) != head:
            doc.update(state="blocked", reason="Base moved while collecting integration evidence")
            self.settle(root, doc)
            return self.save(root, doc)
        doc["integration_ci"] = {
            "head": head,
            "state": ci["state"],
            **({"external_actions": ci["external_actions"]} if ci.get("external_actions") else {}),
            "evidence": self.artifacts.put({"checks": checks, "statuses": statuses}),
        }
        now = self.clock() if self.clock else time.time()
        doc.setdefault("integration_ci_started_at", now)
        doc["state"] = (
            ("publishing_final_pr" if finalizing else "ready_for_acceptance")
            if ci["state"] == "green"
            else "waiting_integration_ci"
            if ci["state"] == "waiting"
            else "blocked"
        )
        if ci["state"] == "waiting" and now - doc["integration_ci_started_at"] > self.config.get(
            "ci_timeout_seconds", 900
        ):
            doc.update(state="blocked", reason="Epic integration CI deadline exceeded")
        # Finished native jobs need no work/queue claim while CI is observed.
        self.capacity.release(root)
        result = self.save(root, doc)
        if ci["state"] == "green" and finalizing:
            from .epic_final_pr import publish

            result = publish(self, root, policy)
            if self.native_actions and result["state"] in {
                "ready_for_acceptance",
                "closing_integration_probe",
            }:
                doc = self.load(root)
                doc["state"] = "closing_integration_probe"
                self.save(root, doc)
                self.native_actions.probe(self, close=True)
                doc = self.load(root)
                if "target_revision" in doc:
                    from .epic_profile import publication_policy

                    result = publish(
                        self,
                        root,
                        publication_policy(
                            self.config,
                            root,
                            doc,
                            journal=self.journal,
                            control_key=self.control_key,
                        ),
                    )
                else:
                    doc["state"] = "ready_for_acceptance"
                    result = self.save(root, doc)
            return result
        return result

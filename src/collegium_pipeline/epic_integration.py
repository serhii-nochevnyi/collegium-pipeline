"""Checkpointed native epic actions through a separately pinned integration App role."""

import json
import time

from . import epic_integration_contract as contract
from .broker import PRBroker, broker_unstarted
from .config import config_digest
from .domain import PolicyError, digest
from .epic_profile import configured, integration_policy
from .native_broker import ScriptTransport


class ProbeProjectionPending(PolicyError):
    """The owned probe metadata has not projected its verified current refs yet."""


def action_id(core):
    return digest(
        {
            k: core[k]
            for k in (
                "epic_id",
                "graph_digest",
                "config_digest",
                "policy_digest",
                "bootstrap",
                "action",
            )
        }
    )


class Actions:
    def __init__(self, config, journal, http, root, key, identity, *, artifacts=None):
        self.config, self.journal, self.root = config, journal, root
        self.key, self.identity = key, identity
        spec = configured(config)
        self.policy = integration_policy(config)
        scope = {
            "repository": config["repository"],
            "base_branch": config["base_branch"],
            "allowed_paths": config["allowed_paths"],
        }
        contract.policy_checked(self.policy, scope)
        if not key or identity.get("automation_id") != self.policy["owner"]:
            raise PolicyError("Native actions need their current controller authority")
        self.transport = ScriptTransport(
            {**config, "native_broker": spec["integration_broker"]},
            http,
            journal,
            root,
            control_key=True,
        )
        self.path = "/repos/" + config["repository"] + "/epic-integration"
        self.write_authority = None
        self.contexts = None
        self.namespaced = bool(config.get("epic_origin"))
        self.http, self.artifacts = http, artifacts
        if self.namespaced:
            from .namespace_client import Contexts

            if artifacts is None:
                raise PolicyError("Namespace actions require their immutable context artifacts")
            if any(e["kind"] == "epic_context_reference" for e in journal.events(root)):
                self.contexts = Contexts(config, journal, http, artifacts, root, key, identity)
            self.path = "/repos/" + config["repository"] + "/epic-namespace"

    def prepare_context(self):
        """Complete cache transfer before preparing any uncertain Git effect."""
        if self.namespaced:
            if self.contexts is None:
                from .namespace_client import Contexts

                self.contexts = Contexts(
                    self.config,
                    self.journal,
                    self.http,
                    self.artifacts,
                    self.root,
                    self.key,
                    self.identity,
                )
            return self.contexts.prepare()

    def document(self):
        row = self.journal.connection.execute(
            "SELECT document FROM epics WHERE run_id=?", (self.root,)
        ).fetchone()
        if not row or self.journal.get(self.root)["config_digest"] != config_digest(self.config):
            raise PolicyError("Integration action lacks its frozen epic admission")
        doc = json.loads(row[0])
        if doc["graph_digest"] != digest(doc["graph"]) or doc["epic_publication"][
            "profile_digest"
        ] != digest(configured(self.config)):
            raise PolicyError("Native graph or profile changed after admission")
        return doc

    def scope(self):
        return self.transport.scope()

    def _proof(self, core, authority=None, *, purpose="observe"):
        doc = self.document()
        binding = doc["epic_publication"]
        if (
            core["epic_id"] != self.root
            or core["graph_digest"] != doc["graph_digest"]
            or core["config_digest"] != config_digest(self.config)
            or core["policy_digest"] != digest(self.policy)
            or core["bootstrap"] != binding["bootstrap"].get("action")
            or core["bootstrap"]["target_head"] != binding["target_head"]
            or core["action_id"] != action_id(core)
        ):
            raise PolicyError("Integration payload differs from the accepted graph/target")
        issued = int(time.time())
        authority = authority or {
            "native_identity": self.identity,
            "issued_at": issued,
            "expires_at": issued + min(7200, self.config.get("max_delivery_seconds", 3600) + 120),
        }
        if self.namespaced:
            if self.contexts is None:
                raise PolicyError("Namespace graph context must be prepared before Git actions")
            from . import epic_namespace as namespace
            from .namespace_client import namespace_policy

            return namespace.signed_request(
                namespace_policy(self.config, "integration"),
                self.contexts.ref,
                "integration-action",
                core,
                authority["native_identity"],
                self.key,
                purpose=purpose,
                issued_at=authority["issued_at"],
                expires_at=authority["expires_at"],
            )
        body = {
            "schema_version": "epic-integration-action/v2",
            "owner": self.policy["owner"],
            **core,
            "graph": doc["graph"],
            "children": {k: n["run_id"] for k, n in doc["nodes"].items()},
            **authority,
            "purpose": purpose,
        }
        proof = contract.signed(body, self.key)
        contract.verified(proof, self.policy, self.key)
        return proof

    def mutate(self, operation, payload):
        if operation != "epic_integration" or self.write_authority is None:
            raise PolicyError("Only the prepared typed integration effect may write")
        return self.transport.request(
            "NS_ACTION" if self.namespaced else "EPIC_ACTION",
            self.path,
            self._proof(payload, self.write_authority, purpose="write"),
        )[0]

    def observe(self, core):
        value, _ = self.transport.request("GET", self.path + "/observe", self._proof(core))
        if value.get("observed") is not True:
            return None
        result = {k: v for k, v in value.items() if k != "observed"}
        contract.sha(result["sha"])
        expected_ref = self.policy["integration_branch"]
        if core["action"]["kind"] == "refresh":
            expected_ref = (
                "collegium/" + self.document()["nodes"][core["action"]["child_key"]]["run_id"]
            )
        if result.get("ref") != expected_ref:
            raise PolicyError("Integration observation targets another ref")
        return result

    def core(self, action):
        doc = self.document()
        bootstrap = doc["epic_publication"]["bootstrap"]["action"]
        core = {
            "epic_id": self.root,
            "graph_digest": doc["graph_digest"],
            "config_digest": config_digest(self.config),
            "policy_digest": digest(self.policy),
            "bootstrap": bootstrap,
            "action": action,
        }
        core["action_id"] = action_id(core)
        return core

    def perform(self, core, *, observation_only=False):
        self._proof(core)  # Validate even a cached broker_done entry against this admission.
        prepared = [
            e["data"]["core"]
            for e in self.journal.events(self.root)
            if e["kind"] == "epic_integration_prepared"
            and e["data"]["core"]["action_id"] == core["action_id"]
        ]
        if prepared and prepared[-1] != core:
            raise PolicyError("Prepared integration semantics changed")
        if not prepared:
            self.journal.record(self.root, "epic_integration_prepared", {"core": core})
        if not observation_only:
            prior = [
                e["data"]
                for e in self.journal.events(self.root)
                if e["kind"] == "epic_integration_authority"
                and e["data"]["action_id"] == core["action_id"]
                and e["data"]["native_run"] == self.identity["run_id"]
                and e["data"]["authority"]["native_identity"] == self.identity
            ]
            if prior:
                self.write_authority = prior[-1]["authority"]
            else:
                issued = int(time.time())
                self.write_authority = {
                    "native_identity": self.identity,
                    "issued_at": issued,
                    "expires_at": issued
                    + min(7200, self.config.get("max_delivery_seconds", 3600) + 120),
                }
                self.journal.record(
                    self.root,
                    "epic_integration_authority",
                    {
                        "action_id": core["action_id"],
                        "native_run": self.identity["run_id"],
                        "authority": self.write_authority,
                    },
                )
        return PRBroker(self.config, self.journal, self, observation_only=observation_only).action(
            self.root,
            "integration:" + core["action_id"],
            "epic_integration",
            core,
            lambda: self.observe(core),
        )

    def synchronize(self, engine):
        """Restore accepted results before evaluating a moved integration ref."""
        events = self.journal.events(self.root)
        prepared = {
            "integration:" + e["data"]["core"]["action_id"]: e["data"]["core"]
            for e in events
            if e["kind"] == "epic_integration_prepared"
        }
        done = {e["data"]["key"] for e in events if e["kind"] == "broker_done"}
        intents = {e["data"]["key"] for e in events if e["kind"] == "broker_intent"}
        for key, core in prepared.items():
            identity = digest(
                {"run": self.root, "key": key, "operation": "epic_integration", "payload": core}
            )
            if (
                key in intents
                and key not in done
                and not broker_unstarted(self.journal, self.root, key, identity)
            ):
                self.perform(core, observation_only=True)
        doc = self.document()
        original = json.dumps(doc, sort_keys=True)
        for event in self.journal.events(self.root):
            if event["kind"] != "broker_done" or event["data"]["key"] not in prepared:
                continue
            core = prepared[event["data"]["key"]]
            self._proof(core)
            result = event["data"]["result"]
            if core["action"]["kind"] == "probe":
                if core["action"]["operation"] == "close":
                    doc["ci_probe"].update(state="closed", closed=result)
                    if doc["state"] == "closing_integration_probe":
                        from .epic_profile import publication_policy

                        final = doc.get("final_pr") or {}
                        accepted = publication_policy(
                            self.config, self.root, doc, journal=self.journal, control_key=self.key
                        )
                        if (
                            result.get("state") != "closed"
                            or result.get("sha") != doc["integration_head"]
                            or result.get("ref") != self.policy["integration_branch"]
                            or result.get("pr") != doc["ci_probe"]["pr"]
                            or core["action"]["pr"] != doc["ci_probe"]["pr"]
                            or core["action"]["final_pr"]
                            != {k: final.get("pr", {}).get(k) for k in ("number", "node_id")}
                            or core["action"]["head"] != accepted["head"]
                            or core["action"]["target_head"] != accepted["target_head"]
                            or final.get("policy_digest") != digest(accepted)
                            or final.get("head") != accepted["head"]
                            or final.get("target_head") != accepted["target_head"]
                            or final.get("ci", {}).get("state") != "green"
                        ):
                            raise PolicyError(
                                "Probe closure does not complete this exact final revision"
                            )
                        doc["state"] = "ready_for_acceptance"
                elif "ci_probe" not in doc:
                    doc["ci_probe"] = {"core": core, **result}
                continue
            if core["action"]["kind"] == "refresh":
                doc = self._apply_refresh(engine, core, result, doc=doc)
                continue
            if result.get("ref") != self.policy["integration_branch"]:
                raise PolicyError("Accepted integration result targets another ref")
            if core["action"]["kind"] == "ensure":
                if result["sha"] != core["action"]["target_head"]:
                    raise PolicyError("Recovered seed differs from the frozen target")
                doc["epic_publication"]["bootstrap"].update(state="ready", result=result)
            elif core["action"]["kind"] == "merge":
                doc["nodes"][core["action"]["child_key"]]["native_merge"] = result
            else:
                raise PolicyError("Unknown accepted integration action")
            doc["native_head"] = contract.sha(result["sha"])
        if "target_revision" in doc:
            from .target_state import validated

            accepted = validated(
                self.config, self.journal, self.root, doc, self.key, check_native=False
            )
            doc["native_head"] = accepted["head"]
        if json.dumps(doc, sort_keys=True) != original:
            engine.save(self.root, doc)
        if "target_revision" in doc:
            from .target_probe_client import synchronize

            return synchronize(engine, self.root)
        return doc

    def probe(self, engine, *, close=False):
        doc = self.document()
        existing = doc.get("ci_probe")
        if "target_revision" in doc and not (existing and existing["state"] == "closed"):
            if close:
                if engine.target_registry is None:
                    raise PolicyError(
                        "Revised target probe closure requires its separate accepted capability"
                    )
                return engine.target_registry.close(engine, self.root)
            _, pr = self.current_probe(engine, doc["integration_head"])
            return {
                "state": "open",
                "ref": self.policy["integration_branch"],
                "sha": pr["head"]["sha"],
                "pr": existing["pr"],
            }
        if not close and existing and existing["state"] == "closed":
            if (
                doc["state"] != "ready_for_acceptance"
                or doc.get("final_pr", {}).get("ci", {}).get("state") != "green"
            ):
                raise PolicyError("Closed probe lacks accepted final publication")
            return existing["closed"]
        if close:
            if (
                not existing
                or not doc.get("final_pr")
                or doc["final_pr"].get("ci", {}).get("state") != "green"
            ):
                raise PolicyError("Probe closes only after the final PR is green")
            core = self.core(
                {
                    "kind": "probe",
                    "operation": "close",
                    "head": doc["integration_head"],
                    "target_head": doc["epic_publication"]["target_head"],
                    "pr": existing["pr"],
                    "final_pr": doc["final_pr"]["pr"],
                }
            )
            # Broker PR results may contain URLs; the signed close role accepts identity only.
            core["action"]["final_pr"] = {
                k: core["action"]["final_pr"][k] for k in ("number", "node_id")
            }
            core["action_id"] = action_id(core)
        elif existing:
            core = existing["core"]
        else:
            if not any(n.get("native_merge") for n in doc["nodes"].values()):
                raise PolicyError("CI probe requires an accepted child integration")
            core = self.core(
                {
                    "kind": "probe",
                    "operation": "ensure",
                    "head": doc["native_head"],
                    "target_head": doc["epic_publication"]["target_head"],
                }
            )
        result = self.perform(core)
        if not result or result.get("state") != ("closed" if close else "open"):
            raise PolicyError("CI probe effect has no accepted readback")
        doc = self.document()
        if close:
            doc["ci_probe"].update(state="closed", closed=result)
        else:
            doc["ci_probe"] = {"core": core, **result}
        engine.save(self.root, doc)
        return result

    def current_probe(self, engine, head, *, allow_closed=False):
        from .native_broker import NativeGithubApp

        spec = configured(self.config)
        config = {
            **self.config,
            "base_branch": spec["final_branch"],
            "native_broker": spec["final_broker"],
        }
        github = NativeGithubApp(config, engine.http, self.journal, self.root)
        github.scope()
        doc = self.document()
        from .epic_profile import publication_policy

        final = publication_policy(
            self.config, self.root, doc, journal=self.journal, control_key=self.key
        )
        probe = doc.get("ci_probe")
        expected_state = "closed" if allow_closed else "open"
        if not probe or probe["state"] != expected_state:
            raise PolicyError("Combined CI requires its exact graph-owned probe lifecycle")
        pr = github.read("/pulls/" + str(probe["pr"]["number"]))
        if (
            pr.get("node_id") != probe["pr"]["node_id"]
            or pr.get("state") != expected_state
            or pr.get("draft") is not True
            or pr.get("merged") is not False
            or pr["head"].get("ref") != self.policy["integration_branch"]
            or pr["base"].get("ref") != spec["final_branch"]
            or any(
                pr[side].get("repo", {}).get("id") != self.config["repository_id"]
                for side in ("head", "base")
            )
            or "<!-- collegium-epic-ci:" + self.root + " -->\n\n" not in (pr.get("body") or "")
        ):
            raise PolicyError("Combined CI probe identity or revision changed")
        if "target_revision" in doc:
            if (
                github.ref(self.policy["integration_branch"]) != head
                or github.ref(spec["final_branch"]) != final["target_head"]
            ):
                raise PolicyError("Target probe live refs changed from the accepted revision")
            allowed = {final["target_head"], doc["epic_publication"]["target_head"]}
            if pr["head"].get("sha") != head or pr["base"].get("sha") not in allowed:
                raise ProbeProjectionPending(
                    "Owned probe is waiting for its accepted ref projection"
                )
        elif pr["head"].get("sha") != head or pr["base"].get("sha") != final["target_head"]:
            raise PolicyError("Combined CI probe identity or revision changed")
        return github, pr

    def combined_evidence(self, engine, head):
        github, pr = self.current_probe(engine, head)
        _, checks, statuses = contract.workflow_evidence(
            lambda path: github.read(path), "", head, pr["number"]
        )
        # A check with the same name from another provider cannot satisfy this profile.
        checks = [
            c
            for c in checks
            if any(
                c.get("name") == r["name"] and (c.get("app") or {}).get("slug") == r["app_slug"]
                for r in self.policy["required_checks"]
            )
        ]
        return checks, []  # Only provider-pinned PR suites satisfy native integration.

    def prepare_bootstrap(self, engine):
        doc = self.document()
        frozen = doc["epic_publication"]["bootstrap"]
        if "action" in frozen:
            return frozen["action"]
        # A namespace is owned by this canonical UUID alone; an older root's
        # lease can never be inherited. The helper still fences an occupied ref.
        previous = None
        if not self.namespaced:
            value, _ = self.transport.request("GET", self.path + "/lease", None)
            previous = value.get("lease")
        closed = None
        if previous is not None:
            row = self.journal.connection.execute(
                "SELECT document FROM epics WHERE run_id=?", (previous["epic_id"],)
            ).fetchone()
            if not row:
                raise PolicyError(
                    "Unknown prior integration owner; explicit reconciliation required"
                )
            old = json.loads(row[0])
            shutdown = old.get("shutdown") or {}
            if (
                old["state"] not in {"cancelled", "drained"}
                or not shutdown.get("claims_released")
                or shutdown.get("pending_jobs")
                or shutdown.get("external_pending")
                or old["graph_digest"] != previous["graph_digest"]
                or self.journal.get(previous["epic_id"])["config_digest"]
                != previous["config_digest"]
                or digest({k: n["run_id"] for k, n in old["nodes"].items()})
                != previous["children_digest"]
                or old["epic_publication"]["target_head"] != previous["target_head"]
            ):
                raise PolicyError("Prior integration owner is not canonically closed and settled")
            closed = {**previous, "state": old["state"]}
        action = {
            "kind": "ensure",
            "expected_head": frozen["expected_head"],
            "target_head": frozen["target_head"],
            "previous_closed": closed,
        }
        frozen["action"] = action
        engine.save(self.root, doc)
        return action

    def ensure(self, engine):
        action = self.prepare_bootstrap(engine)
        result = self.perform(self.core(action))
        doc = self.document()
        if result["sha"] != action["target_head"]:
            raise PolicyError("Observed seed differs from the frozen target")
        doc["epic_publication"]["bootstrap"].update(state="ready", result=result)
        doc["native_head"] = result["sha"]
        engine.save(self.root, doc)
        return result

    def _apply_refresh(self, engine, core, result, *, doc=None):
        doc = self.document() if doc is None else doc
        action = core["action"]
        node = doc["nodes"][action["child_key"]]
        child = node["run_id"]
        if result.get("ref") != "collegium/" + child:
            raise PolicyError("Refreshed result belongs to another child branch")
        contract.sha(result["sha"])
        applied = [
            e
            for e in self.journal.events(child)
            if e["kind"] == "native_base_refresh" and e["data"]["action_id"] == core["action_id"]
        ]
        if applied:
            return doc
        driver = engine.driver(child)
        delivery = driver._load(child)
        if (
            not delivery
            or delivery["state"] != "ready_for_acceptance"
            or delivery["head"] != action["head"]
            or delivery["base"] != action["old_base"]
            or node.get("native_merge")
            or self.journal.connection.execute(
                "SELECT 1 FROM runs WHERE source_id LIKE ? AND pending_intent IS NOT NULL",
                (child + ":%",),
            ).fetchone()
        ):
            raise PolicyError("Child revision changed while refresh was in flight")
        receipt = {
            "action_id": core["action_id"],
            "old_head": delivery["head"],
            "old_base": delivery["base"],
            "new_head": result["sha"],
            "new_base": action["integration_head"],
            "previous": driver.artifacts.put(delivery),
        }
        delivery.update(
            head=result["sha"],
            base=action["integration_head"],
            state="validating",
            cycle=delivery["cycle"] + 1,
            plan_attempt=0,
            validation=None,
            review=None,
            ci_green=False,
            ci_started_at=None,
            reason=None,
            feedback={"native_base_refresh": receipt},
            native_refresh=receipt,
        )
        starts = [
            e["data"]["started_at"]
            for e in self.journal.events(self.root)
            if e["kind"] == "epic_start" and e["data"]["native_run"] == self.identity["run_id"]
        ]
        from .epic_drive import observation_seconds

        deadline = min(
            driver.clock() + observation_seconds(self.config),
            (starts[-1] if starts else driver.clock()) + observation_seconds(self.config),
        )
        with self.journal.transaction():
            engine.capacity.revalidate(child, self.root)
            driver._save(child, delivery)
            self.journal._event(child, "native_base_refresh", receipt)
            self.journal._event(
                child,
                "manual_delivery_deadline",
                {
                    "deadline": deadline,
                    "native_run": self.identity["run_id"],
                    "reason": "Graph-authorized refresh; fresh revision quality required",
                },
            )
            node.update(
                state="validating", reason="Integration base refreshed", native_refresh=receipt
            )
            engine.save(self.root, doc)
        return doc

    def refresh(self, engine, node_key, new_base):
        doc = self.document()
        node = doc["nodes"][node_key]
        delivery = engine.driver(node["run_id"])._load(node["run_id"])
        if (
            not delivery
            or delivery["state"] != "ready_for_acceptance"
            or not delivery.get("ci_green")
            or node.get("native_merge")
            or new_base == delivery["base"]
            or doc.get("native_head") != new_base
            or self.journal.connection.execute(
                "SELECT 1 FROM runs WHERE source_id LIKE ? AND pending_intent IS NOT NULL",
                (node["run_id"] + ":%",),
            ).fetchone()
        ):
            raise PolicyError("Refresh requires a settled accepted unmerged child")
        definition = next(n for n in doc["graph"]["tickets"] if n["key"] == node_key)
        dependencies = {}
        for dep in definition["depends_on"]:
            prior = doc["nodes"][dep]
            if not prior.get("merged") or not prior.get("native_merge"):
                raise PolicyError("Refresh prerequisite is not actually integrated")
            dependencies[dep] = prior["native_merge"]["sha"]
        core = self.core(
            {
                "kind": "refresh",
                "head": delivery["head"],
                "old_base": delivery["base"],
                "integration_head": new_base,
                "target_head": doc["epic_publication"]["target_head"],
                "child_key": node_key,
                "pr": delivery["pr"],
                "dependencies": dependencies,
                "quality": {k: delivery[k] for k in ("validation", "review")},
            }
        )
        result = self.perform(core)
        self._apply_refresh(engine, core, result)
        return result

    def merge(self, node_key):
        doc = self.document()
        node = doc["nodes"][node_key]
        row = self.journal.connection.execute(
            "SELECT document FROM deliveries WHERE run_id=?", (node["run_id"],)
        ).fetchone()
        delivery = json.loads(row[0]) if row else None
        if (
            not delivery
            or delivery["state"] != "ready_for_acceptance"
            or not delivery.get("ci_green")
        ):
            raise PolicyError("Native merge requires an accepted current child")
        if node.get("native_merge"):
            # The accepted action used the previous base. Reconstructing it at
            # the advanced ref would create a different logical action. Observe
            # the original receipt instead; this cannot admit another write.
            events = self.journal.events(self.root)
            completed = {
                e["data"]["key"]
                for e in events
                if e["kind"] == "broker_done" and e["data"]["result"] == node["native_merge"]
            }
            originals = {
                e["data"]["core"]["action_id"]: e["data"]["core"]
                for e in events
                if e["kind"] == "epic_integration_prepared"
                and e["data"]["core"]["action"].get("kind") == "merge"
                and e["data"]["core"]["action"].get("child_key") == node_key
                and e["data"]["core"]["action"].get("head") == delivery["head"]
                and "integration:" + e["data"]["core"]["action_id"] in completed
            }
            if len(originals) != 1:
                raise PolicyError("Accepted native merge lacks one original completed action")
            result = self.perform(next(iter(originals.values())), observation_only=True)
            if result != node["native_merge"]:
                raise PolicyError("Accepted native merge differs from its original result")
            return result
        if self.namespaced and (
            delivery["base"] != doc.get("native_head")
            or any(
                not delivery.get(stage)
                or delivery[stage].get("revision", {}).get("base") != delivery["base"]
                or delivery[stage].get("revision", {}).get("head") != delivery["head"]
                for stage in ("validation", "review")
            )
        ):
            raise PolicyError(
                "Child merge needs fresh validation and review at the live graph base"
            )
        dependencies = {}
        definition = next(n for n in doc["graph"]["tickets"] if n["key"] == node_key)
        for dep in definition["depends_on"]:
            prior = doc["nodes"][dep]
            if not prior.get("merged") or not prior.get("native_merge"):
                raise PolicyError("Native merge depends on accepted actual merge ancestry")
            dependencies[dep] = prior["native_merge"]["sha"]
        action = {
            "kind": "merge",
            "expected_head": delivery["base"],
            "target_head": doc["epic_publication"]["target_head"],
            "child_key": node_key,
            "head": delivery["head"],
            "pr": delivery["pr"],
            "quality": {k: delivery[k] for k in ("validation", "review")},
            "dependencies": dependencies,
        }
        return self.perform(self.core(action))


def reconcile(config, journal, http, operation, *, control_key=None, artifacts=None):
    """Use only the typed observation path, including during automatic recovery."""
    import os

    if operation["operation"] != "epic_integration":
        raise PolicyError("Unknown native integration recovery operation")
    identity = {
        k: os.environ.get(env, "")
        for k, env in (
            ("automation_id", "LAP_AUTOMATION_ID"),
            ("run_id", "LAP_RUN_ID"),
            ("attempt_id", "LAP_ATTEMPT_ID"),
        )
    }
    if config.get("epic_origin"):
        references = [
            e["data"]
            for e in journal.events(operation["run_id"])
            if e["kind"] == "epic_context_reference"
        ]
        if not references or not control_key:
            raise PolicyError("Namespace observation requires its frozen context and explicit key")
        # Read authority remains valid after its original owner has stopped.
        from . import epic_namespace as namespace
        from .namespace_client import namespace_policy

        frame = namespace.verified_request(
            references[-1]["observations"]["integration"],
            namespace_policy(config, "integration"),
            control_key,
        )
        identity = frame["native_identity"]
    literal_aggregate = "aggregate_admission" in config and not config.get("epic_origin")
    if literal_aggregate:
        if not control_key:
            raise PolicyError("Literal aggregate recovery requires its explicit control key")
        from scripts.aggregate.broker_http import integration_witness

        request = integration_witness(config, journal, operation, control_key, artifacts)
        if (
            set(request) != {"method", "path", "payload"}
            or request["method"] != "EPIC_ACTION"
            or request["path"] != "/repos/" + config["repository"] + "/epic-integration"
        ):
            raise PolicyError("Literal recovery original helper route differs")
        body = contract.verified(request["payload"], integration_policy(config), control_key)
        if body["purpose"] != "write":
            raise PolicyError("Literal recovery needs its original write authority")
        identity = body["native_identity"]
    actions = Actions(
        config,
        journal,
        http,
        operation["run_id"],
        control_key or os.environ.get("PIPELINE_CONTROL_KEY"),
        identity,
        artifacts=artifacts,
    )
    core = operation["payload"]
    if operation["key"] != "integration:" + action_id(core):
        raise PolicyError("Integration recovery action identity differs")
    if literal_aggregate:
        from scripts.aggregate.broker_observation import verify

        return verify(config, journal, actions.transport, operation, integration_actions=actions)[
            "result"
        ]
    from .integration_refusals import reconcile as reconcile_refusal

    refused = reconcile_refusal(actions, operation)
    if refused is not None:
        return refused
    return actions.perform(core, observation_only=True)

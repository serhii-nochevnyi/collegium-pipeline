"""Installed literal target capabilities, kept outside immutable admission config."""

import copy

from . import epic_integration_contract as contract
from . import target_authority, target_client, target_probe, target_probe_client, target_state
from . import target_revision as target
from .config import config_digest
from .domain import PolicyError
from .transport import RemoteError


class Registry:
    def __init__(self, value):
        if (
            not isinstance(value, dict)
            or set(value) != {"schema_version", "entries"}
            or value["schema_version"] != "epic-target-registry/v1"
            or not isinstance(value["entries"], list)
            or not 1 <= len(value["entries"]) <= 100
        ):
            raise PolicyError("Target capabilities need their installed literal registry")
        self.entries = {}
        for entry in value["entries"]:
            if not isinstance(entry, dict) or set(entry) != {"policy", "probe_policy", "binding"}:
                raise PolicyError("Target capability entry fields changed")
            policy = target.policy_checked(entry["policy"])
            target_probe.policy_checked(entry["probe_policy"], policy)
            target_client.binding_checked(entry["binding"])
            if policy["root_id"] in self.entries or entry["binding"]["automation_id"] in [
                policy["owner"],
                *policy["original_helpers"],
            ]:
                raise PolicyError(
                    "Target capability cannot borrow an original role or repeat a root"
                )
            self.entries[policy["root_id"]] = copy.deepcopy(entry)

    def for_engine(self, engine, root):
        if root not in self.entries:
            raise PolicyError("No separately installed target capability for this epic")
        entry = self.entries[root]
        policy, config, doc = entry["policy"], engine.config, engine.load(root)
        origin = config.get("epic_origin") or {}
        bootstrap = doc.get("epic_publication", {}).get("bootstrap", {}).get("action")
        helpers = {
            config["epic_delivery"][k]["automation_id"]: config["epic_delivery"][k][
                "approved_digest"
            ]
            for k in ("native_broker", "integration_broker", "final_broker")
        }
        if (
            any(
                policy[k] != config[k]
                for k in ("server", "project_id", "repository", "repository_id")
            )
            or policy["owner"] != config["recovery_store"]["owner"]
            or origin.get("root_id") != root
            or origin.get("template_digest") != policy["origin_digest"]
            or config_digest(config) != policy["config_digest"]
            or doc["graph_digest"] != policy["graph_digest"]
            or contract.identity(bootstrap) != policy["bootstrap_digest"]
            or policy["children"] != {k: n["run_id"] for k, n in doc["nodes"].items()}
            or policy["admission_target"] != doc["epic_publication"]["target_head"]
            or policy["integration_branch"] != config["base_branch"]
            or policy["final_branch"] != doc["epic_publication"]["target_branch"]
            or policy["original_helpers"] != sorted(helpers)
            or policy["original_helper_pins"] != helpers
        ):
            raise PolicyError("Installed target capability differs from original epic admission")
        probe = target_state.probe_checked(config, engine.journal, root, doc)
        if (
            probe is None
            or entry["probe_policy"]["probe"] != probe["pr"]
            or entry["probe_policy"]["creation_digest"] != contract.identity(probe["core"])
        ):
            raise PolicyError("Installed target capability differs from the original owned probe")
        records = [e for e in engine.journal.events(root) if e["kind"] == "epic_target_prepared"]
        if records:
            _, original = target_state.original(config, engine.journal, root, engine.control_key)
            if original["policy"] != policy or original["binding"] != entry["binding"]:
                raise PolicyError("Target capability cannot replace its original policy/helper")
        return copy.deepcopy(entry)

    def preview(self, engine, root):
        from .epic_final_pr import hold_changed_target

        entry = self.for_engine(engine, root)
        doc = engine.load(root)
        if (
            not doc.get("paused")
            or doc.get("state") != "waiting_final_target_refresh"
            or "target_revision" in doc
            or doc.get("final_pr")
            or any(e["kind"] == "epic_target_prepared" for e in engine.journal.events(root))
        ):
            raise PolicyError(
                "Target preview requires a held epic without an existing target intent"
            )
        github = engine.github_factory(root)
        github.scope()
        head = github.ref(engine.config["base_branch"])
        if head != doc["integration_head"] or head != doc.get("native_head"):
            raise PolicyError("Target preview cannot change the accepted integration source")
        held = hold_changed_target(engine, root, doc, github, head)
        if held is None or held["finalization_hold"].get("observed_target") is None:
            raise PolicyError("Target preview needs a distinct currently readable final target")
        hold = held["finalization_hold"]
        event = target_authority.event(
            {
                "hold_digest": contract.identity(hold),
                "expected_head": head,
                "target_head": hold["observed_target"],
            },
            entry["policy"],
        )
        engine.journal.checkpoint({"kind": "tick", "run_id": root})
        return {
            "run_id": root,
            "state": held["state"],
            "event": event,
            "policy_digest": contract.identity(entry["policy"]),
            "probe_policy_digest": contract.identity(entry["probe_policy"]),
            "agent_started": False,
        }

    def authorize(self, engine, root, event):
        entry = self.for_engine(engine, root)
        return entry, authorize_preview(engine, root, event)

    def refresh(self, engine, root, event):
        entry, records = self.authorize(engine, root, event)
        doc = engine.load(root)
        if not records:
            from .epic_final_pr import hold_changed_target

            github = engine.github_factory(root)
            github.scope()
            if github.ref(engine.config["base_branch"]) != event["source_head"]:
                raise PolicyError("Target preview source moved before intent; reconcile first")
            if github.ref(entry["policy"]["final_branch"]) != event["target_head"]:
                previous_hold = copy.deepcopy(doc["finalization_hold"])
                held = hold_changed_target(engine, root, doc, github, event["source_head"])
                if held is None:
                    raise PolicyError("Target preview no longer requires a target revision")
                if held["finalization_hold"]["observed_target"] != event["target_head"]:
                    engine.journal.record(
                        root,
                        "epic_target_preview_stale",
                        {
                            "event": event,
                            "identity": engine.native_identity,
                            "previous_hold": previous_hold,
                            "observed_hold": copy.deepcopy(held["finalization_hold"]),
                        },
                    )
                    engine.journal.checkpoint({"kind": "tick", "run_id": root})
                    return (
                        held  # No target witness/intent exists; a fresh preview remains possible.
                    )
        if records:
            prior_action = target_client.Actions(
                engine.config, engine.journal, engine.http, root, engine.control_key
            )
            held = self.refused_hold(engine, root, event, prior_action)
            if held is not None:
                return held
        action = target_client.Actions.prepare(
            engine,
            root,
            entry["policy"],
            entry["binding"],
            engine.native_identity,
            engine.control_key,
        )
        try:
            released = action.perform()
        except (RemoteError, PolicyError):
            held = self.refused_hold(engine, root, event, action)
            if held is not None:
                return held
            raise
        result = target_state.adopt(engine, root, released)
        if result["state"] == "waiting_integration_revalidation":
            result = engine.pause(root, False)
        return result

    def refused_hold(self, engine, root, event, action):
        from .epic_final_pr import hold_changed_target

        descriptor = action.descriptor()
        if any(
            e["kind"] == "broker_done" and e["data"]["key"] == descriptor["key"]
            for e in engine.journal.events(root)
        ):
            return None
        refusal = action.reconcile_refusal()
        if refusal is None:
            return None
        github = engine.github_factory(root)
        github.scope()
        if github.ref(action.policy["final_branch"]) == action.prepared["core"]["target_head"]:
            return None
        doc = engine.load(root)
        held = hold_changed_target(
            engine, root, doc, github, action.prepared["core"]["expected_head"]
        )
        if held is None:
            return None
        doc = engine.load(root)
        doc["finalization_hold"]["required_action"] = "review_new_target_policy"
        doc["reason"] = (
            "Target write was independently refused before effect; new policy decision required"
        )
        doc["pending_target_action"] = descriptor["key"]
        engine.save(root, doc)
        engine.journal.record(
            root,
            "epic_target_refused_hold",
            {
                "event": event,
                "identity": engine.native_identity,
                "descriptor_digest": contract.identity(descriptor),
                "evidence": refusal["evidence"],
                "hold": copy.deepcopy(doc["finalization_hold"]),
            },
        )
        engine.journal.checkpoint({"kind": "tick", "run_id": root})
        return {"run_id": root, **doc}

    def close(self, engine, root):
        entry = self.for_engine(engine, root)
        action = target_probe_client.Actions.prepare(
            engine, root, entry["probe_policy"], engine.native_identity, engine.control_key
        )
        action.perform()
        return target_probe_client.synchronize(engine, root)["ci_probe"]["closed"]


def stale_preview_checked(config, journal, root, event, identity):
    row = journal.connection.execute(
        "SELECT document FROM epics WHERE run_id=?", (root,)
    ).fetchone()
    import json

    doc = json.loads(row[0]) if row else {}
    records = [e for e in journal.events(root) if e["kind"] == "epic_target_preview_stale"]
    if not records:
        raise PolicyError("Refresh checkpoint lacks a target intent or stale-preview witness")
    value = records[-1]["data"]
    previous, observed = value.get("previous_hold", {}), value.get("observed_hold", {})
    if (
        set(value) != {"event", "identity", "previous_hold", "observed_hold"}
        or value["event"] != event
        or value["identity"] != identity
        or set(event)
        != {"action", "operation", "profile", "run_id", "hold_digest", "source_head", "target_head"}
        or event["action"] != "epic"
        or event["operation"] != "refresh-final-target"
        or event["profile"] != "epic-template"
        or event["run_id"] != root
        or contract.identity(previous) != event["hold_digest"]
        or previous.get("expected_target") != doc.get("epic_publication", {}).get("target_head")
        or previous.get("observed_target") != event["target_head"]
        or previous.get("source_head") != event["source_head"]
        or doc.get("integration_head") != event["source_head"]
        or doc.get("native_head") != event["source_head"]
        or doc.get("finalization_hold") != observed
        or observed.get("observed_target") == event["target_head"]
        or observed.get("expected_target") != previous["expected_target"]
        or observed.get("source_head") != event["source_head"]
        or doc.get("state") != "waiting_final_target_refresh"
        or not doc.get("paused")
        or doc.get("final_pr")
        or "target_revision" in doc
        or any(e["kind"] == "epic_target_prepared" for e in journal.events(root))
        or config.get("epic_origin", {}).get("root_id") != root
    ):
        raise PolicyError("Stale target preview checkpoint changed its exact read-only root scope")
    return value


def refused_hold_checked(config, journal, root, event, identity, key):
    from .broker import broker_unstarted

    action = target_client.Actions(config, journal, None, root, key)
    descriptor = action.descriptor()
    expected = contract.identity(
        {
            "run": root,
            "key": descriptor["key"],
            "operation": descriptor["operation"],
            "payload": descriptor["payload"],
        }
    )
    records = [e for e in journal.events(root) if e["kind"] == "epic_target_refused_hold"]
    if not records or not broker_unstarted(journal, root, descriptor["key"], expected):
        raise PolicyError("Target refusal hold needs positive original no-effect proof")
    value = records[-1]["data"]
    doc = target_probe_client.document(journal, root)
    refusal = [
        e
        for e in journal.events(root)
        if e["kind"] == "broker_not_started"
        and e["data"].get("key") == descriptor["key"]
        and e["data"].get("identity") == expected
    ]
    evidence = value.get("evidence", {})
    if (
        set(value) != {"event", "identity", "descriptor_digest", "evidence", "hold"}
        or value["event"] != event
        or value["identity"] != identity
        or event != target_authority.event(action.prepared["core"], action.policy)
        or value["descriptor_digest"] != contract.identity(descriptor)
        or not refusal
        or refusal[-1]["sequence"] >= records[-1]["sequence"]
        or refusal[-1]["data"].get("evidence") != evidence
        or evidence.get("historical_code_migration") is not False
        or doc.get("finalization_hold") != value["hold"]
        or value["hold"].get("required_action") != "review_new_target_policy"
        or value["hold"].get("observed_target") == action.prepared["core"]["target_head"]
        or value["hold"].get("source_head") != action.prepared["core"]["expected_head"]
        or doc.get("pending_target_action") != descriptor["key"]
        or not doc.get("paused")
        or doc.get("state") != "waiting_final_target_refresh"
        or "target_revision" in doc
    ):
        raise PolicyError("Target refusal hold changed its original effect/policy decision")
    contract.sha(evidence.get("files_digest"), 64)
    contract.sha(evidence.get("request_digest"), 64)
    return value


def control_stop_checked(config, journal, root, event, identity):
    from .shutdown import requested

    records = [e for e in journal.events(root) if e["kind"] == "epic_target_control_stop"]
    if not records:
        return False
    value = records[-1]["data"]
    doc = target_probe_client.document(journal, root)
    stop = requested(journal, root) or {}
    control = value.get("control", {})
    if (
        set(value) != {"event", "identity", "mode", "control"}
        or value["event"] != event
        or value["identity"] != identity
        or event.get("run_id") != root
        or event.get("profile") != "epic-template"
        or event.get("operation") != "refresh-final-target"
        or value["mode"] not in {"cancel", "drain"}
        or stop.get("mode") != value["mode"]
        or control.get("owner") != config["recovery_store"]["owner"]
        or not control.get("automation_id")
        or control["automation_id"] == control["owner"]
        or not doc.get("paused")
    ):
        raise PolicyError("Pre-target control stop changed its authenticated root scope")
    contract.sha(control.get("files_digest"), 64)
    return True


def authorize_preview(engine, root, event):
    """Use the same persisted preview during live authorization and recovery."""
    records = [e for e in engine.journal.events(root) if e["kind"] == "epic_target_prepared"]
    if records:
        _, original = target_state.original(engine.config, engine.journal, root, engine.control_key)
        expected = target_authority.event(original["prepared"]["core"], {"root_id": root})
    else:
        doc = engine.load(root)
        hold = doc.get("finalization_hold") or {}
        if not doc.get("paused") or doc.get("state") != "waiting_final_target_refresh":
            raise PolicyError("Target refresh needs its previously persisted held epic")
        expected = target_authority.event(
            {
                "hold_digest": contract.identity(hold),
                "expected_head": doc["integration_head"],
                "target_head": hold.get("observed_target"),
            },
            {"root_id": root},
        )
    if event != expected:
        raise PolicyError("Target refresh differs from its exact persisted preview")
    return records

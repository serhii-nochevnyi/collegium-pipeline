"""Per-repository admitted target policy with retained literal capability fallback."""

from . import epic_integration_contract as contract
from . import target_repo, target_repo_client, target_repo_probe_client, target_state
from .domain import PolicyError
from .store import CheckpointError
from .transport import RemoteError


class Registry:
    def __init__(self, legacy, event):
        self.legacy, self.event = legacy, event

    def for_engine(self, engine, root):
        ceiling = target_repo.policy_for_config(engine.config)
        records = [e for e in engine.journal.events(root) if e["kind"] == "epic_target_prepared"]
        if records:
            _, original = target_state.original(
                engine.config, engine.journal, root, engine.control_key
            )
            if original["schema_version"] != "epic-target-repo-prepared/v1":
                raise PolicyError("Repository target cannot replace a literal original witness")
            cap = original["capability"]
        else:
            cap = target_repo.create(engine, root, ceiling, engine.control_key)
        policy, probe = target_repo.literal_policies(cap, ceiling, engine.control_key)
        return {
            "policy": policy,
            "probe_policy": probe,
            "binding": cap["body"]["grant"]["helper_binding"],
        }

    def automatic(self, engine, root):
        """Narrow same-start continuation before the generic paused boundary."""
        doc = engine.load(root)
        if (
            self.event.get("operation") not in {"start", "start-jira", "resume"}
            or doc.get("state") != "waiting_final_target_refresh"
            or doc.get("finalization_hold", {}).get("code")
            not in {"final_target_changed", "final_target_unavailable"}
            or doc.get("target_revision")
            or doc.get("final_pr")
        ):
            return False
        from .shutdown import requested

        if requested(engine.journal, root):
            return False
        if not doc["paused"]:
            engine.pause(root, True)
            doc = engine.load(root)
        settled = engine.settle(root, doc)
        engine.save(root, doc)
        if settled["pending"]:
            return True  # Poll/account existing turns; no new work or abort.
        try:
            if not any(e["kind"] == "epic_target_prepared" for e in engine.journal.events(root)):
                # Retained holds enter here before engine.step on resume. Re-read
                # the target and the accepted source through the same fenced path
                # used by a fresh hold; never sign a stale unprepared observation.
                from .epic_final_pr import hold_changed_target

                held = hold_changed_target(
                    engine,
                    root,
                    engine.load(root),
                    engine.github_factory(root),
                    engine.load(root).get("native_head"),
                    clear_paused=True,
                )
                if held is None:
                    return True  # Restored admission target; normal integration can continue.
                observed = engine.load(root)
                if (
                    observed["finalization_hold"]["code"] != "final_target_changed"
                    or observed.get("integration_head") is None
                ):
                    return False
            action = target_repo_client.Actions.prepare(
                engine,
                root,
                engine.native_identity,
                self.event,
                engine.control_key,
            )
            result = action.perform()
            target_state.adopt(engine, root, result, continue_revalidation=True)
            return True
        except CheckpointError:
            raise
        except (PolicyError, RemoteError):
            doc = engine.load(root)
            doc.update(
                paused=True,
                reason="Target action requires reconciliation; original request retained",
            )
            doc["target_policy_hold"] = {
                "code": "target_action_requires_reconciliation",
                "required_action": "resume_or_review_target_policy",
                "policy_digest": contract.identity(
                    engine.config["epic_execution"]["target_policy"]
                ),
            }
            engine.save(root, doc)
            engine.journal.checkpoint({"kind": "tick", "run_id": root})
            return False

    def close(self, engine, root):
        entry = self.for_engine(engine, root)
        target_repo_probe_client.Actions.prepare(
            engine,
            root,
            entry["probe_policy"],
            engine.native_identity,
            engine.control_key,
            native_event=self.event,
        ).perform()
        from .target_probe_client import synchronize

        return synchronize(engine, root)["ci_probe"]["closed"]

    def preview(self, engine, root):
        entry = self.for_engine(engine, root)
        doc = engine.load(root)
        return {
            "run_id": root,
            "state": doc["state"],
            "mode": "disjoint_once",
            "policy_digest": contract.identity(entry["policy"]),
            "agent_started": False,
            "required_action": "resume",
        }

    def authorize(self, engine, root, event):
        raise PolicyError(
            "Repository target policy continues from its actual start or resume event"
        )

    def refresh(self, engine, root, event):
        return self.authorize(engine, root, event)


def for_config(config, legacy, event):
    if config.get("epic_execution", {}).get("target_policy") is None:
        return legacy
    target_repo.grant_checked(
        config["epic_execution"]["target_policy"], target_repo.policy_for_config(config)
    )
    return Registry(legacy, event)

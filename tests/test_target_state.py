"""One accepted target revision, immutable history and authenticated current base."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_target_client

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import target_revision, target_state
from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.epic_final_pr import hold_changed_target, publish
from collegium_pipeline.epic_integration import Actions, ProbeProjectionPending
from collegium_pipeline.epic_profile import publication_policy
from collegium_pipeline.recovery import Checkpoints, WriteAhead, restore_checkpoint
from collegium_pipeline.store import Journal


class TargetStateTests(unittest.TestCase):
    def setUp(self):
        self.f = test_target_client.TargetClientTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.engine, self.root, self.journal = self.f.engine, self.f.root, self.f.journal
        self.engine.control_key, self.engine.native_identity = self.f.rpc.key, self.f.identity
        doc = self.engine.load(self.root)
        task = Task(**json.loads(self.journal.get(self.root)["task"]))
        old_revision = {
            "head": doc["integration_head"],
            "base": doc["base"],
            "config_digest": config_digest(self.engine.config),
            "acceptance_digest": task.acceptance_digest,
        }
        doc.update(
            tokens=1234,
            validation={
                "verdict": "pass",
                "revision": old_revision,
                "session_id": "old-validation",
            },
            review={"verdict": "pass", "revision": old_revision, "session_id": "old-review"},
            integration_ci={"head": doc["integration_head"], "state": "green"},
            integration_ci_started_at=10,
        )
        self.engine.save(self.root, doc)
        self.old = copy.deepcopy(doc)
        self.writer = WriteAhead(
            self.engine.config,
            self.journal,
            self.f.f.f.directory,
            Checkpoints(self.engine.config, self.f.rpc, self.f.rpc.key),
            self.f.identity,
            profiles=self.f.f.registry,
        )
        self.journal.before_effect = self.writer.save
        self.refs = {
            self.f.policy["integration_branch"]: None,
            self.f.policy["final_branch"]: self.f.http.core["target_head"],
        }
        self.github = Mock()
        self.github.ref.side_effect = lambda name: self.refs[name]
        self.engine.github_factory = lambda root: self.github

    def probe(self):
        action = Actions(
            self.engine.config,
            self.journal,
            self.f.http,
            self.root,
            self.f.rpc.key,
            self.f.identity,
            artifacts=self.engine.artifacts,
        )
        core = action.core(
            {
                "kind": "probe",
                "operation": "ensure",
                "head": self.old["integration_head"],
                "target_head": self.old["epic_publication"]["target_head"],
            }
        )
        result = {
            "sha": self.old["integration_head"],
            "ref": self.f.policy["integration_branch"],
            "state": "open",
            "pr": {"number": 56, "node_id": "PR_56"},
        }
        key = "integration:" + core["action_id"]
        identity = contract.identity(
            {"run": self.root, "key": key, "operation": "epic_integration", "payload": core}
        )
        self.journal.record(self.root, "epic_integration_prepared", {"core": core})
        self.journal.record(
            self.root,
            "broker_intent",
            {"key": key, "identity": identity, "operation": "epic_integration"},
        )
        self.journal.record(
            self.root, "broker_done", {"key": key, "identity": identity, "result": result}
        )
        doc = self.engine.load(self.root)
        doc["ci_probe"] = {"core": core, **result}
        self.engine.save(self.root, doc)
        self.old = copy.deepcopy(doc)
        return action

    def release(self):
        action = self.f.prepare()
        result = {}

        def request(method, path, payload):
            if method == "GET":
                return {"observed": bool(result), **result}, {}
            core = payload["proof"]["body"]["core"]
            tree = "5" * 40
            result.update(
                sha=target_revision.commit_identity(core, self.f.policy, self.f.rpc.key, tree=tree),
                ref=self.f.policy["integration_branch"],
                receipt=target_revision.receipt(core, self.f.policy, self.f.rpc.key, tree=tree),
                already_observed=True,
                observed_target=core["target_head"],
                target_current=True,
            )
            return result, {}

        action.transport = Mock()
        action.transport.request.side_effect = request
        value = action.perform()
        self.refs[self.f.policy["integration_branch"]] = value["sha"]
        return value

    def test_adoption_preserves_acceptance_and_accounting_and_invalidates_current_quality_once(
        self,
    ):
        result = self.release()
        value = target_state.adopt(self.engine, self.root, result)
        self.assertEqual(value["state"], "waiting_integration_revalidation")
        self.assertTrue(value["paused"])
        for field in ("epic_publication", "graph", "nodes", "tokens", "integration_attempt"):
            self.assertEqual(value[field], self.old[field])
        self.assertIsNone(value["validation"])
        self.assertIsNone(value["review"])
        self.assertNotIn("integration_ci", value)
        self.assertNotIn("integration_ci_started_at", value)
        previous = value["target_revision"]["body"]["previous"]
        for field in (
            "base",
            "integration_head",
            "native_head",
            "validation",
            "review",
            "integration_ci",
        ):
            self.assertEqual(previous[field], self.old[field])
        policy = publication_policy(
            self.engine.config, self.root, value, journal=self.journal, control_key=self.f.rpc.key
        )
        self.assertEqual(policy["target_head"], self.f.http.core["target_head"])
        self.assertEqual(policy["head"], result["sha"])
        self.assertEqual(
            value["epic_publication"]["target_head"], self.old["epic_publication"]["target_head"]
        )
        with self.assertRaisesRegex(PolicyError, "authenticated adoption"):
            publication_policy(self.engine.config, self.root, value)
        current = self.engine.load(self.root)
        current.update(validation={"new": True}, review={"new": True}, tokens=1534)
        self.engine.save(self.root, current)
        repeated = target_state.adopt(self.engine, self.root, result)
        self.assertEqual(repeated["validation"], {"new": True})
        self.assertEqual(repeated["review"], {"new": True})
        self.assertEqual(repeated["tokens"], 1534)
        self.assertEqual(
            sum(e["kind"] == "epic_target_adopted" for e in self.journal.events(self.root)), 1
        )

    def test_release_ledger_not_raw_matching_metadata_or_forged_adoption_controls_the_base(self):
        self.f.prepare()
        before = self.engine.load(self.root)
        with self.assertRaisesRegex(PolicyError, "attempted and reconciled"):
            target_state.adopt(self.engine, self.root, {})
        self.assertEqual(self.engine.load(self.root), before)
        result = self.release()
        value = target_state.adopt(self.engine, self.root, result)
        changed = copy.deepcopy(value)
        changed["target_revision"]["body"]["result"]["sha"] = "f" * 40
        with self.assertRaisesRegex(PolicyError, "signature"):
            publication_policy(
                self.engine.config,
                self.root,
                changed,
                journal=self.journal,
                control_key=self.f.rpc.key,
            )
        changed = copy.deepcopy(value)
        changed["base"] = self.old["base"]
        with self.assertRaisesRegex(PolicyError, "accepted revision"):
            target_state.validated(
                self.engine.config, self.journal, self.root, changed, self.f.rpc.key
            )

    def test_new_target_after_release_keeps_receipt_and_requires_another_policy_not_second_revision(
        self,
    ):
        result = self.release()
        self.refs[self.f.policy["final_branch"]] = "e" * 40
        value = target_state.adopt(self.engine, self.root, result)
        self.assertEqual(value["state"], "waiting_final_target_refresh")
        self.assertEqual(value["finalization_hold"]["required_action"], "review_new_target_policy")
        self.assertEqual(
            value["finalization_hold"]["expected_target"], self.f.http.core["target_head"]
        )
        self.assertEqual(value["target_revision"]["body"]["result"], result)
        self.engine.pause(self.root, False)
        held = hold_changed_target(
            self.engine, self.root, self.engine.load(self.root), self.github, result["sha"]
        )
        self.assertEqual(held["finalization_hold"]["required_action"], "review_new_target_policy")

    def test_stop_after_release_retains_physical_revision_without_reopening_quality(self):
        result = self.release()
        self.journal.record(
            self.root, "manual_shutdown", {"mode": "cancel", "scope_root": self.root}
        )
        doc = self.engine.load(self.root)
        doc.update(state="cancelled", paused=True, reason="Cancelled by owner")
        doc["finalization_hold"]["required_action"] = None
        self.engine.save(self.root, doc)
        value = target_state.adopt(self.engine, self.root, result)
        self.assertEqual(value["state"], "cancelled")
        self.assertTrue(value["paused"])
        self.assertEqual(value["target_revision"]["body"]["previous"]["state"], "cancelled")
        self.assertEqual(value["integration_head"], result["sha"])

    def test_old_quality_cannot_publish_new_revision_and_tick_never_prepares_old_cache_or_children(
        self,
    ):
        action = self.probe()
        result = self.release()
        target_state.adopt(self.engine, self.root, result)
        self.engine.pause(self.root, False)
        doc = self.engine.load(self.root)
        doc.update(validation=self.old["validation"], review=self.old["review"])
        self.engine.save(self.root, doc)
        policy = publication_policy(
            self.engine.config, self.root, doc, journal=self.journal, control_key=self.f.rpc.key
        )
        with self.assertRaisesRegex(PolicyError, "current-profile combined evidence"):
            publish(self.engine, self.root, policy)
        doc = self.engine.load(self.root)
        doc.update(validation=None, review=None)
        self.engine.save(self.root, doc)
        action.synchronize = Mock(side_effect=lambda engine: engine.load(self.root))
        action.prepare_context = Mock(side_effect=AssertionError("old cache upload"))
        action.probe = Mock()
        self.engine.budget = Mock(return_value=(9234, 0))
        with (
            patch("collegium_pipeline.epic_integration.Actions", return_value=action),
            patch.object(self.engine, "integrate", return_value={"new-quality": True}) as combined,
        ):
            self.assertEqual(self.engine.step(self.root), {"new-quality": True})
        action.prepare_context.assert_not_called()
        self.assertEqual(combined.call_args.args[3:], (result["sha"], 9234))

    def test_original_probe_identity_accepts_verified_base_projection_and_holds_unknown_lag(self):
        action = self.probe()
        result = self.release()
        target_state.adopt(self.engine, self.root, result)
        pr = {
            "node_id": "PR_56",
            "number": 56,
            "state": "open",
            "draft": True,
            "merged": False,
            "head": {
                "sha": result["sha"],
                "ref": self.f.policy["integration_branch"],
                "repo": {"id": self.f.policy["repository_id"]},
            },
            "base": {
                "sha": self.old["epic_publication"]["target_head"],
                "ref": self.f.policy["final_branch"],
                "repo": {"id": self.f.policy["repository_id"]},
            },
            "body": "<!-- collegium-epic-ci:" + self.root + " -->\n\nservice",
        }
        reader = Mock()
        reader.read.side_effect = lambda path: copy.deepcopy(pr)
        reader.ref.side_effect = lambda name: self.refs[name]
        with patch("collegium_pipeline.native_broker.NativeGithubApp", return_value=reader):
            self.assertEqual(
                action.current_probe(self.engine, result["sha"])[1]["node_id"], "PR_56"
            )
            doc = self.engine.load(self.root)
            doc["ci_probe"]["state"] = "closed"
            self.engine.save(self.root, doc)
            with self.assertRaisesRegex(PolicyError, "identity or revision"):
                action.current_probe(self.engine, result["sha"], allow_closed=True)
            pr["state"] = "closed"
            self.assertEqual(
                action.current_probe(self.engine, result["sha"], allow_closed=True)[1]["node_id"],
                "PR_56",
            )
            doc["ci_probe"]["state"] = "open"
            self.engine.save(self.root, doc)
            pr["state"] = "open"
            pr["base"]["sha"] = "e" * 40
            with self.assertRaises(ProbeProjectionPending):
                action.current_probe(self.engine, result["sha"])

            pr["base"]["sha"] = self.f.http.core["target_head"]
            pr["node_id"] = "FOREIGN"
            with self.assertRaisesRegex(PolicyError, "identity or revision"):
                action.current_probe(self.engine, result["sha"])

    def test_old_merge_replay_cannot_restore_the_pre_revision_native_head(self):
        actions = Actions(
            self.engine.config,
            self.journal,
            self.f.http,
            self.root,
            self.f.rpc.key,
            self.f.identity,
            artifacts=self.engine.artifacts,
        )
        child = sorted(self.old["nodes"])[-1]
        core = actions.core({"kind": "merge", "child_key": child})
        key = "integration:" + core["action_id"]
        identity = contract.identity(
            {"run": self.root, "key": key, "operation": "epic_integration", "payload": core}
        )
        self.journal.record(self.root, "epic_integration_prepared", {"core": core})
        self.journal.record(
            self.root,
            "broker_done",
            {"key": key, "identity": identity, "result": self.old["nodes"][child]["native_merge"]},
        )
        result = self.release()
        target_state.adopt(self.engine, self.root, result)
        with patch.object(actions, "_proof", return_value={}):
            # Old role's proof is covered by its existing tests; exercise actual
            # ordered replay plus the authenticated new adoption ledger here.
            doc = actions.synchronize(self.engine)
        self.assertEqual(doc["native_head"], result["sha"])
        self.assertEqual(doc["base"], self.f.http.core["target_head"])
        self.assertEqual(doc["epic_publication"], self.old["epic_publication"])

    def test_combined_admission_uses_new_head_and_base_without_reusing_old_jobs(self):
        self.probe()
        result = self.release()
        target_state.adopt(self.engine, self.root, result)
        self.engine.pause(self.root, False)
        self.engine.capacity.activate = Mock()
        self.engine.capacity.acquire = Mock(return_value=True)
        doc = self.engine.load(self.root)
        old_key = self.engine.integration_key(self.old, self.old["integration_head"], "validating")
        with patch("collegium_pipeline.epics.NativeJobs") as jobs:
            jobs.return_value.step.return_value = None
            value = self.engine.integrate(self.root, doc, self.github, result["sha"], 1234)
        args = jobs.return_value.step.call_args.args
        self.assertNotEqual(args[1], old_key)
        self.assertEqual(args[2:5], ("validating", result["sha"], self.f.http.core["target_head"]))
        self.assertEqual(value["state"], "integrating_validating")

    def test_adopted_tick_checkpoint_cold_restores_same_revision_and_immutable_history(self):
        result = self.release()
        target_state.adopt(self.engine, self.root, result)
        checkpoint = self.writer.checkpoints.get()
        self.f.http.run.update(status="failed")
        self.f.http.run["attempts"][0]["status"] = "failed"
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            receipt = restore_checkpoint(
                self.engine.config,
                state,
                self.writer.checkpoints,
                self.f.http,
                Mock(),
                checkpoint_data=checkpoint,
                profiles=self.f.f.registry,
            )
            self.assertEqual(receipt["external_mutations"], 0)
            restored = Journal(state / "journal.sqlite3")
            try:
                doc = json.loads(
                    restored.connection.execute(
                        "SELECT document FROM epics WHERE run_id=?", (self.root,)
                    ).fetchone()[0]
                )
                accepted = target_state.validated(
                    self.engine.config, restored, self.root, doc, self.f.rpc.key
                )
                self.assertEqual(accepted["head"], result["sha"])
                self.assertEqual(accepted["previous"]["validation"], self.old["validation"])
                self.assertEqual(doc["epic_publication"], self.old["epic_publication"])
            finally:
                restored.close()

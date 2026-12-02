"""Same-native-start target continuation preserves original root and child work."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_target_repo_witness

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import (
    target_repo_authority,
    target_repo_client,
    target_repo_registry,
    target_revision,
)
from collegium_pipeline.epic_drive import _advance_target
from collegium_pipeline.recovery import Checkpoints, WriteAhead, restore_checkpoint
from collegium_pipeline.store import Journal


class RepositoryRegistryTests(unittest.TestCase):
    def test_native_drive_hook_adopts_once_and_reenters_combined_revalidation(self):
        fixture = test_target_repo_witness.RepositoryWitnessTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        f = fixture.f
        engine, root = f.engine, f.root
        engine.native_identity, engine.control_key = f.identity, f.rpc.key
        f.journal.before_effect = WriteAhead(
            engine.config,
            f.journal,
            f.f.f.directory,
            Checkpoints(engine.config, f.rpc, f.rpc.key),
            f.identity,
            profiles=f.f.registry,
        ).save
        legacy = object()
        registry = target_repo_registry.for_config(engine.config, legacy, fixture.event)
        engine.target_registry = registry
        before = copy.deepcopy(engine.load(root))
        before["target_policy_hold"] = {"code": "target_action_requires_reconciliation"}
        engine.save(root, before)
        original_launches = f.journal.connection.execute(
            "SELECT COUNT(*) FROM events WHERE kind='launched'"
        ).fetchone()[0]
        external, writes = {}, []
        github = Mock()
        github.ref.side_effect = lambda name: (
            external.get("sha", before["integration_head"])
            if name == engine.config["base_branch"]
            else fixture.prepared["core"]["target_head"]
        )
        engine.github_factory = lambda root: github

        class Transport:
            def __init__(self, config, *args):
                self.config = {
                    k: v
                    for k, v in config.items()
                    if k not in {"epic_origin", "epic_delivery", "pr_draft"}
                }

            def scope(self):
                return {"kind": "github_app"}

            def request(self, method, path, payload):
                auth, policy, _ = target_repo_authority.checked(payload, fixture.ceiling, f.rpc.key)
                target_repo_authority.owner_checked(payload, fixture.ceiling, f.rpc.key, f.http)
                if method == "GET":
                    return {"observed": bool(external), **external}, {}
                if (method, auth["purpose"]) != ("TARGET_REPO_REVISION", "write"):
                    raise AssertionError("Only the original target may write")
                writes.append(contract.identity(payload))
                core = payload["request"]["proof"]["body"]["core"]
                external.update(
                    sha=target_revision.commit_identity(core, policy, f.rpc.key, tree="5" * 40),
                    ref=policy["integration_branch"],
                    receipt=target_revision.receipt(core, policy, f.rpc.key, tree="5" * 40),
                    observed_target=core["target_head"],
                    target_current=True,
                    already_observed=True,
                )
                return external, {}

        with patch.object(target_repo_client, "Transport", Transport):
            self.assertTrue(_advance_target(engine, root))
            self.assertFalse(_advance_target(engine, root))
        after = engine.load(root)
        self.assertEqual(after["state"], "waiting_integration_revalidation")
        self.assertFalse(after["paused"])
        self.assertEqual(after["integration_head"], external["sha"])
        self.assertEqual(after["base"], fixture.prepared["core"]["target_head"])
        for field in ("graph", "nodes", "epic_publication"):
            self.assertEqual(after[field], before[field])
        self.assertEqual(
            f.journal.connection.execute(
                "SELECT COUNT(*) FROM events WHERE kind='launched'"
            ).fetchone()[0],
            original_launches,
        )
        self.assertEqual(len(writes), 1)
        self.assertNotIn("target_policy_hold", after)
        # The independent checkpoint is already unpaused. An executor loss at
        # precisely this boundary cannot strand the same start after adoption.
        store = Checkpoints(engine.config, f.rpc, f.rpc.key)
        checkpoint = store.get()
        f.http.run["status"] = "failed"
        f.http.run["attempts"][0]["status"] = "failed"
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            restored_result = restore_checkpoint(
                engine.config,
                state,
                store,
                f.http,
                Mock(),
                checkpoint_data=checkpoint,
                profiles=f.f.registry,
            )
            self.assertEqual(restored_result["external_mutations"], 0)
            restored = Journal(state / "journal.sqlite3")
            try:
                current = json.loads(
                    restored.connection.execute(
                        "SELECT document FROM epics WHERE run_id=?",
                        (root,),
                    ).fetchone()[0]
                )
                self.assertEqual(current["state"], "waiting_integration_revalidation")
                self.assertFalse(current["paused"])
                self.assertNotIn("target_policy_hold", current)
            finally:
                restored.close()
        engine.pause(root, True)
        self.assertFalse(_advance_target(engine, root))
        self.assertTrue(engine.load(root)["paused"])
        entry = registry.for_engine(engine, root)
        self.assertEqual(entry["probe_policy"]["probe"], before["ci_probe"]["pr"])
        old = copy.deepcopy(engine.config)
        old["epic_execution"].pop("target_policy")
        self.assertIs(target_repo_registry.for_config(old, legacy, fixture.event), legacy)

"""A normal target advance before first combined validation retains its source."""

import copy
import unittest
from unittest.mock import Mock, patch

import test_target_client
import test_target_repo_witness

from collegium_pipeline import target_prepare, target_repo_client, target_repo_registry
from collegium_pipeline.epic_drive import _advance_target


class HeldCandidateTests(unittest.TestCase):
    def setUp(self):
        fixture = test_target_client.TargetClientTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        self.engine, self.root = fixture.engine, fixture.root
        self.engine.control_key = fixture.rpc.key
        self.github = Mock()
        self.github.ref.side_effect = lambda name: (
            "3" * 40 if name == self.engine.config["base_branch"] else "f" * 40
        )

    def test_real_integrate_hold_can_prepare_original_settled_candidate_without_quality(self):
        doc = self.engine.load(self.root)
        doc.update(integration_head=None, state="queued", paused=False)
        doc.pop("finalization_hold")
        self.engine.save(self.root, doc)
        before = copy.deepcopy(doc)
        result = self.engine.integrate(self.root, doc, self.github, "3" * 40, 0)
        self.assertEqual(result["state"], "waiting_final_target_refresh")
        self.assertEqual(result["integration_head"], "3" * 40)
        for field in ("validation", "review", "nodes", "tokens", "epic_publication"):
            self.assertEqual(result[field], before[field])
        prepared = target_prepare.prepare(
            self.engine, self.root, self.f.policy, intent_timestamp=1000
        )
        self.assertEqual(prepared["core"]["expected_head"], "3" * 40)
        self.assertEqual(prepared["core"]["target_head"], "f" * 40)
        self.assertEqual(prepared["settlement"]["active_jobs"], [])
        self.engine.integrate(self.root, self.engine.load(self.root), self.github, "3" * 40, 0)
        self.assertEqual(
            len(
                [
                    e
                    for e in self.f.journal.events(self.root)
                    if e["kind"] == "epic_target_candidate_pinned"
                ]
            ),
            1,
        )

    def test_incomplete_child_does_not_pin_a_candidate_or_claim_quality(self):
        doc = self.engine.load(self.root)
        doc.update(integration_head=None, state="queued", paused=False)
        next(iter(doc["nodes"].values()))["state"] = "validating"
        self.engine.save(self.root, doc)
        result = self.engine.integrate(self.root, doc, self.github, "3" * 40, 0)
        self.assertIsNone(result["integration_head"])
        self.assertIsNone(result["validation"])
        self.assertIsNone(result["review"])

    def retained(self):
        fixture = test_target_repo_witness.RepositoryWitnessTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        f = fixture.f
        engine, root = f.engine, f.root
        engine.control_key, engine.native_identity = f.rpc.key, f.identity
        engine.github_factory = lambda root: self.github
        self.github.ref.side_effect = lambda name: (
            "3" * 40 if name == engine.config["base_branch"] else "f" * 40
        )
        doc = engine.load(root)
        doc["integration_head"] = None
        engine.save(root, doc)
        engine.pause(root, False)
        engine.target_registry = target_repo_registry.for_config(
            engine.config, object(), fixture.event
        )
        return engine, root

    def test_retained_hold_reaches_real_preparation_before_any_helper_effect(self):
        engine, root = self.retained()
        before = engine.journal.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0]

        class BeforeEffect(Exception):
            pass

        with patch.object(
            target_repo_client.Actions, "perform", side_effect=BeforeEffect
        ) as effect:
            with self.assertRaises(BeforeEffect):
                _advance_target(engine, root)
        effect.assert_called_once()
        after = engine.load(root)
        self.assertEqual(after["integration_head"], "3" * 40)
        self.assertIsNone(after["validation"])
        self.assertIsNone(after["review"])
        self.assertEqual(
            engine.journal.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0], before
        )
        self.assertEqual(
            len([e for e in engine.journal.events(root) if e["kind"] == "epic_target_prepared"]), 1
        )

    def test_returned_admission_target_clears_old_hold_without_preparing(self):
        engine, root = self.retained()
        original = engine.load(root)["epic_publication"]["target_head"]
        self.github.ref.side_effect = lambda name: (
            "3" * 40 if name == engine.config["base_branch"] else original
        )
        with patch.object(target_repo_client.Actions, "prepare") as prepare:
            self.assertTrue(_advance_target(engine, root))
        prepare.assert_not_called()
        after = engine.load(root)
        self.assertFalse(after["paused"])
        self.assertEqual(after["state"], "queued")
        self.assertNotIn("finalization_hold", after)

    def test_unavailable_target_can_be_reobserved_before_first_preparation(self):
        engine, root = self.retained()
        self.github.ref.side_effect = lambda name: (
            "3" * 40 if name == engine.config["base_branch"] else None
        )
        with patch.object(target_repo_client.Actions, "prepare") as prepare:
            self.assertFalse(_advance_target(engine, root))
        prepare.assert_not_called()
        self.assertEqual(engine.load(root)["finalization_hold"]["code"], "final_target_unavailable")
        engine.pause(root, False)
        self.github.ref.side_effect = lambda name: (
            "3" * 40 if name == engine.config["base_branch"] else "f" * 40
        )

        class BeforeEffect(Exception):
            pass

        with patch.object(target_repo_client.Actions, "perform", side_effect=BeforeEffect):
            with self.assertRaises(BeforeEffect):
                _advance_target(engine, root)
        self.assertEqual(engine.load(root)["integration_head"], "3" * 40)

    def test_repeated_observation_cannot_replace_the_original_held_source(self):
        engine, root = self.retained()
        doc = engine.load(root)
        doc["finalization_hold"]["source_head"] = "7" * 40
        engine.save(root, doc)
        with patch.object(target_repo_client.Actions, "prepare") as prepare:
            for _ in range(2):
                engine.pause(root, False)
                self.assertFalse(_advance_target(engine, root))
                self.assertEqual(engine.load(root)["finalization_hold"]["source_head"], "7" * 40)
                self.assertIsNone(engine.load(root)["integration_head"])
        prepare.assert_not_called()

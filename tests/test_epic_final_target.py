import base64
import contextlib
import copy
import io
import json
import sqlite3
import unittest
from unittest.mock import Mock, patch

import test_epic_profile
import test_template_catalog

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_drive import snapshot
from collegium_pipeline.epic_final_pr import hold_changed_target, publish
from collegium_pipeline.epic_profile import publication_policy
from collegium_pipeline.operator import summarize


class FinalTargetTests(unittest.TestCase):
    def setUp(self):
        self.f = test_epic_profile.EpicProfileTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.config = {**self.f.config, "execution_enabled": True, "broker_enabled": True}
        self.f.f.config = self.config
        self.engine = self.f.f.new_engine()
        self.root = self.engine.admit(self.f.graph)["run_id"]
        self.github = self.f.f.repo(self.root)
        self.head = self.f.f.base

    def test_changed_target_pauses_before_quality_and_preserves_original_intents(self):
        engine, root = self.engine, self.root
        before = copy.deepcopy(engine.load(root))
        engine.capacity.activate(root, root)
        self.assertTrue(engine.capacity.acquire(root, epic_owner=root))
        engine.journal.record(
            root,
            "broker_intent",
            {"key": "original-final-pr", "identity": "a" * 64, "operation": "pr"},
        )
        self.github.refs["main"] = "f" * 40
        result = engine.integrate(root, engine.load(root), self.github, self.head, 0)
        self.assertEqual(result["state"], "waiting_final_target_refresh")
        self.assertTrue(result["paused"])
        for field in ("graph", "epic_publication", "nodes", "validation", "review", "tokens"):
            self.assertEqual(result[field], before[field])
        self.assertEqual(self.f.f.http.created, 0)
        self.assertEqual(self.f.f.shared.writes, [])
        self.assertTrue(engine.capacity.unresolved(root))
        self.assertEqual(engine.capacity.get(root)["state"], "active")
        hold = result["finalization_hold"]
        self.assertEqual(hold["expected_target"], self.head)
        self.assertEqual(hold["observed_target"], "f" * 40)
        self.assertEqual(hold["required_action"], "review_target_revision")
        self.assertEqual(snapshot(engine, root)["finalization_hold"], hold)
        self.assertEqual(summarize({"result": result})["finalization_hold"]["code"], hold["code"])
        engine.pause(root, False)
        repeated = engine.integrate(root, engine.load(root), self.github, self.head, 0)
        self.assertEqual(repeated["finalization_hold"], hold)
        self.assertTrue(repeated["paused"])
        self.assertEqual(
            len([e for e in engine.journal.events(root) if e["kind"] == "epic_finalization_hold"]),
            1,
        )
        self.assertEqual(self.f.f.http.created, 0)

    def test_unchanged_target_does_not_change_admission_or_claims(self):
        before = copy.deepcopy(self.engine.load(self.root))
        claim = self.engine.capacity.get(self.root)
        self.assertIsNone(
            hold_changed_target(self.engine, self.root, before, self.github, self.head)
        )
        self.assertEqual(self.engine.load(self.root), before)
        self.assertEqual(self.engine.capacity.get(self.root), claim)

    def test_target_race_during_publication_returns_explicit_hold_without_repair(self):
        doc = self.engine.load(self.root)
        doc.update(
            base=self.head,
            integration_head=self.head,
            validation={"verdict": "pass", "session_id": "validation"},
            review={"verdict": "pass", "session_id": "review"},
        )
        for node in doc["nodes"].values():
            node.update(state="merged", merged={"head": self.head})
        self.engine.save(self.root, doc)

        def target_moves(*_):
            self.github.refs["main"] = "f" * 40
            raise PolicyError("Final PR target base drifted")

        with patch("collegium_pipeline.epic_final_pr._publish", side_effect=target_moves):
            result = self.engine.integrate(self.root, doc, self.github, self.head, 0)
        self.assertEqual(result["state"], "waiting_final_target_refresh")
        self.assertTrue(result["paused"])
        self.assertEqual(result["validation"], doc["validation"])
        self.assertEqual(result["review"], doc["review"])
        self.assertEqual(self.f.f.http.created, 0)
        self.assertEqual(self.f.f.shared.writes, [])

    def test_restored_original_target_clears_stale_action_on_explicit_resume(self):
        self.github.refs.pop("main")
        first = self.engine.integrate(
            self.root, self.engine.load(self.root), self.github, self.head, 0
        )
        self.assertEqual(first["finalization_hold"]["required_action"], "check_target_access")
        self.github.refs["main"] = self.head
        self.engine.pause(self.root, False)
        resumed = self.engine.integrate(
            self.root, self.engine.load(self.root), self.github, self.head, 0
        )
        self.assertEqual(resumed["state"], "integrating_validating")
        self.assertNotIn("finalization_hold", resumed)
        self.assertNotIn("reason", resumed)
        kinds = [e["kind"] for e in self.engine.journal.events(self.root)]
        self.assertIn("epic_finalization_hold", kinds)
        self.assertIn("epic_finalization_hold_cleared", kinds)

    def test_manual_publication_uses_same_hold_and_cancel_supersedes_its_action(self):
        doc = self.engine.load(self.root)
        doc["integration_head"] = self.head
        for node in doc["nodes"].values():
            node.update(state="merged", merged={"head": self.head})
        self.engine.save(self.root, doc)
        self.github.refs["main"] = "f" * 40
        result = publish(self.engine, self.root, publication_policy(self.config, self.root, doc))
        self.assertEqual(result["state"], "waiting_final_target_refresh")
        self.assertEqual(self.f.f.http.created, 0)
        from collegium_pipeline.shutdown import run

        run(
            self.engine.journal,
            self.config,
            self.f.f.http,
            self.f.f.directory,
            self.root,
            "cancel",
            engine=self.engine,
        )
        cancelled = self.engine.load(self.root)
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertNotIn("required_action", cancelled["finalization_hold"])
        self.assertEqual(cancelled["finalization_hold"]["superseded_by"], "cancel")
        self.assertNotIn("reason", cancelled)

    def test_failed_publication_with_unchanged_target_never_persists_ready(self):
        doc = self.engine.load(self.root)
        doc.update(
            base=self.head,
            integration_head=self.head,
            validation={"verdict": "pass", "session_id": "validation"},
            review={"verdict": "pass", "session_id": "review"},
        )
        for node in doc["nodes"].values():
            node.update(state="merged", merged={"head": self.head})
        self.engine.save(self.root, doc)
        with (
            patch(
                "collegium_pipeline.epic_final_pr._publish",
                side_effect=PolicyError("Integrated source ref changed before final publication"),
            ),
            self.assertRaises(PolicyError),
        ):
            self.engine.integrate(self.root, doc, self.github, self.head, 0)
        result = self.engine.load(self.root)
        self.assertEqual(result["state"], "publishing_final_pr")
        self.assertIsNone(result.get("final_pr"))


class FinalTargetCloudTests(unittest.TestCase):
    def test_manual_final_hold_is_in_independent_checkpoint_before_return(self):
        from collegium_pipeline.epic_cloud import dispatch
        from collegium_pipeline.recovery import Checkpoints

        f = test_template_catalog.TemplateCatalogTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        root = f.call("prepare")["run_id"]
        checkpoints = Checkpoints(
            f.catalog.recovery_profile(), f.f.gateway, f.env["PIPELINE_CONTROL_KEY"]
        )
        before, _ = checkpoints.get()
        event = {
            "action": "epic",
            "operation": "final-pr",
            "profile": "epic-template",
            "run_id": root,
        }
        f.f.gateway.event = event

        def held(engine, run, _policy):
            github = Mock()
            github.ref.return_value = "f" * 40
            return hold_changed_target(engine, run, engine.load(run), github, "e" * 40)

        with (
            patch("collegium_pipeline.epic_final_pr.publish", side_effect=held),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = dispatch(
                event,
                f.state,
                f.parent,
                f.env,
                f.f.gateway,
                f.hooks,
                profiles=f.profiles,
                template_catalog=f.catalog,
            )
        self.assertEqual(code, 2)
        after, value = checkpoints.get()
        self.assertNotEqual(after, before)
        snapshot_path = f.state / "downloaded-final-hold.sqlite3"
        snapshot_path.write_bytes(base64.b64decode(value["journal"], validate=True))
        with contextlib.closing(sqlite3.connect(snapshot_path)) as db:
            doc = json.loads(
                db.execute("SELECT document FROM epics WHERE run_id=?", (root,)).fetchone()[0]
            )
        self.assertEqual(doc["state"], "waiting_final_target_refresh")
        self.assertTrue(doc["paused"])
        self.assertEqual(doc["finalization_hold"]["observed_target"], "f" * 40)
        self.assertNotEqual(doc["epic_publication"]["target_head"], "f" * 40)

"""Basic late sibling model/target/CI behavior; no live platform/model runs."""

import copy
import unittest
from unittest.mock import Mock, patch

import test_namespace_publication

from collegium_pipeline.domain import PolicyError


class NamespaceRevisionTests(unittest.TestCase):
    def setUp(self):
        self.f = test_namespace_publication.NamespacePublicationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def advance_sibling(self):
        f = self.f
        path = f.git.work / "tests/sibling.py"
        path.parent.mkdir(exist_ok=True)
        self.sibling_number = getattr(self, "sibling_number", 1) + 1
        path.write_text("value = " + str(self.sibling_number) + "\n")
        f.git.git("add", ".")
        f.git.git("commit", "-m", "accepted sibling integration fixture")
        target = f.git.git("rev-parse", "HEAD")
        f.git.git("push", "origin", target + ":refs/heads/" + f.engine.config["base_branch"])
        parent = f.engine.load(f.root)
        parent["native_head"] = target
        f.engine.save(f.root, parent)
        return target

    def test_slow_child_continues_old_model_revision_and_pr_ci_observes_new_target(self):
        f = self.f
        head = f.candidate()
        target = self.advance_sibling()
        f.doc.update(head=head, state="implementing", started_at=f.driver.clock())
        f.driver._save(f.child, f.doc)
        f.driver.expected_base = target
        with patch.object(f.driver, "_worker", return_value=None) as worker:
            result = f.driver._step(f.child)
        self.assertEqual(result["state"], "implementing")
        self.assertEqual(result["action"], "waiting_worker")
        self.assertEqual(result["base"], f.git.seed)
        self.assertEqual(worker.call_count, 1)
        f.doc.update(state="opening_pr")
        f.driver._save(f.child, f.doc)
        published = f.broker.open_pr(f.child, f.branch, head, f.git.seed, "Slow child")
        f.doc.update(pr=published, state="waiting_ci")
        f.driver._save(f.child, f.doc)
        observation = f.driver.graph_base_observation(f.child, f.doc, f.prs[1], f.git.seed)
        self.assertTrue(observation["provisional_child_ci"])
        self.assertEqual(observation["sha"], f.git.seed)
        self.assertEqual(observation["pr_snapshot_sha"], target)
        self.assertEqual(f.driver._load(f.child)["base"], f.git.seed)
        bad = copy.deepcopy(f.prs[1])
        bad["node_id"] = "foreign"
        with self.assertRaises(PolicyError):
            f.driver.graph_base_observation(f.child, f.doc, bad, f.git.seed)

    def test_ready_child_cannot_merge_on_old_model_base_or_stale_quality(self):
        f = self.f
        head = f.candidate()
        target = self.advance_sibling()
        f.doc.update(head=head, state="ready_for_acceptance", ci_green=True)
        f.driver._save(f.child, f.doc)
        with self.assertRaisesRegex(PolicyError, "fresh validation and review"):
            f.f.actions.merge(next(iter(f.engine.load(f.root)["nodes"])))
        # Even a manually altered base cannot make the old worker evidence current.
        f.doc["base"] = target
        f.doc["validation"] = {"revision": {"head": head, "base": f.git.seed}}
        f.doc["review"] = {"revision": {"head": head, "base": f.git.seed}}
        f.driver._save(f.child, f.doc)
        with self.assertRaisesRegex(PolicyError, "fresh validation and review"):
            f.f.actions.merge(next(iter(f.engine.load(f.root)["nodes"])))
        with self.assertRaisesRegex(PolicyError, "canonical native refresh"):
            f.client.model_base(f.doc, target)

    def test_accepted_refresh_selects_new_model_base_and_invalidates_old_quality(self):
        from collegium_pipeline.domain import digest

        f = self.f
        head = f.candidate()
        target = self.advance_sibling()
        f.doc.update(head=head, state="opening_pr")
        f.driver._save(f.child, f.doc)
        pr = f.broker.open_pr(f.child, f.branch, head, f.git.seed, "Refresh child")
        f.doc.update(
            head=head,
            pr=pr,
            state="ready_for_acceptance",
            ci_green=True,
            validation={"revision": {"head": head, "base": f.git.seed}},
            review={"revision": {"head": head, "base": f.git.seed}},
        )
        f.driver._save(f.child, f.doc)
        key = next(iter(f.engine.load(f.root)["nodes"]))
        action = {
            "kind": "refresh",
            "head": head,
            "old_base": f.git.seed,
            "integration_head": target,
            "target_head": f.git.seed,
            "child_key": key,
            "pr": pr,
            "dependencies": {},
            "quality": {k: f.doc[k] for k in ("validation", "review")},
        }
        core = f.f.actions.core(action)
        # Model the accepted integration adapter boundary using a real Git merge;
        # helper receipt authentication/quality enforcement has its own tests.
        f.git.git("fetch", "origin")
        f.git.git("checkout", "-B", "refresh-fixture", "origin/" + f.branch)
        f.git.git("merge", "--no-ff", "-m", "accepted refresh fixture", target)
        fresh_head = f.git.git("rev-parse", "HEAD")
        f.git.git("push", "origin", fresh_head + ":refs/heads/" + f.branch)
        result = {"sha": fresh_head, "ref": f.branch}
        f.engine.journal.record(f.root, "epic_integration_prepared", {"core": core})
        f.engine.journal.record(
            f.root,
            "broker_done",
            {
                "key": "integration:" + core["action_id"],
                "identity": digest(
                    {
                        "run": f.root,
                        "key": "integration:" + core["action_id"],
                        "operation": "epic_integration",
                        "payload": core,
                    }
                ),
                "result": result,
            },
        )
        f.f.actions._apply_refresh(f.engine, core, result)
        refreshed = f.driver._load(f.child)
        self.assertEqual(refreshed["state"], "validating")
        self.assertIsNone(refreshed["validation"])
        self.assertIsNone(refreshed["review"])
        self.assertFalse(refreshed["ci_green"])
        self.assertEqual(f.client.model_base(refreshed, target), target)
        f.prs[1]["head"]["sha"] = fresh_head
        # A provider may retain the PR's original target snapshot after refresh.
        f.prs[1]["base"]["sha"] = f.git.seed
        observed = f.driver.graph_base_observation(f.child, refreshed, f.prs[1], target)
        self.assertEqual(observed["sha"], target)
        with self.assertRaisesRegex(PolicyError, "accepted current child"):
            f.f.actions.merge(key)

    def test_ci_base_projection_can_advance_or_lag_only_on_owned_graph_history(self):
        from collegium_pipeline.domain import digest

        f = self.f
        head = f.candidate()
        f.doc.update(head=head, state="opening_pr")
        f.driver._save(f.child, f.doc)
        pr = f.broker.open_pr(f.child, f.branch, head, f.git.seed, "Projection child")
        f.doc.update(pr=pr, state="waiting_ci")
        f.driver._save(f.child, f.doc)
        # Equal SHAs must still validate refs and original publication provenance.
        wrong_ref = copy.deepcopy(f.prs[1])
        wrong_ref["base"]["ref"] = "foreign-target"
        with self.assertRaises(PolicyError):
            f.driver.graph_base_observation(f.child, f.doc, wrong_ref, f.git.seed)
        first = self.advance_sibling()
        original = copy.deepcopy(f.prs[1])
        current = copy.deepcopy(original)
        current["base"]["sha"] = first
        reader = f.client.read
        projections = iter([original, current])
        with (
            patch.object(
                f.client,
                "read",
                side_effect=lambda path="": (
                    next(projections) if path == "/pulls/1" else reader(path)
                ),
            ),
            patch.object(f.client, "pages", return_value=[]),
        ):
            observed, _, _ = f.client.pr_evidence(1)
        self.assertEqual(observed["base"]["sha"], first)
        self.assertEqual(
            f.driver.graph_base_observation(f.child, f.doc, observed, f.git.seed)[
                "live_target_sha"
            ],
            first,
        )
        # Preserve a previously accepted B head when a newer sibling becomes live.
        core = f.f.actions.core(
            {
                "kind": "merge",
                "expected_head": f.git.seed,
                "target_head": f.git.seed,
                "child_key": list(f.engine.load(f.root)["nodes"])[1],
                "head": first,
                "pr": {},
                "quality": {},
                "dependencies": {},
            }
        )
        f.engine.journal.record(f.root, "epic_integration_prepared", {"core": core})
        f.engine.journal.record(
            f.root,
            "broker_done",
            {
                "key": "integration:" + core["action_id"],
                "identity": digest(
                    {
                        "run": f.root,
                        "key": "integration:" + core["action_id"],
                        "operation": "epic_integration",
                        "payload": core,
                    }
                ),
                "result": {"sha": first, "ref": f.engine.config["base_branch"]},
            },
        )
        second = self.advance_sibling()
        f.prs[1]["base"]["sha"] = first
        receipt = f.driver.graph_base_observation(f.child, f.doc, f.prs[1], f.git.seed)
        self.assertEqual(receipt["pr_snapshot_sha"], first)
        self.assertEqual(receipt["live_target_sha"], second)
        f.prs[1]["base"]["sha"] = "f" * 40
        with self.assertRaises(PolicyError):
            f.driver.graph_base_observation(f.child, f.doc, f.prs[1], f.git.seed)

    def test_dispatcher_integrates_ready_b_while_unrelated_a_is_active(self):
        f = self.f
        parent = f.engine.load(f.root)
        keys = list(parent["nodes"])
        a, b = [parent["nodes"][key]["run_id"] for key in keys[:2]]
        f.doc.update(state="implementing", started_at=f.driver.clock())
        f.driver._save(a, f.doc)
        f.engine.capacity.activate(a, f.root)
        self.assertTrue(f.engine.capacity.acquire(a, epic_owner=f.root))
        # A has a canonical worker with a real pending journal dispatch handle;
        # the test does not start a model or modify production state.
        worker = f.f.f.f.worker(f.engine.config, a, parent["graph"]["tickets"][0]["task"])
        f.engine.journal.begin_dispatch(worker, 0, {"model": "fixture", "effort": "high"})
        other = {**f.doc, "state": "ready_for_acceptance", "ci_green": True}
        f.driver._save(b, other)
        native = Mock()
        native.synchronize.side_effect = lambda _: f.engine.load(f.root)
        native.merge.return_value = {"sha": f.git.seed, "ref": f.engine.config["base_branch"]}
        f.engine.control_key, f.engine.native_identity = f.f.f.store.key, f.gateway.identity
        # Dispatcher uses its ordinary fixture readers for this selection test.
        f.engine.github_factory = lambda _: Mock(ref=lambda branch: f.git.seed)
        with patch("collegium_pipeline.epic_integration.Actions", return_value=native):
            result = f.engine.step(f.root)
        native.merge.assert_called_once_with(keys[1])
        native.refresh.assert_not_called()
        self.assertEqual(f.driver._load(a)["state"], "implementing")
        self.assertEqual(result["nodes"][keys[1]]["native_merge"]["sha"], f.git.seed)


if __name__ == "__main__":
    unittest.main()

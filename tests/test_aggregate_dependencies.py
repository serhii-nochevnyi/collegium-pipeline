"""Dependency proofs come from accepted merges and actual Git ancestry."""

import unittest

import test_aggregate_refresh as refresh_fx

from collegium_pipeline.native_broker import NativeGithubApp


class DependencyTests(unittest.TestCase):
    fixture = refresh_fx.RefreshTests.fixture
    permit = refresh_fx.RefreshTests.permit
    setup_flow = refresh_fx.RefreshTests.setup_flow
    scenario = refresh_fx.RefreshTests.scenario
    finish = refresh_fx.RefreshTests.finish
    settle = refresh_fx.RefreshTests.settle
    accepted = refresh_fx.RefreshTests.accepted
    publish = refresh_fx.RefreshTests.publish

    def proofs(self, candidates, base):
        doc = self.engine.load(self.case.root)
        for node, run, driver, _ in candidates:
            proof = self.engine.merged(run, driver._load(run), base)
            self.assertIsNotNone(proof)
            self.assertEqual(proof["observed_base"], base)
            doc["nodes"][node["key"]].update(state="merged", merged=proof)
        self.engine.save(self.case.root, doc)

    def test_dependent_child_uses_verified_prerequisites_and_their_current_base(self):
        self.scenario(bootstrap=True, write_slots=4, write_capacity=24, token_capacity=400)
        self.settle(self.case.root)
        self.engine.github_factory = lambda run: NativeGithubApp(
            self.engine.config, self.case.f.gateway, self.case.journal, run
        )
        first = self.publish(0)
        # A ready PR is not an integrated dependency.
        self.assertIsNone(self.engine.merged(first[1], first[3], self.git.seed))
        a = self.finish(lambda: self.integration.merge(first[0]["key"]))
        self.settle(self.case.root)
        self.integration.synchronize(self.engine)
        self.proofs([first], a["sha"])
        self.assertFalse(self.engine.load(self.case.root)["nodes"]["B"]["merged"])
        self.assertEqual(self.engine.load(self.case.root)["nodes"]["C"]["state"], "queued")
        second = self.publish(1, base=a["sha"])
        self.assertIsNone(self.engine.merged(second[1], second[3], a["sha"]))
        b = self.finish(lambda: self.integration.merge(second[0]["key"]))
        self.settle(self.case.root)
        self.integration.synchronize(self.engine)
        self.proofs([first, second], b["sha"])
        third = self.publish(2, base=b["sha"])
        self.assertEqual(third[3]["base"], b["sha"])
        self.assertIsNone(self.engine.merged(third[1], third[3], b["sha"]))
        c = self.finish(lambda: self.integration.merge(third[0]["key"]))
        self.settle(self.case.root)
        self.integration.synchronize(self.engine)
        self.proofs([first, second, third], c["sha"])
        prepared = [
            e["data"]["core"]
            for e in self.case.journal.events(self.case.root)
            if e["kind"] == "epic_integration_prepared"
            and e["data"]["core"]["action"].get("child_key") == third[0]["key"]
        ]
        self.assertEqual(len(prepared), 1)
        self.assertEqual(prepared[0]["action"]["dependencies"], {"A": a["sha"], "B": b["sha"]})
        effects = len(self.case.f.gateway.effects)
        before = self.case.journal.events(self.case.root)
        self.case.journal.aggregate_native_controller = None
        self.assertEqual(self.integration.merge(third[0]["key"]), c)
        self.assertEqual(self.case.journal.events(self.case.root), before)
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        self.case.journal.aggregate_native_controller = self.context
        commit = self.git.read("/repos/owner/repo/git/commits/" + c["sha"])
        self.assertEqual([p["sha"] for p in commit["parents"]], [b["sha"], third[3]["head"]])
        self.assertTrue(
            all(n["merged"] for n in self.engine.load(self.case.root)["nodes"].values())
        )
        self.assertEqual(len(self.prs), 3)
        self.assertEqual(
            self.git.git("ls-remote", "origin", "refs/heads/main").split()[0], self.git.seed
        )

"""Sibling candidates retain their bytes while the integration base advances."""

import copy
import unittest

import test_aggregate_namespace_child as child_fx

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline.broker import PRBroker
from collegium_pipeline.delivery import Delivery
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.namespace_publication import Authority
from collegium_pipeline.native_broker import NativeGithubApp
from collegium_pipeline.transport import RemoteError
from scripts.aggregate import writes


class RefreshTests(unittest.TestCase):
    fixture = child_fx.NamespaceChildTests.fixture
    permit = child_fx.NamespaceChildTests.permit
    setup_flow = child_fx.NamespaceChildTests.setup_flow
    scenario = child_fx.NamespaceChildTests.scenario
    finish = child_fx.NamespaceChildTests.finish

    def settle(self, run):
        for _ in range(12):
            if writes.flush(self.context.flow, run)["state"] == "ready":
                return
        self.fail("No settlement ACK")

    def accepted(self, driver, run, doc, node):
        # Explicit synthetic independent quality receipts, never a native worker claim.
        revision = {
            "head": doc["head"],
            "base": doc["base"],
            "config_digest": self.integration.core({})["config_digest"],
            "acceptance_digest": contract.identity(node["task"]),
        }
        doc.update(
            state="ready_for_acceptance",
            ci_green=True,
            **{
                stage: {"revision": revision, "verdict": "pass", "session_id": "ses_" + stage}
                for stage in ("validation", "review")
            },
        )
        driver._save(run, doc)

    def publish(self, index, *, base=None):
        base = self.git.seed if base is None else base
        node = self.engine.load(self.case.root)["graph"]["tickets"][index]
        run = self.engine.load(self.case.root)["nodes"][node["key"]]["run_id"]
        authority = Authority(
            self.engine.config,
            self.case.journal,
            self.case.f.gateway,
            self.engine.artifacts,
            run,
            self.case.f.store.key,
            self.case.f.gateway.identity,
        )
        client = NativeGithubApp(
            self.engine.config,
            self.case.f.gateway,
            self.case.journal,
            run,
            namespace_authority=authority,
        )
        driver = Delivery(
            self.engine.config,
            self.case.journal,
            client,
            self.case.f.gateway,
            self.engine.artifacts.directory,
        )
        client.model_base(None, base)
        branch = "collegium/" + run
        doc = {
            "state": "branching",
            "cycle": 0,
            "base": base,
            "head": base,
            "branch": branch,
        }
        driver._save(run, doc)
        broker = PRBroker(self.engine.config, self.case.journal, client)
        self.finish(lambda: broker.branch(run, base))
        head = self.finish(
            lambda: broker.commit(
                run,
                branch,
                base,
                {node["paths"][0]: "value = " + repr(node["key"]) + "\n"},
                0,
            )
        )
        doc.update(head=head, state="opening_pr")
        driver._save(run, doc)
        doc["pr"] = self.finish(
            lambda: broker.open_pr(run, branch, head, base, "Child " + node["key"])
        )
        self.settle(run)
        self.accepted(driver, run, doc, node)
        return node, run, driver, doc

    def test_sibling_refresh_requires_fresh_quality_before_integration(self):
        self.scenario(bootstrap=True, write_capacity=16, write_slots=4)
        self.settle(self.case.root)
        first = self.publish(0)
        node, run, driver, before = self.publish(1)
        a = self.finish(lambda: self.integration.merge(first[0]["key"]))
        self.settle(self.case.root)
        self.integration.synchronize(self.engine)
        self.assertNotEqual(before["base"], a["sha"])
        with self.assertRaisesRegex(PolicyError, "fresh validation and review"):
            self.integration.merge(node["key"])
        try:
            refreshed = self.finish(
                lambda: self.integration.refresh(self.engine, node["key"], a["sha"])
            )
        except RemoteError as exc:
            self.fail("Synthetic refresh helper refused: " + repr(exc.detail))
        self.settle(self.case.root)
        after = driver._load(run)
        self.assertEqual(after["state"], "validating")
        self.assertEqual(after["cycle"], before["cycle"] + 1)
        self.assertEqual(after["base"], a["sha"])
        self.assertEqual(after["head"], refreshed["sha"])
        self.assertIsNone(after["validation"])
        self.assertIsNone(after["review"])
        self.assertFalse(after["ci_green"])
        commit = self.git.read("/repos/owner/repo/git/commits/" + after["head"])
        self.assertEqual([p["sha"] for p in commit["parents"]], [before["head"], a["sha"]])
        effects = len(self.case.f.gateway.effects)
        self.integration.synchronize(self.engine)
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        self.assertEqual(driver._load(run), after)
        with self.assertRaisesRegex(PolicyError, "accepted current child"):
            self.integration.merge(node["key"])
        self.accepted(driver, run, copy.deepcopy(after), node)
        b = self.finish(lambda: self.integration.merge(node["key"]))
        self.settle(self.case.root)
        self.integration.synchronize(self.engine)
        self.assertEqual(self.engine.load(self.case.root)["native_head"], b["sha"])
        commit = self.git.read("/repos/owner/repo/git/commits/" + b["sha"])
        self.assertEqual([p["sha"] for p in commit["parents"]], [a["sha"], after["head"]])
        self.assertEqual(len(self.prs), 2)
        self.assertEqual(
            self.git.git("ls-remote", "origin", "refs/heads/main").split()[0], self.git.seed
        )
        self.assertEqual(
            sum(
                e["kind"] == "aggregate_permit_consumed"
                for e in self.case.journal.events(self.case.root)
            ),
            4,
        )

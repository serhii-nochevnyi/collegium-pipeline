"""One actual child integration through final publication and its owned CI probe."""

import copy
import json
import unittest
from unittest.mock import patch

import test_aggregate_refresh as refresh_fx

from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.epic_final_pr import publish
from collegium_pipeline.epic_profile import publication_policy, reconcile_publication
from collegium_pipeline.native_broker import NativeGithubApp


class FinalPublicationTests(unittest.TestCase):
    fixture = refresh_fx.RefreshTests.fixture
    permit = refresh_fx.RefreshTests.permit
    setup_flow = refresh_fx.RefreshTests.setup_flow
    scenario = refresh_fx.RefreshTests.scenario
    finish = refresh_fx.RefreshTests.finish
    settle = refresh_fx.RefreshTests.settle
    accepted = refresh_fx.RefreshTests.accepted
    publish_child = refresh_fx.RefreshTests.publish

    def test_final_pr_recovers_original_receipt_and_closes_probe_without_duplicates(self):
        self.scenario(bootstrap=True, write_slots=6, write_capacity=16, final_publication=True)
        root = self.case.root
        self.settle(root)
        self.engine.github_factory = lambda run: NativeGithubApp(
            self.engine.config, self.case.f.gateway, self.case.journal, run
        )
        self.engine.http = self.case.f.gateway
        self.engine.native_identity = self.case.f.gateway.identity
        self.engine.control_key = self.case.f.store.key
        self.engine.native_actions = self.integration
        node, child, driver, child_doc = self.publish_child(0)
        merged = self.finish(lambda: self.integration.merge(node["key"]))
        self.settle(root)
        self.integration.synchronize(self.engine)
        proof = self.engine.merged(child, child_doc, merged["sha"])
        self.assertIsNotNone(proof)
        doc = self.engine.load(root)
        doc["nodes"][node["key"]].update(state="merged", merged=proof)
        doc["integration_head"] = merged["sha"]
        task = Task(**json.loads(self.case.journal.get(root)["task"]))
        revision = {
            "head": merged["sha"],
            "base": self.git.seed,
            "config_digest": config_digest(self.engine.config),
            "acceptance_digest": task.acceptance_digest,
        }
        # Explicit synthetic combined quality; actual Git and publication guards still run.
        for stage in ("validation", "review"):
            doc[stage] = {
                "verdict": "pass",
                "revision": revision,
                "session_id": "ses_combined_" + stage,
            }
        self.engine.save(root, doc)
        probe = self.finish(lambda: self.integration.probe(self.engine))
        self.settle(root)
        policy = publication_policy(
            self.engine.config,
            root,
            self.engine.load(root),
            journal=self.case.journal,
            control_key=self.case.f.store.key,
        )
        original = self.context.observe_broker
        interrupted = []
        authorities = []

        def observe(github, operation, found):
            if (
                github.publication_authority is not None
                and operation["operation"] == "pr"
                and not interrupted
            ):
                interrupted.append(copy.deepcopy(operation))
                authorities.append(github.publication_authority)
                raise RuntimeError("fixture interrupted after final helper receipt")
            return original(github, operation, found)

        with patch.object(self.context, "observe_broker", side_effect=observe):
            with self.assertRaisesRegex(RuntimeError, "after final helper"):
                self.finish(lambda: publish(self.engine, root, policy))
        self.assertEqual(len(interrupted), 1)
        before = self.case.journal.events(root)
        foreign = copy.deepcopy(interrupted[0])
        foreign["payload"]["base"] = "outside-admission"
        with self.assertRaisesRegex(PolicyError, "target or identity"):
            self.context.prepare_broker(foreign, publication_authority=authorities[0])
        unwitnessed = copy.deepcopy(interrupted[0])
        unwitnessed["payload"]["body"] += "\nA different request with the same run marker"
        with self.assertRaisesRegex(PolicyError, "one original immutable witness"):
            authorities[0].witness(unwitnessed)
        self.assertEqual(self.case.journal.events(root), before)
        self.assertEqual(len(self.prs), 3)  # child, graph-owned probe, final
        effects = len(self.case.f.gateway.effects)
        consumed = sum(
            e["kind"] == "aggregate_permit_consumed" for e in self.case.journal.events(root)
        )
        self.case.journal.aggregate_native_controller = None
        read_sequence = self.case.journal.connection.execute(
            "SELECT MAX(sequence) FROM events"
        ).fetchone()[0]
        recovered = reconcile_publication(
            self.engine.config,
            self.case.journal,
            None,
            interrupted[0],
            http=self.case.f.gateway,
            control_key=self.case.f.store.key,
            artifacts=self.engine.artifacts,
        )
        from collegium_pipeline.aggregate_recovery import _read_helper_tails

        after_reads = tuple(self.case.journal.connection.iterdump())
        reads, contexts = _read_helper_tails(
            self.engine.config,
            self.case.journal,
            self.case.f.gateway,
            self.case.f.registry,
            read_sequence,
            self.case.f.store.key,
            self.engine.artifacts,
        )
        self.assertTrue(reads)
        self.assertEqual(contexts, {})
        self.assertEqual(tuple(self.case.journal.connection.iterdump()), after_reads)
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        self.assertEqual(
            sum(e["kind"] == "aggregate_permit_consumed" for e in self.case.journal.events(root)),
            consumed,
        )
        self.case.journal.aggregate_native_controller = self.context
        result = self.finish(lambda: publish(self.engine, root, policy))
        self.settle(root)
        self.assertEqual(result["final_pr"]["pr"], recovered)
        self.assertEqual(result["final_pr"]["ci"]["state"], "green")
        self.assertNotEqual(recovered["number"], probe["pr"]["number"])
        self.assertEqual(len(self.prs), 3)
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        closed = self.finish(lambda: self.integration.probe(self.engine, close=True))
        self.settle(root)
        self.integration.synchronize(self.engine)
        self.assertEqual(closed["state"], "closed")
        self.assertEqual(self.engine.load(root)["state"], "ready_for_acceptance")
        self.assertEqual(self.prs[recovered["number"]]["state"], "open")
        self.assertFalse(self.prs[recovered["number"]]["merged"])
        self.assertEqual(self.prs[probe["pr"]["number"]]["state"], "closed")
        effects = len(self.case.f.gateway.effects)
        self.finish(lambda: publish(self.engine, root, policy))
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        self.assertEqual(len(self.prs), 3)
        self.assertEqual(
            sum(e["kind"] == "aggregate_permit_consumed" for e in self.case.journal.events(root)), 6
        )
        self.assertEqual(
            self.git.git("ls-remote", "origin", "refs/heads/main").split()[0], self.git.seed
        )

        # These fixture quality verdicts exercise publication plumbing only;
        # this assertion proves helper/receipt custody, not native quality acceptance.
        from collegium_pipeline.aggregate_recovery import _completed_broker_observations

        self.case.journal.aggregate_native_controller = None
        original_journal = tuple(self.case.journal.connection.iterdump())
        observed = _completed_broker_observations(
            self.engine.config,
            self.case.journal,
            self.case.f.gateway,
            self.case.f.registry,
            self.case.f.store.key,
            self.engine.artifacts,
        )
        final = [item for item in observed if item["root"] == root and item["key"] == "pr"]
        self.assertEqual(len(final), 1)
        self.assertEqual(final[0]["evidence"]["kind"], "original_native_broker")
        self.assertEqual(final[0]["evidence"]["result"]["number"], recovered["number"])
        starts = [
            event["data"]
            for event in self.case.journal.events(root)
            if event["kind"] == "broker_rpc_started"
            and event["data"].get("mutation") is True
            and event["data"].get("key") == final[0]["evidence"]["request_digest"]
            and event["data"].get("remote_run") == final[0]["evidence"]["run_id"]
        ]
        self.assertEqual(len(starts), 1)
        self.assertIs(starts[0]["causal_receipt"], True)
        self.assertEqual(
            _completed_broker_observations(
                self.engine.config,
                self.case.journal,
                self.case.f.gateway,
                self.case.f.registry,
                self.case.f.store.key,
                self.engine.artifacts,
            ),
            observed,
        )
        self.assertEqual(tuple(self.case.journal.connection.iterdump()), original_journal)
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        self.assertEqual(len(self.prs), 3)

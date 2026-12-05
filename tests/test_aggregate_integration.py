"""Canonical root integration bootstrap through actual helper and signed grants."""

import copy
import unittest
from unittest.mock import patch

import test_aggregate_namespace_child as child

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_integration import reconcile
from scripts.aggregate import broker_observation, consumption, writes
from scripts.aggregate.ledger import Denied, digest


class IntegrationTests(unittest.TestCase):
    fixture = child.NamespaceChildTests.fixture
    permit = child.NamespaceChildTests.permit
    setup_flow = child.NamespaceChildTests.setup_flow
    scenario = child.NamespaceChildTests.scenario
    finish = child.NamespaceChildTests.finish

    def settle(self):
        for _ in range(12):
            if writes.flush(self.context.flow, self.case.root)["state"] == "ready":
                return
        self.fail("No integration settlement ACK")

    def test_bootstrap_reserve_cut_matches_custodied_preparation_without_a_worker(self):
        import base64
        import sqlite3
        import tempfile
        from contextlib import closing
        from pathlib import Path

        from collegium_pipeline.recovery import Checkpoints
        from collegium_pipeline.shutdown import recovery_matches
        from scripts.aggregate import bindings

        original = bindings.durable_tick
        saved = []

        class ProcessLoss(BaseException):
            pass

        def checkpoint(journal, root, identity):
            if hasattr(self, "case") and root == self.case.root:
                table = journal.connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_steps'"
                ).fetchone()
                if (
                    table
                    and journal.connection.execute(
                        "SELECT 1 FROM aggregate_admission_steps WHERE root=? AND key='reserve'",
                        (root,),
                    ).fetchone()
                ):
                    saved.append(
                        Checkpoints(
                            self.engine.config, self.case.f.gateway, self.case.f.store.key
                        ).get()[1]
                    )
                    raise ProcessLoss()
            return original(journal, root, identity)

        with patch.object(bindings, "durable_tick", side_effect=checkpoint):
            with self.assertRaises(ProcessLoss):
                self.scenario(bootstrap=True)
        self.assertEqual(len(saved), 1)
        journal, root = self.case.journal, self.case.root
        self.assertFalse(any(e["kind"] == "broker_intent" for e in journal.events(root)))
        self.assertFalse(
            any(
                row[0] == "delivery_worker"
                for row in journal.connection.execute(
                    "SELECT json_extract(data, '$.purpose') FROM events WHERE kind='admitted'"
                )
            )
        )
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "native.sqlite3"
        path.write_bytes(base64.b64decode(saved[0]["journal"]))
        before = tuple(journal.connection.iterdump())
        effects = len(self.case.f.gateway.effects)
        with closing(sqlite3.connect(path)) as native:
            for _ in range(2):
                self.assertTrue(
                    recovery_matches(
                        journal,
                        native,
                        self.engine.config,
                        self.case.f.gateway,
                        saved[0],
                        profiles=self.case.f.registry,
                    )
                )
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        self.finish(lambda: self.integration.ensure(self.engine))
        self.settle()
        self.assertEqual(self.integration.ensure(self.engine)["sha"], self.git.seed)

    def test_bootstrap_uses_root_permit_and_repeat_preserves_owned_ref(self):
        self.scenario(bootstrap=True)
        self.settle()
        first = copy.deepcopy(self.integration.ensure(self.engine))
        effects = len(self.case.f.gateway.effects)
        self.assertEqual(self.integration.ensure(self.engine), first)
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        self.assertEqual(first["sha"], self.git.seed)
        self.assertEqual(first["ref"], self.engine.config["base_branch"])
        self.assertEqual(
            self.git.read("/repos/owner/repo/git/ref/heads/" + first["ref"])["object"]["sha"],
            self.git.seed,
        )
        events = self.case.journal.events(self.case.root)
        self.assertEqual(sum(e["kind"] == "aggregate_permit_consumed" for e in events), 1)
        self.assertEqual(sum(e["kind"] == "broker_done" for e in events), 1)
        self.assertEqual(sum(e["kind"] == "aggregate_integration_witness" for e in events), 1)
        self.assertEqual(
            sum(
                k.startswith("write-settle:")
                for k in writes.documents(self.context.flow, self.case.root)
            ),
            1,
        )

    def test_bootstrap_child_publication_merge_and_probe_share_admission(self):
        self.scenario(bootstrap=True)
        self.settle()
        self.finish(lambda: self.broker.branch(self.child, self.git.seed))
        graph = self.engine.load(self.case.root)["graph"]
        node = graph["tickets"][0]
        head = self.finish(
            lambda: self.broker.commit(
                self.child, self.branch, self.git.seed, {node["paths"][0]: "value = 1\n"}, 0
            )
        )
        self.doc.update(head=head, state="opening_pr")
        self.driver._save(self.child, self.doc)
        pr = self.finish(
            lambda: self.broker.open_pr(
                self.child, self.branch, head, self.git.seed, "Child candidate"
            )
        )
        for _ in range(12):
            if writes.flush(self.context.flow, self.child)["state"] == "ready":
                break
        else:
            self.fail("No child publication settlement ACK")
        # Synthetic independent quality results exercise revision enforcement; this
        # fixture does not claim that a native validation/review worker was run.
        revision = {
            "head": head,
            "base": self.git.seed,
            "config_digest": self.integration.core({})["config_digest"],
            "acceptance_digest": contract.identity(node["task"]),
        }
        self.doc.update(
            state="ready_for_acceptance",
            ci_green=True,
            pr=pr,
            **{
                stage: {"revision": revision, "verdict": "pass", "session_id": "ses_" + stage}
                for stage in ("validation", "review")
            },
        )
        self.driver._save(self.child, self.doc)
        invalid = copy.deepcopy(self.doc)
        invalid["review"]["revision"]["base"] = head
        self.driver._save(self.child, invalid)
        before = len(self.case.journal.events(self.case.root))
        with self.assertRaisesRegex(PolicyError, "fresh validation and review"):
            self.integration.merge(node["key"])
        self.assertEqual(len(self.case.journal.events(self.case.root)), before)
        self.driver._save(self.child, self.doc)
        result = self.finish(lambda: self.integration.merge(node["key"]))
        self.settle()
        effects = len(self.case.f.gateway.effects)
        self.assertEqual(self.integration.merge(node["key"]), result)
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        live = self.git.read(
            "/repos/owner/repo/git/ref/heads/" + self.engine.config["base_branch"]
        )["object"]["sha"]
        self.assertEqual(result["sha"], live)
        self.assertNotEqual(live, self.git.seed)
        commit = self.git.read("/repos/owner/repo/git/commits/" + live)
        self.assertEqual([p["sha"] for p in commit["parents"]], [self.git.seed, head])
        self.integration.synchronize(self.engine)
        restored = self.engine.load(self.case.root)
        self.assertEqual(restored["native_head"], live)
        self.assertEqual(restored["nodes"][node["key"]]["native_merge"], result)
        self.assertEqual(
            self.git.git("ls-remote", "origin", "refs/heads/main").split()[0], self.git.seed
        )
        events = self.case.journal.events(self.case.root)
        self.assertEqual(sum(e["kind"] == "aggregate_permit_consumed" for e in events), 2)
        self.assertEqual(sum(e["kind"] == "broker_done" for e in events), 2)
        self.assertEqual(len(self.prs), 1)
        probe = self.finish(lambda: self.integration.probe(self.engine))
        self.settle()
        effects = len(self.case.f.gateway.effects)
        self.assertEqual(self.integration.probe(self.engine), probe)
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        self.assertEqual(probe["sha"], live)
        self.assertEqual(probe["state"], "open")
        self.assertEqual(len(self.prs), 2)
        self.assertTrue(self.prs[probe["pr"]["number"]]["draft"])
        self.assertEqual(self.prs[pr["number"]]["head"]["ref"], self.branch)
        self.assertEqual(
            sum(
                e["kind"] == "aggregate_permit_consumed"
                for e in self.case.journal.events(self.case.root)
            ),
            3,
        )

    def test_original_bootstrap_recovers_without_live_controller_or_second_effect(self):
        original = broker_observation.verify
        interrupted = []

        def observe(config, journal, transport, operation, *args, **kwargs):
            if operation["operation"] == "epic_integration" and not interrupted:
                interrupted.append(copy.deepcopy(operation))
                raise RuntimeError("fixture interrupted after accepted helper run")
            return original(config, journal, transport, operation, *args, **kwargs)

        with patch.object(broker_observation, "verify", side_effect=observe):
            with self.assertRaises(RuntimeError):
                self.scenario(bootstrap=True)
        self.assertEqual(len(interrupted), 1)
        effects = len(self.case.f.gateway.effects)
        self.case.journal.aggregate_native_controller = None
        before = copy.deepcopy(self.case.journal.events(self.case.root))
        for _ in range(2):
            result = reconcile(
                self.engine.config,
                self.case.journal,
                self.case.f.gateway,
                interrupted[0],
                control_key=self.case.f.store.key,
                artifacts=self.engine.artifacts,
            )
            self.assertEqual(result["sha"], self.git.seed)
        self.assertEqual(self.case.journal.events(self.case.root), before)
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        self.case.journal.aggregate_native_controller = self.context
        self.assertEqual(self.integration.ensure(self.engine)["sha"], self.git.seed)
        self.settle()
        self.assertEqual(len(self.case.f.gateway.effects), effects)

    def test_cache_ack_does_not_clear_an_unknown_repository_or_paid_effect(self):
        root = "00000000-0000-4000-8000-000000000001"
        cache = {
            "kind": "epic_context",
            "run_id": root,
            "payload": {
                "role": "child",
                "index": 0,
                "artifact_digest": "a" * 64,
                "context_digest": "b" * 64,
            },
        }
        cache["key"] = "context:" + digest(cache)
        current = {
            "kind": "broker",
            "run_id": root,
            "key": "current",
            "operation": "branch",
            "payload": {},
        }
        for kind in ("broker", "prompt"):
            with self.subTest(kind=kind):
                unknown = {
                    "kind": kind,
                    "run_id": root,
                    "key": "unknown",
                    "operation": "commit",
                    "payload": {},
                }
                history = [
                    {
                        "sequence": 1,
                        "kind": "epic_context_intent",
                        "data": {"operation": cache, "idempotency_key": digest(cache)},
                    },
                    {"sequence": 2, "kind": "effect_attempt", "data": {"operation": cache}},
                    {
                        "sequence": 3,
                        "kind": "epic_context_acknowledged",
                        "data": {
                            "operation_digest": digest(cache),
                            "context_digest": "b" * 64,
                            "role": "child",
                            "index": 0,
                            "observed": False,
                            "repository_mutation": False,
                        },
                    },
                    {"sequence": 4, "kind": "effect_attempt", "data": {"operation": unknown}},
                    {"sequence": 5, "kind": "effect_attempt", "data": {"operation": current}},
                ]
                with self.assertRaisesRegex(Denied, "prior_effect_unresolved"):
                    consumption._unstarted(
                        [e for e in history if e["kind"] == "effect_attempt"], current, history
                    )

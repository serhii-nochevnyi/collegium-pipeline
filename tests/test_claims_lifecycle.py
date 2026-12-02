"""A stopped earlier epic yields compute while its original files remain owned."""

import copy
import json
import unittest
from unittest.mock import Mock

import test_epics

from collegium_pipeline.claims_lifecycle import reconcile
from collegium_pipeline.credentials import DEV_SERVER
from collegium_pipeline.domain import PolicyError, Task


class ClaimsLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.f = test_epics.EpicTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.owner = "aut_" + "1" * 32
        self.old_native = "run_" + "2" * 32
        self.current_native = "run_" + "3" * 32
        self.f.config.update(server=DEV_SERVER, recovery_store={"owner": self.owner})
        self.f.engine = self.f.new_engine()
        self.old = self.f.admit()
        self.old_doc = self.f.engine.load(self.old)
        self.old_child = self.old_doc["nodes"]["A"]["run_id"]
        self.old_doc["state"] = "blocked_children"
        self.old_doc["nodes"]["A"]["state"] = "waiting_ci"
        self.old_doc["nodes"]["B"]["state"] = "blocked"
        self.f.engine.save(self.old, self.old_doc)
        self.capacity = self.f.engine.capacity
        self.capacity.activate(self.old_child, self.old)
        self.assertTrue(self.capacity.acquire(self.old_child, epic_owner=self.old))
        graph = copy.deepcopy(self.f.graph)
        graph["epic"]["source_id"] = "200"
        for node in graph["tickets"]:
            node["task"]["source_id"] = str(int(node["task"]["source_id"]) + 100)
            node["paths"] = ["src/new_" + node["key"].lower() + ".py"]
        self.current = self.f.engine.admit(graph)["run_id"]
        self.children = self.f.engine.load(self.current)["nodes"]
        for key in "AB":
            self.capacity.activate(self.children[key]["run_id"], self.current)
        self.a, self.b = (self.children[k]["run_id"] for k in "AB")
        self.assertTrue(self.capacity.acquire(self.a, epic_owner=self.current))
        self.assertFalse(self.capacity.acquire(self.b, epic_owner=self.current))
        self.identity = {
            "automation_id": self.owner,
            "run_id": self.current_native,
            "attempt_id": "att_" + "4" * 32,
        }
        self.f.engine.native_identity = self.identity
        for root, native in [(self.old, self.old_native), (self.current, self.current_native)]:
            self.f.journal.record(root, "epic_start", {"native_run": native, "started_at": 100})
        self.old_status = "failed"
        self.event = {"action": "epic", "operation": "start"}
        self.http = Mock()
        self.http.origin = DEV_SERVER
        self.http.request.side_effect = self.read
        self.f.engine.http = self.http
        self.checkpoint = Mock()
        self.f.journal.before_effect = self.checkpoint

    def read(self, method, path):
        self.assertEqual(method, "GET")
        if path.endswith("/" + self.old_native):
            return {
                "id": self.old_native,
                "automation_id": self.owner,
                "status": self.old_status,
            }, {}
        if path.endswith("/" + self.current_native):
            return {
                "id": self.current_native,
                "automation_id": self.owner,
                "status": "running",
                "attempts": [{"id": self.identity["attempt_id"], "n": 1, "status": "running"}],
                "started_by": {"kind": "person", "id": "usr_" + "5" * 32},
                "item": {
                    "source": "manual",
                    "event": {
                        "type": "lap.automation.manual",
                        "data": self.event,
                    },
                },
            }, {}
        return {
            "id": self.owner,
            "project_id": self.f.config["project_id"],
            "status": "paused",
            "running_run_id": self.current_native,
        }, {}

    def test_stopped_old_graph_no_longer_serializes_new_independent_children(self):
        original = self.capacity.get(self.old_child)
        self.assertEqual(
            reconcile(self.f.engine, self.current, self.current_native), [self.old_child]
        )
        parked = self.capacity.get(self.old_child)
        self.assertEqual(parked["state"], "parked")
        self.assertEqual(parked["document"], original["document"])
        self.assertEqual(parked["queue_id"], original["queue_id"])
        snapshot = self.capacity.snapshot()
        self.assertIn(
            {"run_id": self.old_child, "state": "parked", "epic": self.old}, snapshot["claims"]
        )
        self.assertNotIn("paths", str(snapshot))
        self.assertTrue(self.capacity.acquire(self.b, epic_owner=self.current))
        self.assertEqual(self.f.engine.load(self.old), self.old_doc)
        self.assertEqual(reconcile(self.f.engine, self.current, self.current_native), [])
        self.checkpoint.assert_called_once()
        self.assertEqual(self.f.http.created, 0)

    def test_parked_scope_still_blocks_overlap_and_original_resume_reacquires(self):
        reconcile(self.f.engine, self.current, self.current_native)
        root = self.f.journal.admit(
            Task("text", "overlap", self.f.config["repository"], "x", "x"), "fixture"
        )
        self.capacity.register(root, paths=["src/a.py"], resources=[])
        self.assertFalse(self.capacity.acquire(root))
        self.assertTrue(self.capacity.release(self.a))
        self.assertTrue(self.capacity.acquire(self.old_child, epic_owner=self.old))
        self.assertEqual(self.capacity.get(self.old_child)["state"], "active")
        with self.assertRaises(PolicyError):
            self.capacity.park(self.old_child, self.current)

    def test_live_native_or_unknown_external_action_retains_original_active_claim(self):
        self.old_status = "running"
        self.assertEqual(reconcile(self.f.engine, self.current, self.current_native), [])
        self.old_status = "failed"
        self.f.journal.record(
            self.old_child, "broker_intent", {"key": "unknown", "identity": "a" * 64}
        )
        self.assertEqual(reconcile(self.f.engine, self.current, self.current_native), [])
        self.assertEqual(self.capacity.get(self.old_child)["state"], "active")
        self.assertFalse(self.capacity.acquire(self.b, epic_owner=self.current))
        self.checkpoint.assert_not_called()

    def test_explicit_drain_releases_parked_ownership_without_touching_another_epic(self):
        from collegium_pipeline.shutdown import run

        reconcile(self.f.engine, self.current, self.current_native)
        result = run(
            self.f.journal,
            self.f.config,
            self.f.http,
            self.f.directory,
            self.old,
            "drain",
            engine=self.f.engine,
        )
        self.assertEqual(result["state"], "drained")
        self.assertTrue(result["claims_released"])
        self.assertEqual(self.capacity.get(self.old_child)["state"], "released")
        self.assertEqual(self.capacity.get(self.a)["state"], "active")
        self.assertEqual(self.capacity.get(self.b)["state"], "waiting")

    def test_existing_authenticated_manual_target_refresh_skips_new_cleanup(self):
        self.event = {
            "action": "epic",
            "operation": "refresh-final-target",
            "profile": "epic-template",
            "run_id": self.current,
        }
        self.assertEqual(reconcile(self.f.engine, self.current, self.current_native), [])
        self.assertEqual(self.capacity.get(self.old_child)["state"], "active")
        self.checkpoint.assert_not_called()

    def test_large_graph_keeps_original_nodes_within_live_control_snapshot_budget(self):
        from collegium_pipeline.epic_drive import snapshot

        graph = copy.deepcopy(self.f.graph)
        graph["epic"]["source_id"] = "300"
        prototype = graph["tickets"][0]
        graph["tickets"] = []
        for n in range(100):
            node = copy.deepcopy(prototype)
            node.update(key="TICKET-" + str(n), paths=[f"src/large_{n}.py"])
            node["task"]["source_id"] = str(1000 + n)
            graph["tickets"].append(node)
        root = self.f.engine.admit(graph)["run_id"]
        for n in range(128):
            retained = self.f.journal.admit(
                Task("text", f"retained-{n}", self.f.config["repository"], "x", "x"), "fixture"
            )
            self.capacity.register(retained, paths=[f"src/retained_{n}.py"], resources=[])
            self.f.journal.connection.execute(
                "UPDATE ticket_claims SET state='parked' WHERE run_id=?", (retained,)
            )
        original = self.f.engine.load(root)
        result = snapshot(self.f.engine, root)
        self.assertLessEqual(len(json.dumps(result).encode()), 22000)
        self.assertTrue(result["capacity"]["truncated"])
        self.assertEqual(len(result["nodes"]), 100)
        for key, node in original["nodes"].items():
            self.assertEqual(result["nodes"][key]["run_id"], node["run_id"])
            self.assertEqual(result["nodes"][key]["state"], node["state"])
        self.assertIn("workers", result)
        self.assertIn("shutdown", result)
        self.assertEqual(result["base"], original["base"])

    def test_actual_epic_resume_reuses_parked_budget_for_read_only_ci_continuation(self):
        from unittest.mock import patch

        from collegium_pipeline.delivery import Delivery

        original_engine = test_epics.EpicTests.new_engine

        def constrained_engine(fixture):
            fixture.config["epic"]["max_total_tokens"] = 250000
            return original_engine(fixture)

        fixture = ClaimsLifecycleTests()
        with patch.object(test_epics.EpicTests, "new_engine", constrained_engine):
            fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        engine = fixture.f.engine
        base = fixture.f.repo(fixture.old).refs["main"]
        engine.driver(fixture.old_child)._save(
            fixture.old_child,
            {"state": "waiting_ci", "base": base, "head": "a" * 40, "cycle": 0, "tokens": 90000},
        )
        fixture.capacity.release(fixture.a)
        doc = engine.load(fixture.old)
        before = engine.budget(doc)
        self.assertEqual(before, (90000, 10000))
        self.assertTrue(fixture.capacity.park(fixture.old_child, fixture.old))
        self.assertEqual(engine.budget(doc), before)
        with patch.object(
            Delivery, "step", return_value={"state": "waiting_ci", "action": "poll_ci"}
        ) as step:
            result = engine.step(fixture.old)
        step.assert_called_once_with(fixture.old_child, epic_owner=fixture.old, expected_base=base)
        self.assertEqual(fixture.capacity.get(fixture.old_child)["state"], "active")
        self.assertEqual(result["nodes"]["A"]["reason"], "poll_ci")
        self.assertEqual(engine.budget(engine.load(fixture.old)), before)

"""Manual controls close admission and settle actual owned work without accepting it."""

import copy
import unittest
from unittest.mock import Mock, patch

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.shutdown import requested, run, snapshot


class ShutdownTests(unittest.TestCase):
    def setUp(self):
        from test_epics import EpicTests

        self.f = EpicTests()
        self.f.setUp()
        self.f.admit()
        self.root = self.f.root
        self.j = self.f.journal

    def tearDown(self):
        self.f.tearDown()

    def control(self, mode, root=None, epic=True):
        return run(
            self.j,
            self.f.config,
            self.f.http,
            self.f.directory,
            root or self.root,
            mode,
            engine=self.f.engine if epic else None,
        )

    def test_queued_epic_controls_cover_children_and_replay_without_dispatch(self):
        for mode in ("drain", "cancel", "drain"):
            result = self.control(mode)
            expected = "drained" if mode == "drain" and result["mode"] == "drain" else "cancelled"
            self.assertEqual(result["state"], expected)
            self.assertEqual(snapshot(self.j, self.root), result)
            self.assertEqual(set(result["children"]), set("ABC"))
            for n in self.f.engine.load(self.root)["nodes"].values():
                self.assertIsNotNone(requested(self.j, n["run_id"]))
                self.assertEqual(self.f.engine.capacity.get(n["run_id"])["state"], "released")
            self.assertEqual(self.f.engine.step(self.root)["state"], expected)
        self.assertEqual(self.f.http.created, 0)
        with self.assertRaises(PolicyError):
            self.f.engine.pause(self.root, False)

    def test_queued_ticket_cancel_is_final_and_native_dispatch_is_fenced(self):
        child = self.f.engine.load(self.root)["nodes"]["A"]["run_id"]
        first = self.control("cancel", child, False)
        self.assertEqual(first["state"], "cancelled")
        self.assertEqual(self.control("cancel", child, False), first)
        driver = self.f.engine.driver(child)
        self.assertEqual(driver.step(child)["action"], "paused")
        with self.assertRaisesRegex(PolicyError, "cancel/drain"):
            driver.workers.step(child, "planning", {}, {}, None, {})
        self.assertEqual(self.f.http.created, 0)

    def test_cancel_interrupt_ack_does_not_release_running_claim_and_usage_settles_once(self):
        def running(packet, observed):
            self.f.scoped(packet, observed)
            observed["turn"].update(status="running", finished_at=None)

        self.f.http.mutate = running
        self.f.engine.step(self.root)
        original = self.f.http.request
        interrupts = []

        def request(method, path, *args, **kwargs):
            if path.startswith("/v1/sessions/"):
                sid = path.rsplit("/", 1)[1]
                turn = self.f.http.sessions[sid]["observation"]["turn"]
                return {"turn_id": turn["id"], "status": "running"}, None
            if path.endswith("/interrupt"):
                self.assertEqual(requested(self.j, self.root)["mode"], "cancel")
                interrupts.append(path)
                return None, None  # Acknowledgement alone does not finish actual work.
            return original(method, path, *args, **kwargs)

        self.f.http.request = request
        first = self.control("cancel")
        self.assertEqual(first["state"], "cancelling")
        self.assertFalse(first["claims_released"])
        self.assertTrue(first["external_pending"])
        self.assertEqual(len(first["pending_jobs"]), 2)
        self.assertEqual(len(interrupts), 2)
        for key in "AB":
            child = self.f.engine.load(self.root)["nodes"][key]["run_id"]
            self.assertEqual(self.f.engine.capacity.get(child)["state"], "active")
        for row in self.f.http.sessions.values():
            row["observation"]["turn"].update(
                status="cancelled", finished_at="2026-11-30T12:00:00Z"
            )
        settled = self.control("cancel")
        self.assertEqual(settled["state"], "cancelled")
        self.assertEqual(len(interrupts), 2)
        before = copy.deepcopy(self.f.engine.load(self.root))
        self.assertEqual(
            before["tokens"], sum(v["discarded_tokens"] for v in settled["children"].values())
        )
        self.control("cancel")
        self.assertEqual(self.f.engine.load(self.root)["tokens"], before["tokens"])
        self.assertEqual(self.f.http.created, 2)

    def test_drain_waits_without_interrupt_or_new_workers(self):
        def running(packet, observed):
            self.f.scoped(packet, observed)
            observed["turn"].update(status="running", finished_at=None)

        self.f.http.mutate = running
        self.f.engine.step(self.root)
        with patch("collegium_pipeline.shutdown.interrupt_owned", Mock()) as interrupt:
            self.assertEqual(self.control("drain")["state"], "draining")
            interrupt.assert_not_called()
        for row in self.f.http.sessions.values():
            row["observation"]["turn"].update(
                status="completed", finished_at="2026-11-30T12:00:00Z"
            )
        self.assertEqual(self.control("drain")["state"], "drained")
        self.assertEqual(self.f.engine.step(self.root)["state"], "drained")
        self.assertEqual(self.f.http.created, 2)

    def test_public_ticket_controls_require_person_and_survive_status_and_repeat(self):
        from test_manual_operator import ManualOperatorTests

        f = ManualOperatorTests()
        f.setUp()
        try:
            for mode in ("cancel", "drain"):
                task = {**f.task, "source_id": "shutdown-" + mode}
                root = f.call("prepare", task=task)["run_id"]
                with patch("collegium_pipeline.decision_handoff.person_run") as person:
                    first = f.call(mode, run_id=root)
                    again = f.call(mode, run_id=root)
                    self.assertEqual(person.call_count, 2)
                self.assertEqual(first, again)
                self.assertEqual(first["state"], "cancelled" if mode == "cancel" else "drained")
                self.assertEqual(f.call("status", run_id=root), first)
                with self.assertRaises(PolicyError):
                    f.call("resume", run_id=root)
            f.fixture.http.request.assert_not_called()
        finally:
            f.tearDown()

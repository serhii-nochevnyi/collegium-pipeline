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
        self.f.config["recovery_store"] = {"owner": "aut_owner"}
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

    def test_recorded_cancel_survives_later_drain_before_first_fence(self):
        from collegium_pipeline.shutdown import record_request

        for mode in ("cancel", "drain"):
            record_request(
                self.j,
                self.root,
                mode,
                {
                    "automation_id": "aut_manual",
                    "run_id": "run_" + mode,
                    "attempt_id": "att_" + mode,
                },
                {"action": "epic", "operation": mode, "run_id": self.root},
            )
        self.assertFalse(any(e["kind"] == "manual_shutdown" for e in self.j.events(self.root)))
        self.assertEqual(requested(self.j, self.root)["mode"], "cancel")
        result = self.control("drain")
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(requested(self.j, self.root)["mode"], "cancel")

    def test_mailbox_request_is_retained_and_bound_to_installed_parent(self):
        import json

        from collegium_pipeline.aggregate_recovery import _shutdown_request
        from collegium_pipeline.control_plane import Channel
        from collegium_pipeline.domain import digest

        identity = {
            "automation_id": "aut_control",
            "run_id": "run_request",
            "attempt_id": "att_request",
        }
        event = {"action": "delivery-control", "operation": "cancel", "run_id": self.root}
        files = {"control/entry.py": "service fixture"}
        binding = {
            "automation_id": identity["automation_id"],
            "owner": "aut_owner",
            "name": "pipeline-live-control-v1",
            "files_digest": digest(files),
        }
        config = {**self.f.config, "server": "https://agentic-platform.infrateam-dev.xyz"}
        channel = Channel(
            {**binding, "files_digest": digest({"control/entry.py": "new version"})},
            config,
            Mock(),
            "fixture",
            {
                "automation_id": binding["owner"],
                "run_id": "run_parent_new",
                "attempt_id": "att_parent_new",
            },
        )
        channel.snapshotter = lambda: {"run_id": self.root, "state": "planning"}
        native = {
            "id": identity["run_id"],
            "automation_id": identity["automation_id"],
            "status": "succeeded",
            "code_ref": "v2",
            "started_by": {"kind": "person", "id": "usr_owner"},
            "attempts": [{"id": identity["attempt_id"], "status": "succeeded"}],
            "item": {"source": "manual", "event": {"type": "lap.automation.manual", "data": event}},
        }
        replies = {
            "/api/automations/aut_owner": {"project_id": config["project_id"], "status": "paused"},
            "/api/automations/aut_owner/runs/run_parent": {
                "id": "run_parent",
                "automation_id": "aut_owner",
                "status": "failed",
                "code_ref": "v1",
                "attempts": [{"id": "att_parent", "status": "failed"}],
            },
            "/api/automations/aut_owner/code?version=1": {
                "current": {
                    "version": 1,
                    "files": {"controller/control-plane.json": json.dumps(binding)},
                }
            },
            "/api/automations/aut_control/code?version=2": {
                "current": {"version": 2, "files": files}
            },
            "/api/automations/aut_control": {
                "project_id": config["project_id"],
                "status": "paused",
            },
            "/api/automations/aut_control/runs/run_request": native,
        }
        http = Mock()
        http.request.side_effect = lambda method, path: (
            (replies[path], {}) if method == "GET" else self.fail("No recovery writes")
        )
        channel.http = http
        with patch.object(
            channel,
            "call",
            return_value={
                "mode": "cancel",
                "request_identity": identity,
                "request_source_identity": {
                    "automation_id": "aut_owner",
                    "run_id": "run_parent",
                    "attempt_id": "att_parent",
                },
            },
        ):
            self.assertEqual(channel.exchange(self.j, self.root), "cancel")
        before = self.j.events(self.root)
        with patch.object(
            channel, "call", return_value={"mode": "cancel", "request_identity": identity}
        ):
            with self.assertRaisesRegex(PolicyError, "original publisher"):
                channel.exchange(self.j, self.root)
        self.assertEqual(self.j.events(self.root), before)
        document = self.j.events(self.root)[-1]["data"]
        self.assertEqual(document["identity"], identity)
        self.assertEqual(document["binding"], binding)
        self.assertNotEqual(document["binding"], channel.binding)
        self.assertEqual(document["source_identity"]["run_id"], "run_parent")
        # No current code endpoint is exposed: both automations may have rolled forward.
        self.assertTrue(_shutdown_request(config, http, document, self.root))
        legacy = {k: v for k, v in document.items() if k != "source_identity"}
        self.assertTrue(
            _shutdown_request(
                config, http, legacy, self.root, source_identity=document["source_identity"]
            )
        )
        self.assertFalse(_shutdown_request(config, http, {**document, "mode": []}, self.root))
        saved = native["item"]["event"]
        native["item"]["event"] = None
        self.assertFalse(_shutdown_request(config, http, document, self.root))
        native["item"]["event"] = saved
        native["started_by"]["kind"] = "agent"
        self.assertFalse(_shutdown_request(config, http, document, self.root))

    def test_current_resource_status_supports_readonly_connection(self):
        from types import SimpleNamespace

        from collegium_pipeline.ticket_cloud import record_resource_status, resource_status

        self.j.connection.execute(
            "CREATE TABLE aggregate_admission_roots(root TEXT PRIMARY KEY,document TEXT)"
        )
        self.j.connection.execute(
            "INSERT INTO aggregate_admission_roots VALUES(?,?)", (self.root, "{}")
        )
        record_resource_status(self.j, self.root, {"state": "ready"})
        reader = SimpleNamespace(connection=self.j.connection)
        self.assertEqual(resource_status(reader, self.root)["state"], "ready")
        self.j.record(self.root, "manual_shutdown", {"mode": "cancel", "scope_root": self.root})
        self.assertEqual(
            resource_status(reader, self.root)["reason"], "shutdown_requires_root_close"
        )

    def test_nonaggregate_shutdown_does_not_import_dev_sdk(self):
        import builtins

        from collegium_pipeline.artifacts import Artifacts
        from collegium_pipeline.delivery_workers import NativeJobs

        original = builtins.__import__

        def no_sdk(name, *args, **kwargs):
            if name.startswith("scripts.aggregate"):
                raise ModuleNotFoundError(name)
            return original(name, *args, **kwargs)

        workers = NativeJobs(self.f.config, self.j, self.f.http, Artifacts(self.f.directory))
        with patch("builtins.__import__", side_effect=no_sdk):
            self.assertEqual(workers.reconcile_shutdown(self.root), {})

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

    def test_epic_recovery_keeps_pending_observation_when_other_worker_finishes(self):
        import base64
        import sqlite3

        from test_recovery import DiskStore

        from collegium_pipeline.recovery import WriteAhead
        from collegium_pipeline.shutdown import recovery_matches

        def running(packet, observed):
            self.f.scoped(packet, observed)
            observed["turn"].update(status="running", finished_at=None)

        self.f.http.mutate = running
        self.f.engine.step(self.root)
        doc = self.f.engine.load(self.root)
        a, b = [doc["nodes"][key]["run_id"] for key in "AB"]
        launches = {}
        for owner in (a, b):
            (job,) = self.j.connection.execute(
                "SELECT id FROM runs WHERE source_id LIKE ?", (owner + ":%",)
            ).fetchone()
            launch = next(e["data"] for e in self.j.events(job) if e["kind"] == "launched")
            launches[owner] = self.f.http.sessions[launch["session_id"]]["observation"]["turn"]
        launches[a].update(status="completed", finished_at="2026-12-05T00:00:00Z")
        store = DiskStore(self.f.directory / "independent-store")
        self.j.before_effect = WriteAhead(
            self.f.config,
            self.j,
            self.f.directory / "artifacts",
            store,
            {
                "automation_id": store.owner,
                "run_id": "run_shutdown",
                "attempt_id": "attempt_shutdown",
            },
        ).save
        record = self.j.record

        class ProcessLoss(BaseException):
            pass

        def cut(owner, kind, value):
            record(owner, kind, value)
            if owner == b and kind == "manual_shutdown_result":
                raise ProcessLoss()

        with patch.object(self.j, "record", cut), self.assertRaises(ProcessLoss):
            self.control("drain")
        checkpoint, value = store.get()
        self.assertEqual(value["operation"], {"kind": "tick", "run_id": self.root})
        native_path = self.f.directory / "native-shutdown.sqlite3"
        native_path.write_bytes(base64.b64decode(value["journal"]))
        native = sqlite3.connect(native_path.as_uri() + "?mode=ro&immutable=1", uri=True)
        self.addCleanup(native.close)
        before = tuple(self.j.connection.iterdump())
        launches[b].update(status="completed", finished_at="2026-12-05T00:00:01Z")
        for _ in range(2):
            self.assertTrue(recovery_matches(self.j, native, self.f.config, self.f.http, value))
            self.assertEqual(tuple(self.j.connection.iterdump()), before)
        result = self.control("drain")
        self.assertEqual(result["state"], "drained")
        self.assertEqual(self.control("drain"), result)
        self.assertEqual(self.f.http.created, 2)
        self.assertEqual(sum(v["discarded_tokens"] for v in result["children"].values()), 40)
        self.assertEqual(
            sum(
                e["kind"] == "worker_drained"
                for owner in (a, b)
                for (job,) in self.j.connection.execute(
                    "SELECT id FROM runs WHERE source_id LIKE ?", (owner + ":%",)
                )
                for e in self.j.events(job)
            ),
            2,
        )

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

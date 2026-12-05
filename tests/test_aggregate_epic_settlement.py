"""Epic worker construction, resource boundary and read-only status composition."""

import contextlib
import io
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import test_aggregate_job_settlement as aggregate
import test_epics
from test_epic_drive import Mailbox

from collegium_pipeline.domain import Task
from collegium_pipeline.epic_cloud import completion_exit_code, read_status
from collegium_pipeline.epic_drive import drive, snapshot
from collegium_pipeline.epics import Epics
from collegium_pipeline.recovery import WriteAhead
from collegium_pipeline.store import Journal
from scripts.aggregate import admission, client_hold, pool_route
from scripts.aggregate.ledger import Denied


class EpicAggregateRouteTests(unittest.TestCase):
    fixture = aggregate.AggregateJobSettlementTests.fixture
    permit = aggregate.AggregateJobSettlementTests.permit
    setup_flow = aggregate.AggregateJobSettlementTests.setup_flow
    finish = aggregate.AggregateJobSettlementTests.finish
    worker = aggregate.AggregateJobSettlementTests.worker

    def test_expired_ack_keeps_held_projection_and_resumes_original_receipt(self):
        from collegium_pipeline.epic_drive import _WindowExpired, flush_resource_step

        f, journal, root, _, flow, posts, workers, native, launch, _ = self.worker()
        native["/session/" + launch["session_id"] + "/turns/" + launch["turn_id"]].update(
            status="completed", finished_at="2026-12-03T03:00:00Z"
        )
        flow.finish_root(root)  # Original usage POST; ACK remains unsent.
        before = len(posts)

        def expired(_):
            raise _WindowExpired()

        journal.aggregate_rpc_guard = expired
        view = SimpleNamespace(
            journal=journal,
            load=lambda _: {"nodes": {}},
            jobs=lambda: SimpleNamespace(
                flush_resources=lambda _: {**flow.finish_root(root), "configured": True}
            ),
        )
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(flush_resource_step(view, root))
            self.assertEqual(len(posts), before)
            journal.aggregate_rpc_guard = None
            for _ in range(8):
                if flush_resource_step(view, root):
                    break
            else:
                self.fail("Original usage ACK never settled")
        self.assertEqual(len(posts), before + 1)
        self.assertEqual(len(workers), 2)

    def test_usage_prepost_expiry_resumes_in_new_owner_without_duplicate_usage(self):
        f, journal, root, job, flow, posts, workers, native, launch, _ = self.worker()
        native["/session/" + launch["session_id"] + "/turns/" + launch["turn_id"]].update(
            status="completed", finished_at="2026-12-03T03:00:00Z"
        )

        def expired(_):
            raise Denied("service_window_expired")

        journal.aggregate_rpc_guard = expired
        before = len(posts)
        self.assertEqual(flow.finish_root(root)["state"], "held")
        self.assertEqual(len(posts), before)
        old = json.loads(
            journal.connection.execute(
                "SELECT document FROM aggregate_admission_steps WHERE key=?",
                ("settle:" + job,),
            ).fetchone()[0]
        )
        held = flow.client
        journal.close()
        restored = Journal(f.source_folder / "state/journal.sqlite3")
        self.addCleanup(restored.close)
        writer = {**held.writer, "run_id": "run_" + "1" * 32, "attempt_id": "att_" + "2" * 32}
        restored.before_effect = WriteAhead(
            f.source_config,
            restored,
            f.source_folder / "state/artifacts",
            f.source_checkpoints,
            {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")},
        ).save
        client = client_hold.Holds(
            restored, held.binding, held.policy, held.binding["authority"]["project_id"], writer
        )
        resumed = admission.WorkerAdmissions(client, f.http)
        for _ in range(12):
            result = resumed.finish_root(root)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready")
        self.assertEqual(
            restored.connection.execute(
                "SELECT state FROM aggregate_client_requests WHERE request_digest=?",
                (old["request_digest"],),
            ).fetchone()[0],
            3,
        )
        self.assertEqual(
            sum(
                p["data"]["operation"] == "command"
                and p["data"]["request"]["command"]["operation"] == "usage"
                for p in posts
            ),
            1,
        )
        self.assertEqual(len(workers), 2)

    def test_final_rpc_guard_refuses_expired_window_before_any_post(self):
        _, journal, root, _, job, flow, posts = self.setup_flow()

        def expired(member):
            self.assertEqual(member, root)
            raise Denied("service_window_expired")

        journal.aggregate_rpc_guard = expired
        with self.assertRaisesRegex(Denied, "aggregate_rpc_before_post_refused"):
            flow.ensure_job(root, job, "work")
        self.assertEqual(posts, [])
        self.assertEqual(
            journal.connection.execute(
                "SELECT state FROM aggregate_client_requests WHERE root=?",
                (root,),
            ).fetchone()[0],
            0,
        )

    def test_child_driver_uses_same_actual_admission_route_and_settles_previous_job(self):
        f, journal, root, _, flow, posts, workers, native, launch, args = self.worker()
        native["/session/" + launch["session_id"] + "/turns/" + launch["turn_id"]].update(
            status="completed", finished_at="2026-12-03T03:00:00Z"
        )
        second = journal.admit(
            Task("text", root + ":1:implementing:0", "org/repo", "Next", "Implement"),
            journal.get(root)["config_digest"],
            purpose="delivery_worker",
        )
        folder = self.enterContext(tempfile.TemporaryDirectory())
        engine = Epics(
            {"repository": "org/repo"},
            journal,
            lambda _: SimpleNamespace(),
            f.http,
            folder,
            worker_initializer=lambda jobs: pool_route.attach(jobs, flow),
        )
        route = engine.driver(root).workers.platform
        self.assertIsInstance(route, pool_route.PoolPlatform)
        self.assertIs(engine.jobs().platform.admissions, flow)
        for _ in range(12):
            before = len(posts)
            route.dispatch(journal, second, journal.get(second)["version"], **args)
            self.assertLessEqual(len(posts) - before, 1)
            if len(workers) == 4:
                break
        self.assertEqual(len(workers), 4)


class EpicResourceBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.f = test_epics.EpicTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.f.admit()

    def test_shutdown_waits_for_resources_and_retains_one_shot_late_cancel(self):
        f = self.f
        f.journal.record(f.root, "aggregate_admission_step", {"key": "fixture-shutdown"})
        attempts = []

        def initialize(pool):
            def flush(root):
                self.assertEqual(root, f.root)
                state = "held" if len(attempts) < 2 else "ready"
                attempts.append(state)
                return {"state": state, "configured": True}

            pool.flush_resources = flush

        f.engine.worker_initializer = initialize
        mailbox = Mailbox()
        cancelled = []

        def command():
            current = mailbox.snapshots[-1]
            if len(mailbox.snapshots) == 1:
                return "drain"
            if (
                not cancelled
                and current["resources"]["state"] == "ready"
                and (current.get("shutdown") or {}).get("mode") == "drain"
            ):
                cancelled.append(True)
                return "cancel"
            return None

        mailbox.mode = command
        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(
                f.engine,
                f.root,
                native_run="run_shutdown_resources",
                control=mailbox,
                pause=lambda _: None,
            )
        self.assertEqual(attempts, ["held", "held", "ready"])
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(result["resources"]["state"], "ready")
        self.assertEqual(mailbox.snapshots[-1]["state"], "cancelled")
        self.assertEqual(mailbox.snapshots[-1]["resources"]["state"], "ready")
        self.assertEqual(f.http.created, 0)
        for owner in [f.root, *[n["run_id"] for n in f.engine.load(f.root)["nodes"].values()]]:
            self.assertEqual(
                [
                    e["data"]["mode"]
                    for e in f.journal.events(owner)
                    if e["kind"] == "manual_shutdown"
                ],
                ["drain", "cancel"],
            )

    def test_wrapped_rpc_window_expiry_pauses_graph_without_replacement_jobs(self):
        from collegium_pipeline.epic_drive import _WindowExpired

        f = self.f
        now = [0]

        def crossed_window(_):
            now[0] = 4000
            try:
                raise _WindowExpired()
            except _WindowExpired as error:
                raise Denied("aggregate_rpc_before_post_refused") from error

        with (
            patch.object(f.engine, "step", side_effect=crossed_window),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = drive(
                f.engine,
                f.root,
                native_run="run_rpc_expiry",
                control=Mailbox(),
                pause=lambda _: None,
                clock=lambda: now[0],
            )
        self.assertEqual(result["state"], "paused")
        self.assertEqual(result["observation_window"]["required_action"], "resume")
        self.assertEqual(f.http.created, 0)

    def test_expired_green_pr_with_held_usage_requires_resume_and_is_not_native_success(self):
        f = self.f
        doc = f.engine.load(f.root)
        doc["state"] = "ready_for_acceptance"
        f.engine.save(f.root, doc)
        f.journal.record(f.root, "aggregate_admission_step", {"key": "service-terminal"})
        f.journal.record(
            f.root,
            "epic_start",
            {
                "native_run": "run_expired_resources",
                "started_at": time.time() - 4000,
            },
        )
        initializer = Mock()
        flush = Mock()
        initializer.side_effect = lambda pool: setattr(pool, "flush_resources", flush)
        f.engine.worker_initializer = initializer
        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(
                f.engine,
                f.root,
                native_run="run_expired_resources",
                control=Mailbox(),
                pause=lambda _: self.fail("Expired owner must not poll"),
            )
        self.assertEqual(result["state"], "ready_for_acceptance")
        self.assertEqual(result["resources"]["required_action"], "resume_accounting")
        self.assertEqual(completion_exit_code(result, driving=True), 2)
        flush.assert_not_called()
        self.assertEqual(f.http.created, 0)

    def test_ab_then_c_and_combined_return_waits_for_usage_with_no_replacement_jobs(self):
        f = self.f
        initialized, attempts, marked = [], {}, set()

        def initialize(pool):
            initialized.append(pool)

            def flush(root):
                attempts[root] = attempts.get(root, 0) + 1
                return {"state": "held" if attempts[root] == 1 else "ready", "configured": True}

            pool.flush_resources = flush

        f.engine.worker_initializer = initialize

        def mark_completed():
            doc = f.engine.load(f.root)
            ready = [n["run_id"] for n in doc["nodes"].values() if n["state"] == "awaiting_merge"]
            if doc["state"] == "ready_for_acceptance":
                ready.append(f.root)
            for root in ready:
                if root not in marked:
                    # The mocked accounting boundary is separate from the real
                    # admission/RPC path exercised by EpicAggregateRouteTests.
                    f.journal.record(root, "aggregate_admission_step", {"key": "service-terminal"})
                    marked.add(root)

        mailbox = Mailbox(mark_completed)
        with contextlib.redirect_stdout(io.StringIO()):
            first = drive(
                f.engine,
                f.root,
                native_run="run_epic_resources",
                control=mailbox,
                pause=lambda _: None,
            )
            self.assertEqual(first["state"], "awaiting_external_merge")
            self.assertEqual(first["resources"]["state"], "ready")
            self.assertEqual(first["nodes"]["C"]["state"], "queued")
            f.merge("A")
            f.merge("B")
            second = drive(
                f.engine,
                f.root,
                native_run="run_epic_resources",
                control=mailbox,
                pause=lambda _: None,
            )
            self.assertEqual(second["nodes"]["C"]["state"], "awaiting_merge")
            self.assertEqual(second["resources"]["state"], "ready")
            f.merge("C")
            final = drive(
                f.engine,
                f.root,
                native_run="run_epic_resources",
                control=mailbox,
                pause=lambda _: None,
            )
            self.assertEqual(final["state"], "ready_for_acceptance")
            self.assertEqual(final["resources"]["state"], "ready")
            self.assertEqual(mailbox.snapshots[-1]["resources"]["state"], "ready")
            created = f.http.created
            drive(
                f.engine,
                f.root,
                native_run="run_epic_resources",
                control=mailbox,
                pause=lambda _: None,
            )
        self.assertEqual(f.http.created, created)
        self.assertTrue(all(attempts[root] >= 2 for root in marked))
        self.assertEqual(len(marked), 4)
        self.assertTrue(initialized)
        self.assertTrue(
            any(s.get("resources", {}).get("state") == "held" for s in mailbox.snapshots)
        )

    def test_readonly_status_and_mailbox_both_reject_old_frontier_readiness(self):
        from collegium_pipeline.ticket_cloud import resource_frontier

        f = self.f
        child = f.engine.load(f.root)["nodes"]["A"]["run_id"]
        f.journal.record(
            child,
            "resource_settlement",
            {
                "state": "ready",
                "root_closed": False,
                "through_sequence": resource_frontier(f.journal, child),
            },
        )
        self.assertEqual(snapshot(f.engine, f.root)["resources"]["state"], "ready")
        f.journal.record(child, "aggregate_admission_step", {"key": "prepare:next"})
        self.assertEqual(snapshot(f.engine, f.root)["resources"]["state"], "held")
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with contextlib.closing(sqlite3.connect(state / "journal.sqlite3")) as copy:
            f.journal.connection.backup(copy)
        before = (state / "journal.sqlite3").read_bytes()
        status = read_status(state, f.config, f.root)
        self.assertEqual(status["resources"]["state"], "held")
        self.assertEqual(status["resources"]["pending"][0]["run_id"], child)
        self.assertEqual((state / "journal.sqlite3").read_bytes(), before)


class ResourceControlTests(unittest.TestCase):
    def test_cancel_is_recorded_while_green_pr_usage_is_still_held(self):
        from collegium_pipeline.control_plane import handle
        from collegium_pipeline.recovery import mac

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("collegium_pipeline.control_plane.person_run"))
        self.enterContext(
            patch(
                "collegium_pipeline.aggregate_recovery.original_shutdown_binding", return_value={}
            )
        )
        root = str(uuid4())
        scope = {"owner": "aut_parent", "project_id": "prj_test"}
        identity = {
            "automation_id": "aut_control",
            "run_id": "run_control",
            "attempt_id": "att_control",
        }
        native = {
            "id": "run_parent",
            "status": "running",
            "attempts": [{"id": "att_parent"}],
            "item": {
                "event": {
                    "data": {"action": "epic", "operation": "resume", "profile": "epic-execution"}
                }
            },
        }
        http = Mock()
        http.request.return_value = native, None
        publish = {
            "action": "publish",
            "owner": "aut_parent",
            "namespace": "delivery",
            "request_id": uuid4().hex,
            "run_id": root,
            "native_run": "run_parent",
            "snapshot": {
                "run_id": root,
                "state": "ready_for_acceptance",
                "workers": [],
                "resources": {"state": "held"},
            },
        }
        handle(
            {**publish, "mac": mac(publish, "service-key")},
            directory,
            scope,
            "service-key",
            http,
            identity,
        )
        response = handle(
            {"action": "delivery-control", "operation": "cancel", "run_id": root},
            directory,
            scope,
            "service-key",
            http,
            identity,
        )
        self.assertEqual(response["requested_mode"], "cancel")

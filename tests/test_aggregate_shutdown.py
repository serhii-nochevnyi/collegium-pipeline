"""Mailbox shutdown before the first admission cannot reserve work to settle it."""

import tempfile
import unittest
from pathlib import Path

import test_aggregate_broker_write as broker_fx

from collegium_pipeline.artifacts import Artifacts
from collegium_pipeline.config import config_digest
from collegium_pipeline.delivery import Delivery
from collegium_pipeline.delivery_workers import NativeJobs
from collegium_pipeline.domain import Task
from collegium_pipeline.manual_delivery import drive
from collegium_pipeline.native_broker import NativeGithubApp
from scripts.aggregate.ledger import Denied


class AggregateShutdownTests(unittest.TestCase):
    fixture = broker_fx.AggregateBrokerWriteTests.fixture
    permit = broker_fx.AggregateBrokerWriteTests.permit
    setup_flow = broker_fx.AggregateBrokerWriteTests.setup_flow
    setup_broker = broker_fx.AggregateBrokerWriteTests.setup_broker

    def test_cancel_retires_a_prepared_job_without_creating_a_dispatch_or_session(self):
        import contextlib
        import io
        import json
        from unittest.mock import patch

        from scripts.aggregate import state_file

        f, journal, root, flow, posts, native, broker, context = self.setup_broker()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        from types import SimpleNamespace

        pool = NativeJobs(broker.config, journal, f.http, Artifacts(folder))
        context.initialize(pool)
        previous = f.http.request.side_effect

        def read_agent(method, path, *args, **kwargs):
            if method == "GET" and path == "/api/agents/agent_prepared":
                return {
                    "config": {
                        "repositories": [{"url": "https://github.com/org/repo", "access": "read"}]
                    }
                }, {}
            return previous(method, path, *args, **kwargs)

        f.http.request.side_effect = read_agent
        original = flow._step

        class ProcessLoss(BaseException):
            pass

        def before_submit(owner, key, command, **kwargs):
            if key.startswith("submit:"):
                raise ProcessLoss()
            return original(owner, key, command, **kwargs)

        with patch.object(flow, "_step", before_submit):
            for _ in range(24):
                try:
                    pool.execute_packet(
                        root,
                        "0:planning:0",
                        "planning",
                        None,
                        None,
                        {"service": "prepare without submission"},
                        SimpleNamespace(agent_id="agent_prepared"),
                        None,
                        None,
                    )
                except ProcessLoss:
                    break
            else:
                self.fail("Did not reach original prepare ACK")
        job = journal.connection.execute(
            "SELECT id FROM runs WHERE source_id=?", (root + ":0:planning:0",)
        ).fetchone()[0]
        history = [e["kind"] for e in journal.events(job)]
        self.assertIn("job_started", history)
        self.assertEqual(set(history), {"admitted", "job_started"})
        self.assertIsNone(journal.get(job)["pending_intent"])
        _, parts = state_file._frame(f.blob)
        snapshot = json.loads(parts["checkpoint"])["body"]["snapshot"]
        self.assertEqual(next(row[6] for row in snapshot["authority_jobs"] if row[2] == job), 1)
        driver = Delivery(broker.config, journal, broker, f.http, folder, workers=pool)

        class Mailbox:
            def exchange(self, *args):
                return "cancel"

        waits = []

        def pause(seconds):
            waits.append(seconds)
            if len(waits) > 24:
                self.fail("Prepared shutdown did not finish: " + str(journal.events(root)[-5:]))

        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(driver, journal, root, control=Mailbox(), pause=pause)
        self.assertEqual(result["state"], "cancelled")
        self.assertTrue(result["resources"]["root_closed"])
        before_posts = len(posts)
        with contextlib.redirect_stdout(io.StringIO()):
            again = drive(driver, journal, root, control=Mailbox(), pause=pause)
        self.assertEqual(again["state"], "cancelled")
        self.assertEqual(len(posts), before_posts)
        self.assertEqual([e["kind"] for e in journal.events(job)], history)
        self.assertEqual(native.mutations, 0)
        commands = [
            p["data"]["request"]["command"] for p in posts if p["data"]["operation"] == "command"
        ]
        self.assertFalse(
            any(
                c["operation"] == "submit_job" and c["arguments"].get("identity") == job
                for c in commands
            )
        )
        retired = [
            c
            for c in commands
            if c["operation"] == "absent_job" and c["arguments"].get("job") == job
        ]
        self.assertEqual(len(retired), 1)
        self.assertEqual(retired[0]["arguments"], {"root": root, "job": job, "prepared_only": True})
        _, parts = state_file._frame(f.blob)
        snapshot = json.loads(parts["checkpoint"])["body"]["snapshot"]
        self.assertEqual(next(row[6] for row in snapshot["authority_jobs"] if row[2] == job), 4)
        self.assertEqual(next(row[2] for row in snapshot["authority_roots"] if row[0] == root), 1)

    def test_authenticated_opening_and_repeated_shutdown_checkpoint_recovery(self):
        self.check_opening_recovery()

    def test_epic_opening_checkpoint_recovers_descendant_fences(self):
        self.check_opening_recovery(epic=True)

    def test_opening_recovery_uses_command_root_instead_of_previous_checkpoint_root(self):
        self.check_opening_recovery(other_root=True)

    def check_opening_recovery(self, *, epic=False, other_root=False):
        import base64
        import copy
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch

        from collegium_pipeline.shutdown import record_request, recovery_matches, requested, run
        from collegium_pipeline.store import CheckpointError, Journal

        f, journal, root, _, posts, native, broker, context = self.setup_broker(epic=epic)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        if epic:
            from collegium_pipeline.epics import Epics

            engine = Epics(broker.config, journal, None, f.http, folder)
        else:
            engine = None
        snapshot_root = root
        if other_root:
            root = journal.admit(
                Task("text", "other-shutdown-root", "org/repo", "Other", "Stop"),
                journal.get(root)["config_digest"],
            )
        journal.checkpoint({"kind": "tick", "run_id": snapshot_root})
        _, value = f.source_checkpoints.get()
        identity = {
            "automation_id": broker.config["recovery_store"]["owner"],
            "run_id": "run_shutdown",
            "attempt_id": "att_shutdown",
        }
        event = {"action": "epic" if epic else "ticket", "operation": "cancel", "run_id": root}
        manual = {
            **identity,
            "id": identity["run_id"],
            "status": "running",
            "started_by": {"kind": "person", "id": "usr_operator"},
            "attempts": [{"id": identity["attempt_id"], "status": "running"}],
            "item": {"source": "manual", "event": {"type": "lap.automation.manual", "data": event}},
        }
        original = f.http.request.side_effect

        def request(method, path, *args, **kwargs):
            if method == "GET" and path == "/api/automations/" + identity["automation_id"]:
                return {"project_id": broker.config["project_id"], "status": "paused"}, {}
            if method == "GET" and path.endswith("/runs/" + identity["run_id"]):
                return copy.deepcopy(manual), {}
            return original(method, path, *args, **kwargs)

        f.http.request.side_effect = request

        def matches(snapshot, candidate=None):
            candidate = journal if candidate is None else candidate
            path = folder / "native.sqlite3"
            path.write_bytes(base64.b64decode(snapshot["journal"]))
            with closing(sqlite3.connect(path)) as database:
                before = tuple(candidate.connection.iterdump())
                result = recovery_matches(candidate, database, broker.config, f.http, snapshot)
                self.assertEqual(tuple(candidate.connection.iterdump()), before)
                return result

        record_request(journal, root, "cancel", identity, event)
        self.assertEqual(requested(journal, root)["mode"], "cancel")
        if epic:
            from collegium_pipeline.domain import PolicyError

            with self.assertRaises(PolicyError):
                engine.pause(root, False)
            with closing(Journal(":memory:")) as partial:
                journal.connection.backup(partial.connection)
                partial.record(root, "manual_shutdown", {"mode": "cancel", "scope_root": root})
                self.assertFalse(matches(value, partial))
        self.assertTrue(matches(value))  # Loss after authenticated request, before fence.
        manual["started_by"]["kind"] = "agent"
        self.assertFalse(matches(value))
        manual["started_by"]["kind"] = "person"
        if not epic and not other_root:
            # A recovery tick may publish the authenticated request before the fence.
            journal.checkpoint({"kind": "tick", "run_id": root})
            _, value = f.source_checkpoints.get()
        before_posts = len(posts)
        hook = journal.before_effect

        def cut_opening(operation):
            self.assertIsNotNone(requested(journal, root))
            raise OSError("opening checkpoint unavailable")

        with patch.object(journal, "before_effect", cut_opening):
            with self.assertRaises(CheckpointError):
                run(journal, broker.config, f.http, folder, root, "cancel", engine=engine)
        for _ in range(2):
            self.assertTrue(matches(value))
        self.assertEqual(len(posts), before_posts)
        self.assertEqual(native.mutations, 0)
        journal.checkpoint({"kind": "tick", "run_id": root})
        result = run(journal, broker.config, f.http, folder, root, "cancel", engine=engine)
        self.assertEqual(result["state"], "cancelled")
        _, settled = f.source_checkpoints.get()
        phases = [e["data"] for e in journal.events(root) if e["kind"] == "manual_shutdown_phase"]
        self.assertEqual(phases[-1]["stage"], "settle")
        with patch.object(journal, "before_effect", cut_opening):
            with self.assertRaises(CheckpointError):
                run(journal, broker.config, f.http, folder, root, "cancel", engine=engine)
        self.assertTrue(matches(settled))
        self.assertIs(journal.before_effect, hook)

    def test_refresh_cancel_opening_cut_replays_original_control_and_graph_fence(self):
        self.check_refresh_cancel_opening_cut()

    def test_refresh_stop_recovery_rejects_a_native_person_event_with_a_stale_preview(self):
        self.check_refresh_cancel_opening_cut(stale=True)

    def test_refresh_cancel_carried_from_historical_publisher_and_binding(self):
        self.check_refresh_cancel_opening_cut(carried=True)

    def check_refresh_cancel_opening_cut(self, *, stale=False, carried=False):
        import base64
        import copy
        import json
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch

        from collegium_pipeline.domain import digest
        from collegium_pipeline.epics import Epics
        from collegium_pipeline.shutdown import record_request, recovery_matches, run
        from collegium_pipeline.store import CheckpointError

        control_files = {"control/entry.py": "original control service fixture"}
        owner = "aut_" + "d" * 32
        binding = {
            "owner": owner,
            "automation_id": "aut_control",
            "name": "pipeline-live-control-v1",
            "files_digest": digest(control_files),
        }
        current_binding = (
            {
                **binding,
                "files_digest": digest({"control/entry.py": "new version"}),
            }
            if carried
            else binding
        )
        f, journal, root, _, posts, native, broker, context = self.setup_broker(
            epic=True,
            source_version=3 if carried else 1,
            source_files={
                "source.py": "service source",
                "controller/control-plane.json": json.dumps(current_binding),
            },
        )
        self.assertEqual(broker.config["recovery_store"]["owner"], owner)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        engine = Epics(broker.config, journal, None, f.http, folder)
        identity = {k: context.client.writer[k] for k in ("automation_id", "run_id", "attempt_id")}
        control_identity = {
            "automation_id": "aut_control",
            "run_id": "run_request",
            "attempt_id": "att_request",
        }
        control_event = {"action": "delivery-control", "operation": "cancel", "run_id": root}
        refresh = {
            "action": "epic",
            "operation": "refresh-final-target",
            "profile": "epic-template",
            "run_id": root,
            "hold_digest": "a" * 64,
            "source_head": "b" * 40,
            "target_head": "c" * 40,
        }

        hold = {"observed_target": refresh["target_head"], "reason": "Target changed"}
        refresh["hold_digest"] = digest(hold)
        doc = engine.load(root)
        doc.update(
            paused=True,
            state="waiting_final_target_refresh",
            integration_head=refresh["source_head"],
            finalization_hold=hold,
        )
        engine.save(root, doc)

        if stale:
            refresh["source_head"] = "d" * 40

        def manual(who, event, version):
            return {
                "id": who["run_id"],
                "automation_id": who["automation_id"],
                "status": "running",
                "code_ref": version,
                "started_by": {"kind": "person", "id": "usr_operator"},
                "attempts": [{"id": who["attempt_id"], "n": 1, "status": "running"}],
                "item": {
                    "source": "manual",
                    "event": {"type": "lap.automation.manual", "data": event},
                },
            }

        source_run, control_run = (
            manual(identity, refresh, "v3" if carried else "v1"),
            manual(control_identity, control_event, "v2"),
        )
        publisher = (
            {**identity, "run_id": "run_oldpublisher", "attempt_id": "att_oldpublisher"}
            if carried
            else identity
        )
        publisher_run = manual(
            publisher,
            {"action": "epic", "operation": "resume", "profile": "epic-template", "run_id": root},
            "v1",
        )
        publisher_run["status"] = "succeeded"
        publisher_run["attempts"][0]["status"] = "succeeded"
        original = f.http.request.side_effect

        def request(method, path, *args, **kwargs):
            if carried and method == "GET":
                if path.endswith("/runs/" + publisher["run_id"]):
                    return copy.deepcopy(publisher_run), {}
                if path == "/api/automations/" + owner + "/code?version=1":
                    return {
                        "current": {
                            "version": 1,
                            "files": {
                                "source.py": "original publisher",
                                "controller/control-plane.json": json.dumps(binding),
                            },
                        }
                    }, {}
            if method == "GET" and path == "/api/automations/aut_control":
                return {"project_id": broker.config["project_id"], "status": "paused"}, {}
            if method == "GET" and path.endswith("/runs/" + identity["run_id"]):
                return copy.deepcopy(source_run), {}
            if method == "GET" and path == "/api/automations/aut_control/runs/run_request":
                return copy.deepcopy(control_run), {}
            if method == "GET" and path == "/api/automations/aut_control/code?version=2":
                return {"current": {"version": 2, "files": control_files}}, {}
            if method == "GET" and path == "/api/automations/aut_control/code":
                return {"current": {"version": 3, "files": {"control/entry.py": "new version"}}}, {}
            return original(method, path, *args, **kwargs)

        f.http.request.side_effect = request
        journal.checkpoint({"kind": "tick", "run_id": root})
        _, snapshot = f.source_checkpoints.get()
        record_request(
            journal,
            root,
            "cancel",
            control_identity,
            control_event,
            binding=binding,
            source_identity=publisher,
        )
        stop = {
            "event": refresh,
            "identity": identity,
            "mode": "cancel",
            "control": current_binding,
        }
        before_posts = len(posts)
        with patch.object(
            journal, "before_effect", side_effect=OSError("opening checkpoint unavailable")
        ):
            with self.assertRaises(CheckpointError):
                run(
                    journal,
                    broker.config,
                    f.http,
                    folder,
                    root,
                    "cancel",
                    engine=engine,
                    target_stop=stop,
                )
        path = folder / "refresh-native.sqlite3"
        path.write_bytes(base64.b64decode(snapshot["journal"]))
        with closing(sqlite3.connect(path)) as database:
            before = tuple(journal.connection.iterdump())
            for _ in range(2):
                self.assertEqual(
                    recovery_matches(journal, database, broker.config, f.http, snapshot), not stale
                )
                self.assertEqual(tuple(journal.connection.iterdump()), before)
            source_run["started_by"]["kind"] = "agent"
            self.assertFalse(recovery_matches(journal, database, broker.config, f.http, snapshot))
        self.assertEqual(len(posts), before_posts)
        self.assertEqual(native.mutations, 0)
        events = journal.events(root)
        self.assertEqual(sum(e["kind"] == "epic_target_control_stop" for e in events), 1)

    def test_staged_reserve_phase_recovery_needs_no_submission_or_grant(self):
        import base64
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch

        from collegium_pipeline.shutdown import recovery_matches
        from scripts.aggregate import bindings

        f, journal, root, flow, posts, native, broker, _ = self.setup_broker()
        journal.checkpoint({"kind": "tick", "run_id": root})
        job = journal.admit(
            Task("text", root + ":0:planning:0", "org/repo", "Plan", "Reserve"),
            journal.get(root)["config_digest"],
            purpose="delivery_worker",
        )
        journal.checkpoint({"kind": "tick", "run_id": root})
        _, snapshot = f.source_checkpoints.get()

        class ProcessLoss(BaseException):
            pass

        with patch.object(bindings, "durable_tick", side_effect=ProcessLoss):
            with self.assertRaises(ProcessLoss):
                flow.ensure_job(root, job, "work")
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "native.sqlite3"
        path.write_bytes(base64.b64decode(snapshot["journal"]))
        before = tuple(journal.connection.iterdump())
        with closing(sqlite3.connect(path)) as database:
            self.assertTrue(recovery_matches(journal, database, broker.config, f.http, snapshot))
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(posts, [])
        self.assertEqual(native.mutations, 0)

    def test_acked_reserve_denial_generation_cut_recovers_without_retirement(self):
        import base64
        import json
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch

        from collegium_pipeline.shutdown import recovery_matches
        from scripts.aggregate import bindings, job_settlement

        f, journal, root, flow, posts, native, broker, _ = self.setup_broker(
            first_denial="aggregate_admission_exhausted"
        )
        job = journal.admit(
            Task("text", root + ":0:planning:0", "org/repo", "Plan", "Reserve"),
            journal.get(root)["config_digest"],
            purpose="delivery_worker",
        )
        journal.checkpoint({"kind": "tick", "run_id": root})
        saved = []
        original = bindings.durable_tick

        class ProcessLoss(BaseException):
            pass

        def checkpoint(owner, target, identity):
            if any(e["kind"] == "aggregate_admission_generation" for e in journal.events(root)):
                saved.append(f.source_checkpoints.get()[1])
                raise ProcessLoss()
            return original(owner, target, identity)

        with patch.object(bindings, "durable_tick", side_effect=checkpoint):
            with self.assertRaises(ProcessLoss):
                for _ in range(12):
                    flow.ensure_job(root, job, "work")
        self.assertEqual(len(saved), 1)
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "native.sqlite3"
        path.write_bytes(base64.b64decode(saved[0]["journal"]))
        before = tuple(journal.connection.iterdump())
        count = len(posts)
        with closing(sqlite3.connect(path)) as database:
            self.assertFalse(
                database.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='aggregate_unsubmitted_requests'"
                ).fetchone()
            )
            for _ in range(2):
                self.assertTrue(
                    recovery_matches(journal, database, broker.config, f.http, saved[0])
                )
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(len(posts), count)
        self.assertEqual(native.mutations, 0)
        for _ in range(12):
            if job_settlement.finish_root(flow, root)["state"] == "ready":
                break
        else:
            self.fail("Reserve did not settle")
        requests = [p["data"]["request"] for p in posts if p["data"]["operation"] == "command"]
        self.assertEqual(len(requests), 2)
        self.assertNotEqual(requests[0]["id"], requests[1]["id"])
        phase = json.loads(
            journal.connection.execute(
                "SELECT document FROM aggregate_admission_steps WHERE root=? AND key='reserve'",
                (root,),
            ).fetchone()[0]
        )
        self.assertEqual(phase["generation"], 1)

    def test_held_accounting_checkpoint_cut_recovers_without_authorizing_readiness(self):
        self.check_accounting_checkpoint_cut()

    def test_retained_reservation_checkpoint_cut_recovers_without_releasing_capacity(self):
        self.check_accounting_checkpoint_cut(ready=True)

    def check_accounting_checkpoint_cut(self, *, ready=False):
        import base64
        import contextlib
        import io
        import json
        import sqlite3
        from unittest.mock import patch

        from collegium_pipeline.shutdown import recovery_matches
        from collegium_pipeline.store import CheckpointError, Journal
        from collegium_pipeline.ticket_cloud import record_resource_status

        f, journal, root, flow, posts, native, broker, context = self.setup_broker()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pool = NativeJobs(broker.config, journal, f.http, Artifacts(folder))
        context.initialize(pool)
        job = journal.admit(
            Task("text", root + ":0:planning:0", "org/repo", "Plan", "Service reservation"),
            journal.get(root)["config_digest"],
            purpose="delivery_worker",
        )
        if ready:
            step = flow._step

            class ProcessLoss(BaseException):
                pass

            def before_prepare(owner, key, command, **kwargs):
                if key.startswith("prepare:"):
                    raise ProcessLoss()
                return step(owner, key, command, **kwargs)

            with patch.object(flow, "_step", before_prepare):
                for _ in range(16):
                    try:
                        flow.ensure_job(root, job, "work")
                    except ProcessLoss:
                        break
                else:
                    self.fail("Did not reach original reserve ACK")
        else:
            self.assertEqual(flow.ensure_job(root, job, "work")["state"], "held")
        result = pool.flush_resources(root)
        self.assertEqual(result["state"], "ready" if ready else "held")
        if ready:
            self.assertTrue(result["reservation_retained"])
        _, snapshot = f.source_checkpoints.get()
        before_posts = len(posts)
        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch.object(journal, "before_effect", side_effect=OSError("status checkpoint cut")),
            self.assertRaises(CheckpointError),
        ):
            record_resource_status(journal, root, result)
        path = folder / "resource-native.sqlite3"
        path.write_bytes(base64.b64decode(snapshot["journal"]))
        with contextlib.closing(sqlite3.connect(path)) as database:
            before = tuple(journal.connection.iterdump())
            for _ in range(2):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertTrue(
                        recovery_matches(journal, database, broker.config, f.http, snapshot)
                    )
                self.assertNotIn("COLLEGIUM_RESOURCE_PROGRESS", output.getvalue())
                self.assertEqual(tuple(journal.connection.iterdump()), before)
            if not ready:
                altered = Journal(":memory:")
                try:
                    journal.connection.backup(altered.connection)
                    row = altered.connection.execute(
                        "SELECT sequence,data FROM events WHERE run_id=? "
                        "AND kind='resource_settlement'",
                        (root,),
                    ).fetchone()
                    data = {**json.loads(row[1]), "state": "ready", "reason": None}
                    altered.connection.execute(
                        "UPDATE events SET data=? WHERE sequence=?", (json.dumps(data), row[0])
                    )
                    altered.connection.commit()
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertFalse(
                            recovery_matches(altered, database, broker.config, f.http, snapshot)
                        )
                finally:
                    altered.close()
        self.assertEqual(len(posts), before_posts)
        self.assertEqual(native.mutations, 0)

    def test_epic_parent_and_child_close_status_recover_without_a_new_shutdown_tick(self):
        import base64
        import json
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch

        import test_aggregate_client_hold as source_fixture

        from collegium_pipeline.epics import Epics
        from collegium_pipeline.shutdown import recovery_matches, run
        from collegium_pipeline.store import CheckpointError
        from collegium_pipeline.ticket_cloud import record_resource_status

        original_policy = source_fixture.policy

        def epic_policy():
            value = original_policy()
            value["ceilings"]["epic:*"] = dict(value["ceilings"]["global"])
            return value

        # Declare the epic domain before the fixture issues its first authority receipt.
        with patch.object(source_fixture, "policy", side_effect=epic_policy):
            f, journal, root, _, posts, native, broker, context = self.setup_broker(epic=True)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        engine = Epics(broker.config, journal, None, f.http, folder)
        child = next(iter(engine.load(root)["nodes"].values()))["run_id"]
        context.prepare_root(child)
        for owner in (root, child):
            plan = json.loads(
                journal.connection.execute(
                    "SELECT document FROM aggregate_admission_roots WHERE root=?", (owner,)
                ).fetchone()[0]
            )
            for _ in range(12):
                result = context.flow._step(
                    owner, "reserve", context.flow._command("reserve", request=plan["reservation"])
                )
                if result["state"] == "ready":
                    break
            else:
                self.fail(str(result))
        run(journal, broker.config, f.http, folder, root, "cancel", engine=engine)
        for owner in (root, child):
            for _ in range(12):
                result = context.flow.finish_root(owner, close=True)
                if (
                    result["state"] == "ready"
                    and result.get("result", {}).get("status") == "prepared"
                ):
                    break
            else:
                self.fail(str(result))
            _, snapshot = f.source_checkpoints.get()
            before_posts = len(posts)
            with patch.object(
                journal, "before_effect", side_effect=OSError("resource checkpoint unavailable")
            ):
                with self.assertRaises(CheckpointError):
                    record_resource_status(journal, owner, {"state": "ready", "root_closed": True})
            path = folder / "resource-native.sqlite3"
            path.write_bytes(base64.b64decode(snapshot["journal"]))
            with closing(sqlite3.connect(path)) as database:
                before = tuple(journal.connection.iterdump())
                with patch(
                    "collegium_pipeline.shutdown._settle",
                    side_effect=AssertionError("No shutdown replay for a pure close"),
                ):
                    self.assertTrue(
                        recovery_matches(journal, database, broker.config, f.http, snapshot)
                    )
                self.assertEqual(tuple(journal.connection.iterdump()), before)
            self.assertEqual(len(posts), before_posts)
            journal.checkpoint({"kind": "tick", "run_id": owner})
        self.assertEqual(native.mutations, 0)

    def test_one_manual_shutdown_settles_unattempted_prompt_and_closes_actual_root(self):
        self.check_unattempted_shutdown()

    def test_unattempted_absence_ack_survives_final_checkpoint_failure(self):
        self.check_unattempted_shutdown(checkpoint_cut=True)

    def test_one_manual_drain_settles_unattempted_prompt_and_closes_actual_root(self):
        self.check_unattempted_shutdown(mode="drain")

    def test_lost_session_reply_can_retire_after_shutdown_without_a_new_session(self):
        self.check_unattempted_shutdown(lost_session_reply=True)

    def test_refused_session_create_settles_local_and_shared_shutdown(self):
        self.check_unattempted_shutdown(refused_session=True)

    def test_close_ack_survives_resource_checkpoint_failure(self):
        self.check_unattempted_shutdown(accounting_cut=True)

    def check_unattempted_shutdown(
        self,
        *,
        checkpoint_cut=False,
        mode="cancel",
        lost_session_reply=False,
        refused_session=False,
        accounting_cut=False,
    ):
        import contextlib
        import copy
        import io
        import json
        from dataclasses import asdict
        from unittest.mock import patch

        from collegium_pipeline.domain import select_model
        from collegium_pipeline.platform import WorkerBinding, agent_digest
        from collegium_pipeline.transport import RemoteError as PlatformRemoteError
        from scripts.aggregate import state_file, worker_http
        from scripts.aggregate.transport import RemoteError

        selection = select_model("planner")
        agent = {
            "id": "agent_service",
            "project_id": "prj_" + "e" * 32,
            "runtime": "aranarium-aws",
            "model": "openai/" + selection.model,
            "config": {"effort": selection.effort},
        }
        binding = WorkerBinding(
            agent["id"],
            agent["project_id"],
            agent["runtime"],
            "env_service",
            agent["model"],
            selection,
            agent_digest(agent),
        )
        f, journal, root, _, posts, native, broker, context = self.setup_broker(
            workers={"planner": asdict(binding)}
        )
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        before = f.http.request.side_effect
        worker_posts, sessions = [], []

        def request(method, path, payload=None, **kwargs):
            if method == "GET" and path == "/api/agents/agent_service":
                if (
                    refused_session
                    and journal.connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='aggregate_permit_consumptions'"
                    ).fetchone()
                ):
                    return {**agent, "config": {"changed": True}}, {}
                return copy.deepcopy(agent), {}
            if method == "GET" and path.startswith("/session?project_id="):
                return copy.deepcopy(sessions), {}
            if method == "GET" and path == "/session/ses_unattempted/runtime_events/list":
                return {"has_more": False, "data": []}, {}
            if method == "POST" and path == "/session":
                worker_posts.append(path)
                if refused_session:
                    self.fail("The before-POST guard must prevent native session creation")
                sessions.append(
                    {**payload, "id": "ses_unattempted", "project_id": agent["project_id"]}
                )
                if lost_session_reply:
                    raise RemoteError("accepted session response lost", unknown_outcome=True)
                return {"id": "ses_unattempted"}, {}
            if method == "POST" and path.startswith("/session/"):
                self.fail("No prompt or interrupt is needed for an unattempted prompt")
            return (
                before(method, path, payload, **kwargs)
                if payload is not None
                else before(method, path, **kwargs)
            )

        f.http.request.side_effect = request
        self.enterContext(patch.object(worker_http, "JsonHttp", return_value=f.http))
        pool = NativeJobs(broker.config, journal, f.http, Artifacts(folder))
        route = context.initialize(pool)
        job = journal.admit(
            Task("text", root + ":0:planning:0", "org/repo", "Service", "No prompt"),
            journal.get(root)["config_digest"],
            purpose="delivery_worker",
        )
        checkpoint = journal.checkpoint

        class ProcessLoss(BaseException):
            pass

        def cut(operation):
            if operation["kind"] == "prompt":
                raise ProcessLoss()
            return checkpoint(operation)

        with patch.object(journal, "checkpoint", cut):
            for _ in range(24):
                try:
                    route.dispatch(
                        journal,
                        job,
                        journal.get(job)["version"],
                        binding=binding,
                        selection=selection,
                        prompt="No first prompt",
                        execution_enabled=True,
                    )
                except ProcessLoss:
                    break
                except Denied:
                    self.assertTrue(refused_session)
                    break
                except PlatformRemoteError:
                    self.assertTrue(lost_session_reply or refused_session)
                    break
            else:
                self.fail("Worker did not reach the pre-prompt cut")
        self.assertEqual(worker_posts, [] if refused_session else ["/session"])
        self.assertFalse(
            any(
                e["kind"] in {"effect_attempt", "effect_not_started"}
                and e["data"].get("operation", {}).get("kind") == "prompt"
                for e in journal.events(job)
            )
        )
        driver = Delivery(broker.config, journal, broker, f.http, folder, workers=pool)

        class Mailbox:
            sent = False

            def exchange(self, *args):
                if not self.sent:
                    self.sent = True
                    return mode
                return None

        waits = []

        def pause(seconds):
            waits.append(seconds)
            if len(waits) > 24:
                self.fail("Shutdown did not settle: " + str(journal.events(root)[-5:]))

        if checkpoint_cut or accounting_cut:
            import base64
            import sqlite3

            from collegium_pipeline.shutdown import recovery_matches, snapshot
            from collegium_pipeline.store import CheckpointError

            hook = journal.before_effect

            def cut_final(operation):
                closed = any(
                    e["kind"] == "resource_settlement" and e["data"].get("root_closed") is True
                    for e in journal.events(root)
                )
                if (
                    closed
                    if accounting_cut
                    else (snapshot(journal, root) or {}).get("state") == "cancelled"
                ):
                    raise OSError("shutdown checkpoint not published")
                return hook(operation)

            with (
                patch.object(journal, "before_effect", cut_final),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(CheckpointError):
                    drive(driver, journal, root, control=Mailbox(), pause=pause)
            checkpoint_id, value = f.source_checkpoints.get()
            before_recovery = tuple(journal.connection.iterdump())
            native_path = folder / "signed-absence-snapshot.sqlite3"
            native_path.write_bytes(base64.b64decode(value["journal"]))
            native_db = sqlite3.connect(native_path.as_uri() + "?mode=ro&immutable=1", uri=True)
            self.addCleanup(native_db.close)
            for _ in range(2):
                self.assertTrue(recovery_matches(journal, native_db, broker.config, f.http, value))
                self.assertEqual(tuple(journal.connection.iterdump()), before_recovery)
        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(driver, journal, root, control=Mailbox(), pause=pause)
        self.assertEqual(result["state"], "cancelled" if mode == "cancel" else "drained")
        self.assertTrue(result["resources"]["root_closed"])
        self.assertIsNone(journal.get(job)["pending_intent"])
        receipt = next(e["data"] for e in journal.events(job) if e["kind"] == "worker_drained")
        self.assertIn("absence_request", receipt)
        self.assertEqual(receipt["observed_tokens"], 0)
        self.assertFalse(
            any(
                e["kind"] in {"effect_attempt", "effect_not_started"}
                and e["data"].get("operation", {}).get("kind") == "prompt"
                for e in journal.events(job)
            )
        )
        _, parts = state_file._frame(f.blob)
        snapshot = json.loads(parts["checkpoint"])["body"]["snapshot"]
        authority_job = next(row for row in snapshot["authority_jobs"] if row[2] == job)
        self.assertEqual((int(authority_job[5]), authority_job[6]), (0, 4))
        self.assertEqual(next(row[2] for row in snapshot["authority_roots"] if row[0] == root), 1)
        count = len(posts)
        with contextlib.redirect_stdout(io.StringIO()):
            again = drive(driver, journal, root, control=Mailbox(), pause=pause)
        self.assertEqual(again["state"], "cancelled" if mode == "cancel" else "drained")
        self.assertTrue(again["resources"]["root_closed"])
        self.assertEqual(len(posts), count)
        self.assertEqual(worker_posts, [] if refused_session else ["/session"])
        self.assertEqual(native.mutations, 0)
        self.assertEqual(sum(e["kind"] == "worker_drained" for e in journal.events(job)), 1)
        operations = [
            p["data"]["request"]["command"]["operation"]
            for p in posts
            if p["data"]["operation"] == "command"
        ]
        self.assertEqual(operations.count("absent_job"), 1)
        self.assertEqual(operations.count("close"), 1)

    def test_cancel_and_drain_before_first_dispatch_finish_without_registration(self):
        f, journal, _, _, posts, native, broker, context = self.setup_broker()
        for mode in ("cancel", "drain"):
            with self.subTest(mode=mode):
                root = journal.admit(
                    Task("text", "unused-" + mode, "org/repo", "Unused", "No dispatch"),
                    config_digest(broker.config),
                )
                folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
                pool = NativeJobs(broker.config, journal, f.http, Artifacts(folder))
                route = context.initialize(pool)
                driver = Delivery(
                    broker.config,
                    journal,
                    NativeGithubApp(broker.config, f.http, journal, root),
                    f.http,
                    folder,
                    workers=pool,
                )

                class Mailbox:
                    calls = 0

                    def __init__(self, mode):
                        self.mode = mode

                    def exchange(self, *args):
                        self.calls += 1
                        return self.mode if self.calls == 1 else None

                before = len(posts)
                result = drive(driver, journal, root, control=Mailbox(mode), pause=lambda _: None)
                self.assertIn(result["state"], {"cancelled", "drained"})
                self.assertEqual(
                    route.finish_root(root),
                    {"state": "ready", "configured": True, "reason": "shutdown_without_admission"},
                )
                self.assertIsNone(
                    journal.connection.execute(
                        "SELECT 1 FROM aggregate_admission_roots WHERE root=?", (root,)
                    ).fetchone()
                )
                self.assertEqual(len(posts), before)
                self.assertEqual(native.mutations, 0)
                # Missing registration is not permission to hide an uncertain launch.
                journal.record(root, "dispatch_intent", {"intent": "uncertain-original"})
                with self.assertRaises(Denied):
                    route.finish_root(root)
                self.assertEqual(len(posts), before)

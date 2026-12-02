import contextlib
import copy
import io
import json
import unittest
from unittest.mock import Mock, patch

import test_epics

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_drive import drive, snapshot
from collegium_pipeline.operator import event_for


class Mailbox:
    def __init__(self, mode=lambda: None):
        self.mode = mode
        self.snapshots = []

    def exchange(self, journal, root):
        self.snapshots.append(copy.deepcopy(self.snapshotter()))
        return self.mode()


class EpicDriveTests(unittest.TestCase):
    def setUp(self):
        self.f = test_epics.EpicTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.f.admit()

    def test_one_start_drives_independent_children_to_reviewed_pr_and_stops_for_external_merge(
        self,
    ):
        mailbox = Mailbox()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            result = drive(
                self.f.engine,
                self.f.root,
                native_run="run_test",
                control=mailbox,
                pause=lambda _: None,
            )
        self.assertEqual(result["state"], "awaiting_external_merge")
        self.assertEqual(result["nodes"]["A"]["state"], "awaiting_merge")
        self.assertEqual(result["nodes"]["B"]["state"], "awaiting_merge")
        self.assertEqual(result["nodes"]["C"]["state"], "queued")
        self.assertIsNone(
            self.f.engine.driver(result["nodes"]["C"]["run_id"])._load(
                result["nodes"]["C"]["run_id"]
            )
        )
        count = self.f.http.created
        with contextlib.redirect_stdout(io.StringIO()):
            repeated = drive(
                self.f.engine,
                self.f.root,
                native_run="run_test",
                control=mailbox,
                pause=lambda _: None,
            )
        self.assertEqual(repeated["run_id"], self.f.root)
        self.assertEqual(self.f.http.created, count)
        self.assertIn("COLLEGIUM_DELIVERY_PROGRESS=", output.getvalue())
        self.assertTrue(all("graph" not in s for s in mailbox.snapshots))

    def test_active_cancel_closes_all_children_and_prevents_replacement_workers(self):
        def running(packet, observed):
            self.f.scoped(packet, observed)
            if packet["stage"] == "planning":
                observed["turn"].update(status="running", finished_at=None)

        self.f.http.mutate = running
        original = self.f.http.request

        def request(method, path, *args, **kwargs):
            if path.startswith("/v1/sessions/"):
                turn = self.f.http.sessions[path.rsplit("/", 1)[1]]["observation"]["turn"]
                return {"turn_id": turn["id"], "status": turn["status"]}, None
            if path.endswith("/interrupt"):
                sid = path.split("/")[2]
                self.f.http.sessions[sid]["observation"]["turn"].update(
                    status="cancelled", finished_at="2026-12-02T12:00:00Z"
                )
                return None, None
            return original(method, path, *args, **kwargs)

        self.f.http.request = request
        mailbox = Mailbox(lambda: "cancel" if self.f.http.created >= 2 else None)
        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(
                self.f.engine,
                self.f.root,
                native_run="run_test",
                control=mailbox,
                pause=lambda _: None,
            )
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(self.f.http.created, 2)
        self.assertTrue(snapshot(self.f.engine, self.f.root)["shutdown"]["claims_released"])
        self.assertTrue(any(len(s["workers"]) == 2 for s in mailbox.snapshots))
        with contextlib.redirect_stdout(io.StringIO()):
            drive(
                self.f.engine,
                self.f.root,
                native_run="run_test",
                control=mailbox,
                pause=lambda _: None,
            )
        self.assertEqual(self.f.http.created, 2)

    def test_drain_keeps_native_owner_until_active_turns_settle(self):
        def running(packet, observed):
            self.f.scoped(packet, observed)
            observed["turn"].update(status="running", finished_at=None)

        self.f.http.mutate = running
        mailbox = Mailbox(lambda: "drain" if self.f.http.created >= 2 else None)
        waits = []

        def pause(seconds):
            waits.append(seconds)
            if any(s["state"] == "draining" for s in mailbox.snapshots):
                for row in self.f.http.sessions.values():
                    row["observation"]["turn"].update(
                        status="completed", finished_at="2026-12-02T12:00:00Z"
                    )

        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(
                self.f.engine, self.f.root, native_run="run_test", control=mailbox, pause=pause
            )
        self.assertEqual(result["state"], "drained")
        self.assertTrue(result["shutdown"]["claims_released"])
        self.assertTrue(waits)
        self.assertTrue(any(s["state"] == "draining" for s in mailbox.snapshots))
        self.assertEqual(self.f.http.created, 2)

    def test_later_person_resume_gets_its_own_window_but_restart_keeps_deadline(self):
        mailbox = Mailbox()
        with (
            patch("collegium_pipeline.epic_drive.time.time", return_value=1000),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            first = drive(
                self.f.engine,
                self.f.root,
                native_run="run_first",
                control=mailbox,
                pause=lambda _: None,
            )
        self.assertEqual(first["state"], "awaiting_external_merge")
        with (
            patch("collegium_pipeline.epic_drive.time.time", return_value=100000),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(PolicyError, "settlement deadline"):
                drive(self.f.engine, self.f.root, native_run="run_first", control=mailbox)
            resumed = drive(
                self.f.engine,
                self.f.root,
                native_run="run_resume",
                control=mailbox,
                pause=lambda _: None,
            )
        self.assertEqual(resumed["state"], "awaiting_external_merge")
        starts = [
            e["data"] for e in self.f.journal.events(self.f.root) if e["kind"] == "epic_start"
        ]
        self.assertEqual([s["native_run"] for s in starts], ["run_first", "run_resume"])
        self.assertEqual(starts[0]["started_at"], 1000)
        self.assertEqual(starts[1]["started_at"], 100000)
        child = resumed["nodes"]["C"]["run_id"]
        deadlines = [
            e["data"]
            for e in self.f.journal.events(child)
            if e["kind"] == "manual_delivery_deadline"
        ]
        self.assertEqual([e["native_run"] for e in deadlines], ["run_first", "run_resume"])
        self.assertEqual([e["deadline"] for e in deadlines], [4600, 103600])

    def test_new_resume_renews_expired_active_child_without_replacement_turn(self):
        engine, root = self.f.engine, self.f.root
        child = engine.load(root)["nodes"]["A"]["run_id"]
        engine.capacity.activate(child, root)
        engine.driver(child).step(child, epic_owner=root, expected_base=self.f.base)
        previous = copy.deepcopy(engine.driver(child)._load(child))
        created = self.f.http.created
        engine.clock = lambda: 100000

        def advance(run):
            child_result = engine.driver(child).step(
                child, epic_owner=root, expected_base=self.f.base
            )
            self.assertNotEqual(child_result["state"], "blocked")
            doc = engine.load(run)
            doc["paused"] = True
            return engine.save(run, doc)

        with (
            patch.object(engine, "step", side_effect=advance),
            patch("collegium_pipeline.epic_drive.time.time", return_value=100000),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            drive(engine, root, native_run="run_resumed", control=Mailbox(), pause=lambda _: None)
            first = [
                e["data"]
                for e in self.f.journal.events(child)
                if e["kind"] == "manual_delivery_deadline"
            ]
            drive(engine, root, native_run="run_resumed", control=Mailbox(), pause=lambda _: None)
        again = [
            e["data"]
            for e in self.f.journal.events(child)
            if e["kind"] == "manual_delivery_deadline"
        ]
        self.assertEqual(first, again)
        self.assertEqual(first[0]["deadline"], 103600)
        self.assertEqual(self.f.http.created, created)
        current = engine.driver(child)._load(child)
        self.assertEqual(current["started_at"], previous["started_at"])
        self.assertEqual(current["head"], previous["head"])

    def test_cancel_arriving_with_final_boundary_snapshot_is_applied(self):
        mailbox = Mailbox()
        mailbox.mode = lambda: (
            "cancel"
            if any(s["state"] == "awaiting_external_merge" for s in mailbox.snapshots)
            else None
        )
        with contextlib.redirect_stdout(io.StringIO()):
            result = drive(
                self.f.engine,
                self.f.root,
                native_run="run_test",
                control=mailbox,
                pause=lambda _: None,
            )
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(result["shutdown"]["mode"], "cancel")
        self.assertTrue(result["shutdown"]["claims_released"])

    def test_no_channel_never_dispatches_and_operator_keeps_legacy_semantics(self):
        with self.assertRaisesRegex(PolicyError, "independent control"):
            drive(self.f.engine, self.f.root, native_run="run_test", control=None)
        self.assertEqual(self.f.http.created, 0)
        self.assertEqual(
            event_for("start", "epic", payload=self.f.graph, profile="epic-execution")["operation"],
            "start",
        )
        self.assertEqual(
            event_for("start", "epic", jira="EP-1", profile="epic-execution")["operation"],
            "start-jira",
        )
        self.assertEqual(
            event_for("start", "epic", payload=self.f.graph, profile="epic-integration")[
                "operation"
            ],
            "prepare",
        )

    def test_execution_profile_inherits_artifacts_and_quality_without_changing_parent(self):
        from pathlib import Path

        # The builder compiles the artifact patch against its working-quality parent.
        from collegium_pipeline.config import load_config
        from collegium_pipeline.epic_drive import settings

        parent = load_config(
            ".github/lap/collegium-pipeline-dev/controller/working-artifacts-settings.json"
        )
        before = copy.deepcopy(parent)
        definition = json.loads(Path("config/dev/epic-delivery.json").read_text())
        policy = json.loads(Path("config/dev/epic-execution.json").read_text())
        compiled = settings(parent, definition, policy)
        self.assertEqual(parent, before)
        self.assertEqual(compiled["validation_commands"], parent["validation_commands"])
        self.assertTrue(compiled["candidate_export"])
        self.assertFalse(compiled["execution_enabled"] or compiled["broker_enabled"])
        self.assertEqual(compiled["epic_delivery"]["child_merges"], "external_reviewed")
        with self.assertRaises(PolicyError):
            settings({**parent, "candidate_export": None}, definition, policy)

    def test_native_entry_requires_a_paused_person_request_without_changing_emergency_flags(self):
        from test_epic_cloud import EpicCloudTests

        from collegium_pipeline.credentials import DEV_SERVER
        from collegium_pipeline.epic_cloud import dispatch

        f = EpicCloudTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.config.update(
            server=DEV_SERVER,
            epic_execution={
                "schema_version": "epic-execution/v1",
                "parent_profile": "working-artifacts",
            },
        )
        event = {
            "action": "epic",
            "operation": "start",
            "graph": f.fixture.graph,
            "profile": "epic-execution",
        }
        native = {
            "id": "run_test",
            "automation_id": "aut_test",
            "status": "running",
            "started_by": {"kind": "person", "id": "usr_test"},
            "attempts": [{"id": "att_test", "status": "running", "n": 1}],
            "item": {"source": "manual", "event": {"type": "lap.automation.manual", "data": event}},
        }

        def request(method, path, *args, **kwargs):
            self.assertEqual(method, "GET")
            return (
                native
                if "/runs/" in path
                else {"status": "paused", "project_id": f.config["project_id"]}
            ), {}

        f.http.request.side_effect = request

        def run(engine, root, **kwargs):
            self.assertTrue(engine.config["execution_enabled"])
            return {"run_id": root, **engine.load(root)}

        with (
            patch("collegium_pipeline.epic_cloud.Checkpoints"),
            patch("collegium_pipeline.epic_cloud.WriteAhead"),
            patch("collegium_pipeline.epic_drive.drive", side_effect=run),
            patch("collegium_pipeline.control_plane.channel", return_value=Mock()),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(
                dispatch(
                    event,
                    f.state,
                    f.config,
                    f.environ,
                    f.http,
                    f.hooks,
                    state_config_path=f.state / "control.json",
                ),
                0,
            )
        self.assertFalse(f.config["execution_enabled"] or f.config["broker_enabled"])
        native["started_by"]["kind"] = "service"
        with self.assertRaisesRegex(PolicyError, "person-started"):
            dispatch(
                event,
                f.state,
                f.config,
                f.environ,
                f.http,
                f.hooks,
                state_config_path=f.state / "control.json",
            )

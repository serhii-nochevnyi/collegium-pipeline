import contextlib
import copy
import io
import json
import unittest
from unittest.mock import Mock, patch

import test_epics

from collegium_pipeline.domain import AdmissionHeld, PolicyError
from collegium_pipeline.epic_drive import drive, snapshot
from collegium_pipeline.operator import event_for, summarize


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

    def test_template_window_drives_real_child_deadlines_without_changing_git_ttl_setting(self):
        fixture = test_epics.EpicTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.config["epic_execution"] = {"observation_window_seconds": 6600}
        fixture.engine = fixture.new_engine()
        fixture.admit()
        with (
            patch("collegium_pipeline.epic_drive.time.time", return_value=1000),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = drive(
                fixture.engine,
                fixture.root,
                native_run="run_extended",
                control=Mailbox(),
                pause=lambda _: None,
            )
        self.assertEqual(result["state"], "awaiting_external_merge")
        child = result["nodes"]["C"]["run_id"]
        deadlines = [
            e["data"]
            for e in fixture.journal.events(child)
            if e["kind"] == "manual_delivery_deadline"
        ]
        self.assertEqual(deadlines[0]["deadline"], 7600)
        self.assertEqual(fixture.engine.config.get("max_delivery_seconds", 3600), 3600)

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

    def test_held_broker_admission_keeps_one_start_in_the_mailbox_loop(self):
        mailbox = Mailbox()
        original = self.f.engine.step
        held = []

        def step(root):
            if len(held) < 3:
                held.append(root)
                raise AdmissionHeld("original broker admission pending")
            return original(root)

        with (
            patch.object(self.f.engine, "step", side_effect=step),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = drive(
                self.f.engine,
                self.f.root,
                native_run="run_held",
                control=mailbox,
                pause=lambda _: None,
            )
        self.assertEqual(result["state"], "awaiting_external_merge")
        self.assertEqual(held, [self.f.root] * 3)
        self.assertGreater(len(mailbox.snapshots), 3)
        self.assertEqual(
            len([e for e in self.f.journal.events(self.f.root) if e["kind"] == "epic_start"]),
            1,
        )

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
            expired = drive(self.f.engine, self.f.root, native_run="run_first", control=mailbox)
            self.assertTrue(expired["paused"])
            self.assertEqual(expired["observation_window"]["state"], "exhausted")
            self.f.engine.pause(self.f.root, False)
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

    def test_expired_window_preserves_workers_and_resumes_same_graph_with_a_new_window(self):
        engine, root = self.f.engine, self.f.root

        def running(packet, observed):
            self.f.scoped(packet, observed)
            observed["turn"].update(status="running", finished_at=None)

        self.f.http.mutate = running
        ticks = [0]
        mailbox = Mailbox()
        with (
            patch("collegium_pipeline.epic_drive.time.time", return_value=1000),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            first = drive(
                engine,
                root,
                native_run="run_window",
                control=mailbox,
                clock=lambda: ticks[0],
                pause=lambda _: ticks.__setitem__(0, 3721),
            )
        self.assertEqual(first["state"], "paused")
        self.assertTrue(first["paused"])
        self.assertNotIn("shutdown", first)
        self.assertEqual(first["observation_window"]["required_action"], "resume")
        self.assertEqual(first["observation_window"]["deadline"], 4600)
        before = snapshot(engine, root)
        self.assertEqual(len(before["workers"]), 2)
        self.assertEqual(self.f.http.created, 2)
        self.assertIsNone(before["shutdown"])
        self.assertEqual(before["nodes"]["C"]["state"], "queued")
        self.assertEqual(
            summarize({"result": first})["observation_window"], first["observation_window"]
        )
        self.assertTrue(all(w["pending"] for w in before["workers"]))
        for node in first["nodes"].values():
            self.assertFalse(
                any(e["kind"] == "manual_shutdown" for e in self.f.journal.events(node["run_id"]))
            )
        with patch("collegium_pipeline.epic_drive.time.time", return_value=5000):
            # The cloud resume entry may have unpaused before the same native
            # process restarts. An elapsed original window still admits nothing.
            engine.pause(root, False)
            repeated = drive(engine, root, native_run="run_window", control=Mailbox())
            self.assertTrue(repeated["paused"])
            self.assertEqual(repeated["observation_window"], first["observation_window"])
            self.assertEqual(self.f.http.created, 2)
        engine.pause(root, False)
        original_step = engine.step

        def observe_existing(owner):
            original_step(owner)
            engine.pause(owner, True)

        with (
            patch("collegium_pipeline.epic_drive.time.time", return_value=5000),
            patch.object(engine, "step", side_effect=observe_existing),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            resumed = drive(
                engine, root, native_run="run_resume", control=Mailbox(), pause=lambda _: None
            )
        self.assertEqual(resumed["run_id"], root)
        self.assertEqual(resumed["nodes"], first["nodes"])
        self.assertEqual(resumed["observation_window"]["state"], "active")
        self.assertEqual(resumed["observation_window"]["deadline"], 8600)
        self.assertEqual(self.f.http.created, 2)
        self.assertEqual(snapshot(engine, root)["workers"], before["workers"])

    def test_slow_tick_crossing_child_deadline_preserves_active_turns(self):
        self._check_slow_tick()

    def test_extended_window_slow_tick_preserves_active_turns(self):
        fixture = test_epics.EpicTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.config["epic_execution"] = {"observation_window_seconds": 6600}
        fixture.engine = fixture.new_engine()
        fixture.admit()
        self.f = fixture
        self._check_slow_tick(6600)

    def _check_slow_tick(self, window=3600):
        engine, root = self.f.engine, self.f.root
        ticks, wall, steps, aborts = [0], [1000], [], []

        def running(packet, observed):
            self.f.scoped(packet, observed)
            observed["turn"].update(status="running", finished_at=None)

        self.f.http.mutate = running
        original_step, original_request = engine.step, self.f.http.request
        engine.clock = lambda: wall[0]

        def request(method, path, *args, **kwargs):
            if path.endswith("/abort"):
                aborts.append(path)
            return original_request(method, path, *args, **kwargs)

        def slow_step(owner):
            steps.append(owner)
            if len(steps) == 2:
                wall[0] = 1000 + window + 1  # The tick began before expiry; children see it after.
            return original_step(owner)

        def pause(_):
            ticks[0] = window - 1 if len(steps) == 1 else window + 1

        with (
            patch.object(engine, "step", side_effect=slow_step),
            patch.object(self.f.http, "request", side_effect=request),
            patch("collegium_pipeline.epic_drive.time.time", side_effect=lambda: wall[0]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = drive(
                engine,
                root,
                native_run="run_window",
                control=Mailbox(),
                clock=lambda: ticks[0],
                pause=pause,
            )
        self.assertEqual(len(steps), 2)
        self.assertEqual(result["state"], "paused")
        self.assertEqual([result["nodes"][key]["state"] for key in "AB"], ["planning"] * 2)
        self.assertEqual(result["nodes"]["C"]["state"], "queued")
        self.assertEqual(self.f.http.created, 2)
        self.assertEqual(aborts, [])
        self.assertEqual(len(snapshot(engine, root)["workers"]), 2)

    def test_explicit_cancel_at_window_boundary_is_still_applied(self):
        ticks = [0]
        mailbox = Mailbox()
        mailbox.mode = lambda: (
            "cancel"
            if any(
                s.get("observation_window", {}).get("state") == "exhausted"
                for s in mailbox.snapshots
            )
            else None
        )
        with (
            patch.object(self.f.engine, "step", return_value=None),
            patch("collegium_pipeline.epic_drive.time.time", return_value=1000),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = drive(
                self.f.engine,
                self.f.root,
                native_run="run_window",
                control=mailbox,
                clock=lambda: ticks[0],
                pause=lambda _: ticks.__setitem__(0, 3601),
            )
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(result["shutdown"]["mode"], "cancel")
        self.assertTrue(result["shutdown"]["claims_released"])
        self.assertNotEqual(result["observation_window"].get("required_action"), "resume")
        self.assertEqual(result["observation_window"]["superseded_by"], "cancel")
        self.assertEqual(self.f.http.created, 0)

    def test_combined_admission_is_fenced_after_slow_provider_read_or_checkpoint(self):
        for slow_point in ("provider", "checkpoint"):
            with self.subTest(slow_point=slow_point):
                self._combined_admission_case(slow_point)

    def _combined_admission_case(self, slow_point):
        f = test_epics.EpicTests()
        f.setUp()
        try:
            f.merged_all()
            engine, root = f.engine, f.root
            ticks, wall = [0], [1000]
            engine.clock = lambda: wall[0]
            github = engine.github_factory(root)
            original_ref = github.ref
            created = f.http.created

            def expire():
                ticks[0], wall[0] = 3721, 5000

            def slow_ref(branch):
                result = original_ref(branch)
                if slow_point == "provider":
                    expire()
                return result

            def checkpoint(operation):
                if slow_point == "checkpoint" and operation["kind"] == "session_create":
                    expire()

            f.journal.before_effect = checkpoint
            with (
                patch.object(github, "ref", side_effect=slow_ref),
                patch("collegium_pipeline.epic_drive.time.time", side_effect=lambda: wall[0]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                result = drive(
                    engine,
                    root,
                    native_run="run_window",
                    control=Mailbox(),
                    clock=lambda: ticks[0],
                    pause=lambda _: None,
                )
            self.assertIs(f.journal.before_effect, checkpoint)
            self.assertEqual(result["state"], "paused")
            self.assertIsNone(result["validation"])
            self.assertTrue(all(n["state"] == "merged" for n in result["nodes"].values()))
            self.assertEqual(f.http.created, created)
            # The pending original intent can be resumed once, after an
            # explicit new window. It does not allocate another job.
            jobs = f.journal.connection.execute(
                "SELECT id FROM runs WHERE source_id LIKE ?", (root + ":epic:%:validating",)
            ).fetchall()
            self.assertEqual(len(jobs), 1)
            f.journal.before_effect = None
            from collegium_pipeline.recovery import reconcile_existing

            original_request = f.http.request
            created_metadata = {}

            def observe(method, path, *args, **kwargs):
                if method == "GET" and path.startswith("/session?project_id="):
                    return [], {}  # The fenced session-create never reached the provider.
                if method == "POST" and path == "/session":
                    value, headers = original_request(method, path, *args, **kwargs)
                    created_metadata[value["id"]] = {
                        **args[0],
                        "id": value["id"],
                        "project_id": f.config["project_id"],
                    }
                    return value, headers
                if method == "GET" and path.startswith("/session/"):
                    sid = path.removeprefix("/session/")
                    if sid in created_metadata and "observation" not in f.http.sessions[sid]:
                        return created_metadata[sid], {}
                return original_request(method, path, *args, **kwargs)

            f.http.request = observe
            recovered = reconcile_existing(f.config, f.journal, f.http, f.repo(root))
            self.assertTrue(recovered["workers"][0]["not_started"])
            engine.pause(root, False)
            with (
                patch("collegium_pipeline.epic_drive.time.time", return_value=5000),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                resumed = drive(
                    engine,
                    root,
                    native_run="run_resume",
                    control=Mailbox(),
                    pause=lambda _: None,
                )
            self.assertEqual(resumed["state"], "ready_for_acceptance", resumed.get("reason"))
            self.assertEqual(f.http.created, created + 2)
            repeated = f.journal.connection.execute(
                "SELECT id FROM runs WHERE source_id LIKE ?", (root + ":epic:%:validating",)
            ).fetchall()
            self.assertEqual([r[0] for r in repeated], [r[0] for r in jobs])
        finally:
            f.tearDown()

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

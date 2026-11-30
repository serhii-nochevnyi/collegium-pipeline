import contextlib
import copy
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.shutdown_service import hold, run, task


class ActiveShutdownServiceTests(unittest.TestCase):
    def setUp(self):
        self.clock = patch("collegium_pipeline.shutdown_service.time.time", return_value=1796100000)
        self.clock.start()

    def tearDown(self):
        self.clock.stop()

    def test_hold_is_bounded_to_exact_fixture_identity_and_dev(self):
        config = json.loads(
            Path(".github/lap/collegium-pipeline-dev/controller/working-settings.json").read_text()
        )
        value = task(config, "ticket-cancel")
        self.assertEqual(hold(config, value), 120)
        altered = Task(value.source, value.source_id, value.repository, value.title, "other work")
        self.assertEqual(hold(config, altered), 0)
        self.assertEqual(hold({**config, "server": "https://prod.invalid"}, value), 0)
        self.assertEqual(hold(config, task(config, "epic-drain", ":C")), 0)

    def test_first_tick_and_start_replay_create_only_one_planner_per_runnable_ticket(self):
        from test_epic_cloud import EpicCloudTests

        for case in ("ticket-cancel", "epic-drain"):
            with self.subTest(case=case):
                f = EpicCloudTests()
                f.setUp()
                try:
                    f.config["allowed_paths"] = ["src/", "docs/"]
                    original = f.fixture.http.request

                    def request(method, path, *args, _original=original, **kwargs):
                        if path == "/api/automations/aut_test":
                            return {"status": "paused"}, None
                        return _original(method, path, *args, **kwargs)

                    f.fixture.http.request = request
                    with (
                        patch("collegium_pipeline.shutdown_service.permitted", return_value=True),
                        patch("collegium_pipeline.shutdown_service.BASE", f.fixture.base),
                        patch("collegium_pipeline.decision_handoff.person_run"),
                        patch("collegium_pipeline.recovery.Checkpoints"),
                        patch("collegium_pipeline.recovery.WriteAhead"),
                        patch(
                            "collegium_pipeline.native_broker.NativeGithubApp",
                            side_effect=lambda c, h, j, r, f=f: f.fixture.repo(r),
                        ),
                    ):
                        results = []
                        for mode in ("start", "start", "inspect"):
                            with contextlib.redirect_stdout(io.StringIO()) as out:
                                run(
                                    {"action": "shutdown-service", "mode": mode, "case": case},
                                    f.state,
                                    copy.deepcopy(f.config),
                                    f.environ,
                                    f.fixture.http,
                                    f.hooks,
                                    None,
                                )
                            results.append(
                                json.loads(
                                    out.getvalue().split("COLLEGIUM_SHUTDOWN_SERVICE_RESULT=")[1]
                                )
                            )
                        expected = 2 if case.startswith("epic") else 1
                        self.assertEqual(f.fixture.http.created, expected)
                        self.assertTrue(all(len(r["workers"]) == expected for r in results))
                        self.assertEqual(len({r["run_id"] for r in results}), 1)
                        if expected == 2:
                            self.assertEqual(
                                results[0]["delivery"]["nodes"]["C"]["state"], "queued"
                            )
                        with self.assertRaises(PolicyError):
                            run(
                                {
                                    "action": "shutdown-service",
                                    "mode": "start",
                                    "case": case,
                                    "live": True,
                                },
                                f.state,
                                f.config,
                                f.environ,
                                f.fixture.http,
                                f.hooks,
                                None,
                            )
                finally:
                    f.tearDown()

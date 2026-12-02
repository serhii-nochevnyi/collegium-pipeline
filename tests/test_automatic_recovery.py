import json
import runpy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from collegium_pipeline.automatic_recovery import current_attempt
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.recovery import mac, restore_checkpoint
from collegium_pipeline.store import Journal


class AutomaticRecoveryTests(unittest.TestCase):
    def test_installed_supervisor_recovers_template_start_without_replacing_native_identity(self):
        root = Path(__file__).resolve().parents[1]
        installed = root / ".github/lap/collegium-pipeline-dev/controller/supervisor.py"
        self.assertEqual(
            installed.read_bytes(), (root / "scripts/start_supervisor.py").read_bytes()
        )
        module = runpy.run_path(str(installed))
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            job = base / "event.json"
            job.write_text(
                json.dumps(
                    {"data": {"action": "epic", "profile": "epic-template", "operation": "start"}}
                )
            )
            state = base / "collegium-pipeline"
            state.mkdir()
            journal = state / "journal.sqlite3"
            journal.write_text("retained candidate and effect ledger")
            identity = {
                "automation_id": "aut_owner",
                "run_id": "run_template",
                "attempt_id": "att_template",
            }
            environ = {
                "ARANARIUM_STATE_DIR": str(base),
                "PIPELINE_CONTROL_KEY": "test-key",
                **{"LAP_" + k.upper(): v for k, v in identity.items()},
            }
            launches = []

            def launch(argv, env):
                self.assertEqual(argv[1:], ["controller/entry.py"])
                launches.append(dict(env))
                return SimpleNamespace(wait=lambda: 75 if len(launches) == 1 else 0)

            actual = Path
            with (
                patch.dict(
                    module["main"].__globals__,
                    {"Path": lambda value: actual(job if value == "/job/event.json" else value)},
                ),
                patch("signal.signal"),
            ):
                delays = []
                self.assertEqual(
                    module["main"]("controller/entry.py", environ, launch, delays.append), 0
                )
            self.assertEqual(delays, [5])
            self.assertEqual(len(launches), 2)
            self.assertEqual(journal.read_text(), "retained candidate and effect ledger")
            for launch_env in launches:
                self.assertTrue(
                    all(launch_env["LAP_" + k.upper()] == v for k, v in identity.items())
                )
            witness_path = state / "automatic-restart.json"
            self.assertEqual(launches[1]["PIPELINE_AUTOMATIC_RECOVERY"], str(witness_path))
            witness = json.loads(witness_path.read_text())
            signature = witness.pop("mac")
            self.assertEqual(signature, mac(witness, "test-key"))
            self.assertEqual(witness, {**identity, "generation": 1, "exit_code": 75})

    def test_supervisor_restarts_exited_child_and_discards_only_signed_fixture_cache(self):
        module = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/start_supervisor.py")
        )
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            job = base / "event.json"
            job.write_text(
                json.dumps({"data": {"action": "ticket", "operation": "review-findings"}})
            )
            state = base / "collegium-pipeline"
            state.mkdir()
            (state / "journal.sqlite3").write_text("lost cache")
            (state / "artifacts").mkdir()
            identity = {
                "automation_id": "aut_owner",
                "run_id": "run_test",
                "attempt_id": "att_test",
            }
            proof = {**identity, "point": "worker", "root": "fixture"}
            (state / "automatic-service-loss.json").write_text(
                json.dumps({**proof, "mac": mac(proof, "test-key")})
            )
            environ = {
                "ARANARIUM_STATE_DIR": str(base),
                "PIPELINE_CONTROL_KEY": "test-key",
                **{"LAP_" + k.upper(): v for k, v in identity.items()},
            }
            launches = []

            def launch(argv, env):
                launches.append(dict(env))
                if len(launches) == 2:
                    self.assertFalse((state / "journal.sqlite3").exists())
                    self.assertFalse((state / "artifacts").exists())
                    self.assertEqual(
                        env["PIPELINE_AUTOMATIC_RECOVERY"], str(state / "automatic-restart.json")
                    )
                return SimpleNamespace(wait=lambda: -9 if len(launches) == 1 else 0)

            actual = Path
            with (
                patch.dict(
                    module["main"].__globals__,
                    {"Path": lambda value: actual(job if value == "/job/event.json" else value)},
                ),
                patch("signal.signal"),
            ):
                delays = []
                self.assertEqual(
                    module["main"]("controller/entry.py", environ, launch, delays.append), 0
                )
                self.assertEqual(delays, [5])
            self.assertEqual(len(launches), 2)
            witness = json.loads((state / "automatic-restart.json").read_text())
            signature = witness.pop("mac")
            self.assertEqual(signature, mac(witness, "test-key"))
            self.assertEqual(witness["run_id"], "run_test")

    def test_current_checkpoint_restore_reuses_launched_worker_on_process_and_executor_retry(self):
        from test_recovery import RecoveryTests

        for native_retry in (False, True):
            with self.subTest(native_retry=native_retry):
                f = RecoveryTests()
                f.setUp()
                try:
                    f.dispatch()
                    f.http.prior.update(
                        status="running", started_by={"kind": "person", "id": "usr_owner"}
                    )
                    f.http.prior["item"] = {
                        "source": "manual",
                        "event": {"data": {"action": "ticket", "operation": "start"}},
                    }
                    f.http.prior["attempts"][0]["status"] = "running"
                    identity = dict(f.identity)
                    if native_retry:
                        f.http.prior["attempts"][0].update(status="failed", reason="executor_lost")
                        f.http.prior["attempts"].append(
                            {"id": "att_retry", "n": 2, "status": "running"}
                        )
                        identity["attempt_id"] = "att_retry"
                    self.assertTrue(current_attempt(f.http.prior, identity, recovery=True))
                    if native_retry:
                        self.assertFalse(current_attempt(f.http.prior, identity))
                    f.lose_snapshot()
                    f.journal.close()
                    try:
                        receipt = restore_checkpoint(
                            f.config, f.state, f.store, f.http, f.github, current_identity=identity
                        )
                        self.assertEqual(receipt["external_mutations"], 0)
                        self.assertEqual(len(f.http.sessions), 1)
                        self.assertEqual(len(f.http.messages), 1)
                        with self.assertRaises(PolicyError):
                            restore_checkpoint(
                                f.config,
                                f.state,
                                f.store,
                                f.http,
                                f.github,
                                current_identity={**identity, "run_id": "run_wrong"},
                            )
                    finally:
                        f.journal = Journal(f.state / "journal.sqlite3")
                finally:
                    f.tearDown()

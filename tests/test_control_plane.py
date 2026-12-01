import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from collegium_pipeline.control_plane import handle
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.recovery import mac


class ControlPlaneTests(unittest.TestCase):
    def test_live_status_and_monotonic_requests_are_independent_of_writer_queue(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("collegium_pipeline.control_plane.person_run"),
        ):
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
                        "data": {
                            "action": "epic",
                            "operation": "resume",
                            "profile": "epic-execution",
                        }
                    }
                },
            }

            def request(method, path):
                self.assertEqual(method, "GET")
                if path.endswith("/turns/turn_worker"):
                    return {
                        "id": "turn_worker",
                        "session_id": "ses_worker",
                        "status": "running",
                        "finished_at": None,
                    }, None
                if path == "/session/ses_worker":
                    return {"agent_id": "agent_worker", "project_id": "prj_test"}, None
                return native, None

            http = Mock()
            http.request.side_effect = request
            snapshot = {
                "run_id": root,
                "state": "planning",
                "shutdown": None,
                "workers": [
                    {
                        "session_id": "ses_worker",
                        "turn_id": "turn_worker",
                        "agent_id": "agent_worker",
                        "project_id": "prj_test",
                        "pending": True,
                    }
                ],
            }
            publish = {
                "action": "publish",
                "owner": "aut_parent",
                "namespace": "delivery",
                "request_id": uuid4().hex,
                "run_id": root,
                "native_run": "run_parent",
                "snapshot": snapshot,
            }
            signed = {**publish, "mac": mac(publish, "test-key")}
            handle(signed, Path(folder), scope, "test-key", http, identity)

            def command(operation):
                return handle(
                    {"action": "delivery-control", "operation": operation, "run_id": root},
                    Path(folder),
                    scope,
                    "test-key",
                    http,
                    identity,
                )

            current = command("status")
            self.assertEqual(current["native_status"], "running")
            self.assertEqual(current["workers"][0]["turn_status"], "running")
            first = command("drain")
            before = json.loads((Path(folder) / (root + ".json")).read_text())["requested_at"]
            self.assertFalse(first["request_applied"])
            command("drain")
            self.assertEqual(
                json.loads((Path(folder) / (root + ".json")).read_text())["requested_at"], before
            )
            self.assertEqual(command("cancel")["requested_mode"], "cancel")
            self.assertEqual(command("drain")["requested_mode"], "cancel")
            result = handle(signed, Path(folder), scope, "test-key", http, identity)
            self.assertEqual(result["mode"], "cancel")
            with self.assertRaises(PolicyError):
                handle(
                    {**signed, "owner": "aut_other"},
                    Path(folder),
                    scope,
                    "test-key",
                    http,
                    identity,
                )

    def test_mailbox_drain_discards_owned_result_and_prevents_next_stage(self):
        from test_delivery import DeliveryTests

        from collegium_pipeline.manual_delivery import drive

        f = DeliveryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        control = Mock()

        def exchange(journal, root):
            return (
                "drain"
                if journal.connection.execute(
                    "SELECT 1 FROM runs WHERE source_id LIKE ?", (root + ":%",)
                ).fetchone()
                else None
            )

        control.exchange.side_effect = exchange
        result = drive(f.driver, f.journal, f.run, control=control, pause=lambda _: None)
        self.assertEqual(result["state"], "drained")
        self.assertTrue(result["shutdown"]["claims_released"])
        self.assertEqual(f.github.writes, [])
        children = f.journal.connection.execute(
            "SELECT id FROM runs WHERE source_id LIKE ?", (f.run + ":%",)
        ).fetchall()
        self.assertEqual(len(children), 1)
        self.assertFalse(
            any(e["kind"] == "worker_completed" for e in f.journal.events(children[0][0]))
        )

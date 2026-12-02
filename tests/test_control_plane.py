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

    def test_signed_refresh_channel_publishes_and_polls_only_its_exact_root(self):
        from collegium_pipeline.control_plane import Channel
        from collegium_pipeline.domain import digest

        with tempfile.TemporaryDirectory() as folder:
            root = str(uuid4())
            owner, control = "aut_parent", "aut_control"
            identity = {"automation_id": owner, "run_id": "run_parent", "attempt_id": "att_parent"}
            key = "fixture-control-key"
            files = {"control/entry.py": "reviewed control entry"}
            binding = {"automation_id": control, "owner": owner, "files_digest": digest(files)}
            event = {
                "action": "epic",
                "operation": "refresh-final-target",
                "profile": "epic-template",
                "run_id": root,
                "hold_digest": "a" * 64,
                "source_head": "b" * 40,
                "target_head": "c" * 40,
            }
            native = {
                "id": identity["run_id"],
                "automation_id": owner,
                "status": "running",
                "started_by": {"kind": "person", "id": "usr_person"},
                "attempts": [{"id": identity["attempt_id"], "n": 1, "status": "running"}],
                "item": {
                    "source": "manual",
                    "event": {"type": "lap.automation.manual", "data": event},
                },
            }
            scope = {"owner": owner, "project_id": "prj_fixture"}
            responses, requests = {}, []

            def request(method, path, payload=None):
                requests.append((method, path))
                if path == "/api/automations/" + owner + "/runs/" + identity["run_id"]:
                    return native, {}
                if method == "GET" and path == "/api/automations/" + control:
                    return {
                        "project_id": scope["project_id"],
                        "status": "paused",
                        "target": {
                            "kind": "script",
                            "command": "python3 control/entry.py",
                            "secrets": ["project/PIPELINE_CONTROL_KEY"],
                        },
                    }, {}
                if path.endswith("/code"):
                    return {"current": {"files": files}}, {}
                if method == "POST":
                    result = handle(
                        payload["data"],
                        Path(folder),
                        scope,
                        key,
                        http,
                        {
                            "automation_id": control,
                            "run_id": "run_result",
                            "attempt_id": "att_result",
                        },
                    )
                    responses.update(
                        status="succeeded",
                        output_cut=False,
                        output_tail=json.dumps({**result, "mac": mac(result, key)}),
                    )
                    return {"run": {"id": "run_result"}}, {}
                if path.endswith("/runs/run_result"):
                    return responses, {}
                raise AssertionError((method, path))

            http = Mock()
            http.request.side_effect = request
            channel = Channel(
                binding,
                {
                    "server": "https://agentic-platform.infrateam-dev.xyz",
                    "project_id": scope["project_id"],
                },
                http,
                key,
                identity,
            )
            channel.snapshotter = lambda: {
                "run_id": root,
                "state": "waiting_final_target_refresh",
                "workers": [],
            }
            self.assertIsNone(channel.exchange(None, root))
            path = Path(folder) / (root + ".json")
            value = json.loads(path.read_text())
            value["mode"] = "drain"
            path.write_text(json.dumps(value))
            self.assertEqual(channel.exchange(None, root), "drain")
            self.assertTrue(
                any(
                    method == "GET" and path.endswith("/runs/run_result")
                    for method, path in requests
                )
            )
            native["item"]["event"]["data"]["run_id"] = str(uuid4())
            with self.assertRaisesRegex(PolicyError, "manual start"):
                channel.exchange(None, root)

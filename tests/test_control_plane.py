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
            patch(
                "collegium_pipeline.aggregate_recovery.original_shutdown_binding", return_value={}
            ),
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

            parents = {native["id"]: native}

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
                return parents.get(path.rsplit("/", 1)[-1], native), None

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
            settled = {
                **publish,
                "request_id": uuid4().hex,
                "snapshot": {**snapshot, "state": "drained", "resources": {"state": "ready"}},
            }
            handle(
                {**settled, "mac": mac(settled, "test-key")},
                Path(folder),
                scope,
                "test-key",
                http,
                identity,
            )
            self.assertEqual(command("cancel")["requested_mode"], "drain")
            handle(signed, Path(folder), scope, "test-key", http, identity)
            command("drain")
            self.assertEqual(
                json.loads((Path(folder) / (root + ".json")).read_text())["requested_at"], before
            )
            path = Path(folder) / (root + ".json")
            legacy = json.loads(path.read_text())
            legacy.pop("request_identity")
            path.write_text(json.dumps(legacy))
            command("drain")
            self.assertEqual(json.loads(path.read_text())["request_identity"], identity)
            self.assertEqual(command("cancel")["requested_mode"], "cancel")
            self.assertEqual(command("drain")["requested_mode"], "cancel")
            result = handle(signed, Path(folder), scope, "test-key", http, identity)
            self.assertEqual(result["mode"], "cancel")
            self.assertEqual(
                result["request_source_identity"],
                {"automation_id": "aut_parent", "run_id": "run_parent", "attempt_id": "att_parent"},
            )
            import copy

            native["status"] = "succeeded"
            successor = copy.deepcopy(native)
            successor.update(id="run_parentnew", status="running")
            successor["attempts"] = [{"id": "att_parentnew"}]
            parents[successor["id"]] = successor
            successor_publish = {
                **publish,
                "native_run": successor["id"],
                "request_id": uuid4().hex,
            }
            carried = handle(
                {**successor_publish, "mac": mac(successor_publish, "test-key")},
                Path(folder),
                scope,
                "test-key",
                http,
                identity,
            )
            self.assertEqual(carried["request_source_identity"]["run_id"], "run_parent")
            stored = json.loads(path.read_text())
            self.assertEqual(stored["source_identity"]["run_id"], "run_parentnew")
            self.assertEqual(stored["request_source_identity"]["run_id"], "run_parent")
            # Refused legacy requests remain reissuable after terminal publication.
            terminal = {
                **successor_publish,
                "request_id": uuid4().hex,
                "snapshot": {
                    **snapshot,
                    "state": "ready_for_acceptance",
                    "resources": {"state": "ready"},
                },
            }
            handle(
                {**terminal, "mac": mac(terminal, "test-key")},
                Path(folder),
                scope,
                "test-key",
                http,
                identity,
            )
            legacy = json.loads(path.read_text())
            legacy.pop("request_source_identity")
            path.write_text(json.dumps(legacy))
            reissue = {**identity, "run_id": "run_reissue", "attempt_id": "att_reissue"}
            command_event = {"action": "delivery-control", "operation": "cancel", "run_id": root}
            before_reissue = path.read_bytes()
            with patch(
                "collegium_pipeline.aggregate_recovery.original_shutdown_binding",
                side_effect=PolicyError("old publisher pins old control"),
            ):
                with self.assertRaisesRegex(PolicyError, "current controller snapshot"):
                    handle(command_event, Path(folder), scope, "test-key", http, reissue)
            self.assertEqual(path.read_bytes(), before_reissue)
            from collegium_pipeline.aggregate_recovery import _original_control_code
            from collegium_pipeline.control_plane import ControlSnapshotRequired
            from collegium_pipeline.transport import RemoteError

            missing = Mock()
            missing.request.side_effect = RemoteError("historical code absent", status=404)

            def missing_code(config, transport, source, *args):
                return _original_control_code(
                    config,
                    missing,
                    source,
                    run={
                        "id": source["run_id"],
                        "automation_id": source["automation_id"],
                        "status": "succeeded",
                        "code_ref": "v7",
                        "attempts": [{"id": source["attempt_id"]}],
                    },
                )

            with patch(
                "collegium_pipeline.aggregate_recovery.original_shutdown_binding",
                side_effect=missing_code,
            ):
                with self.assertRaises(ControlSnapshotRequired):
                    handle(command_event, Path(folder), scope, "test-key", http, reissue)
            missing.request.assert_called_once_with(
                "GET", "/api/automations/aut_parent/code?version=7"
            )
            self.assertEqual(path.read_bytes(), before_reissue)
            with patch(
                "collegium_pipeline.aggregate_recovery.original_shutdown_binding", return_value={}
            ) as original_binding:
                handle(command_event, Path(folder), scope, "test-key", http, reissue)
                original_binding.assert_called_once()
            repaired = json.loads(path.read_text())
            self.assertEqual(repaired["request_identity"], reissue)
            self.assertEqual(repaired["request_source_identity"]["run_id"], "run_parentnew")
            with self.assertRaises(PolicyError):
                handle(
                    {**signed, "owner": "aut_other"},
                    Path(folder),
                    scope,
                    "test-key",
                    http,
                    identity,
                )

    def test_deployed_control_refusal_exposes_a_static_recovery_action(self):
        import contextlib
        import io
        import runpy

        from collegium_pipeline.control_plane import ControlSnapshotRequired

        execute = runpy.run_path
        output = io.StringIO()
        entry = Path(__file__).resolve().parents[1] / "scripts/control_entry.py"
        with (
            patch(
                "runpy.run_path",
                return_value={"activate_runtime": lambda _: None, "overview": lambda: {}},
            ),
            patch("pathlib.Path.read_text", return_value='{"data":{}}'),
            patch(
                "collegium_pipeline.control_plane.serve",
                side_effect=ControlSnapshotRequired("private detail"),
            ),
            contextlib.redirect_stderr(output),
        ):
            with self.assertRaises(SystemExit) as result:
                execute(str(entry), run_name="__main__")
        self.assertEqual(result.exception.code, 2)
        refusal = json.loads(output.getvalue())
        self.assertIn("current controller snapshot", refusal["required_action"])
        self.assertNotIn("private detail", output.getvalue())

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
            with self.assertRaisesRegex(PolicyError, "lacks native identity"):
                channel.exchange(None, root)
            self.assertTrue(
                any(
                    method == "GET" and path.endswith("/runs/run_result")
                    for method, path in requests
                )
            )
            native["item"]["event"]["data"]["run_id"] = str(uuid4())
            with self.assertRaisesRegex(PolicyError, "manual start"):
                channel.exchange(None, root)

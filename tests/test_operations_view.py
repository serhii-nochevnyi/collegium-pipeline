import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import sqlite3
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from collegium_pipeline.checkpoint_codec import pack
from collegium_pipeline.control_bundle import operations_sources
from collegium_pipeline.control_plane import serve
from collegium_pipeline.credentials import DEV_SERVER
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.operator import CONTROLLER, PROJECT, event_for, submit, summarize

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "control_operations", ROOT / "scripts/control_operations.py"
)
OPS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(OPS)
OWNER = "aut_" + "a" * 32
STORE = "aut_" + "b" * 32
SOURCE = {
    "binding": {"automation_id": STORE, "owner": OWNER, "approved_digest": "c" * 64},
    "namespace": "delivery",
}
SCOPE = {"server": DEV_SERVER, "project_id": PROJECT, "owners": [OWNER], "sources": [SOURCE]}


def journal(path, documents):
    c = sqlite3.connect(path)
    c.executescript(
        "CREATE TABLE runs(id,repository,source_id,config_digest,pending_intent);"
        "CREATE TABLE events(sequence INTEGER PRIMARY KEY,run_id,kind,data);"
        "CREATE TABLE deliveries(run_id,document); CREATE TABLE epics(run_id,document);"
        "CREATE TABLE investigations(run_id,document);"
    )
    for lane, root, doc in documents:
        c.execute("INSERT INTO runs VALUES (?,?,?,?,?)", (root, "org/repo", root, "d" * 64, None))
        c.execute("INSERT INTO " + lane + " VALUES (?,?)", (root, json.dumps(doc)))
    c.commit()
    return c


class OperationsViewTests(unittest.TestCase):
    def test_canonical_lanes_account_own_usage_and_redact_artifacts(self):
        with tempfile.TemporaryDirectory() as folder:
            epic, ticket, investigation = (str(uuid4()) for _ in range(3))
            c = journal(
                Path(folder) / "state.sqlite",
                [
                    (
                        "epics",
                        epic,
                        {
                            "state": "running",
                            "tokens": 7,
                            "nodes": {"A": {"run_id": ticket, "state": "ready_for_acceptance"}},
                            "budget": {"tokens": 107},
                        },
                    ),
                    (
                        "deliveries",
                        ticket,
                        {
                            "state": "ready_for_acceptance",
                            "tokens": 100,
                            "started_at": 10,
                            "head": "f" * 40,
                            "pr": {"number": 12},
                            "review": {"verdict": "pass", "prompt": "SECRET_PROMPT"},
                        },
                    ),
                    (
                        "investigations",
                        investigation,
                        {
                            "state": "ready_for_decision",
                            "tokens": 11,
                            "review": "e" * 64,
                            "sources": "SECRET_EVIDENCE",
                        },
                    ),
                ],
            )
            try:
                before = c.total_changes
                result = OPS.analyze(c, {"state": "captured"}, now=lambda: 30)
                self.assertEqual(c.total_changes, before)
            finally:
                c.close()
            self.assertEqual(result["canonical_runs"], 3)
            self.assertEqual(result["accounted_tokens"], 118)
            rows = {r["run_id"]: r for r in result["rows"]}
            self.assertEqual(rows[ticket]["parent_epics"], [epic])
            self.assertEqual(rows[ticket]["age_seconds"], 20)
            self.assertIsNone(rows[epic]["age_seconds"])
            self.assertEqual(rows[ticket]["pr"]["url"], "https://github.com/org/repo/pull/12")
            self.assertFalse(rows[ticket]["provider_ci_refetched"])
            self.assertNotIn("SECRET_", json.dumps(result))

    def test_overview_is_bounded_and_missing_source_is_not_empty_success(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.sqlite"
            c = journal(
                path,
                [("deliveries", str(uuid4()), {"state": "queued", "tokens": 1}) for _ in range(50)],
            )
            c.close()
            read = Mock(return_value=(path.read_bytes(), {"state": "captured"}))
            result = OPS.overview(SCOPE, Mock(), read=read, clock=lambda: 30)
            self.assertTrue(result["complete"])
            self.assertEqual(result["canonical_runs"], 50)
            self.assertEqual(result["accounted_tokens"], 50)
            summary = summarize({"status": "succeeded", "result": result})
            self.assertTrue(summary["complete"])
            self.assertEqual(summary["canonical_runs"], 50)
            self.assertEqual(summary["accounted_tokens"], 50)
            self.assertEqual(len(result["rows"]) + result["omitted_rows"], 50)
            self.assertLessEqual(len(json.dumps(result).encode()), OPS.MAX_REPLY)
            read.side_effect = PolicyError("SECRET_ERROR")
            missing = OPS.overview(SCOPE, Mock(), read=read)
            self.assertFalse(missing["complete"])
            self.assertEqual(len(missing["unavailable"]), 1)
            self.assertNotIn("SECRET_ERROR", json.dumps(missing))
            self.assertIsNone(missing["billed_usd"])

    def test_compiler_limits_sources_to_project_and_explicit_owners(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            (output / "controller").mkdir()
            config = {
                "server": DEV_SERVER,
                "project_id": PROJECT,
                "recovery_store": SOURCE["binding"],
            }
            (output / "controller/settings.json").write_text(json.dumps(config))
            (output / "controller/other.json").write_text(
                json.dumps(
                    [
                        config,
                        {**config, "project_id": "other"},
                        {**config, "server": "https://prod"},
                    ]
                )
            )
            self.assertEqual(operations_sources(output, PROJECT, [OWNER]), [SOURCE])
            self.assertEqual(operations_sources(output, PROJECT, [CONTROLLER]), [])

    def test_overview_always_uses_independent_control_even_when_parent_idle(self):
        event = event_for("overview", "ticket")
        self.assertEqual(event, {"action": "delivery-control", "operation": "overview"})
        with self.assertRaises(PolicyError):
            event_for("overview", "ticket", root=str(uuid4()))
        calls = []

        def request(method, path, body=None):
            calls.append((method, path, body))
            if method == "GET":
                return {"status": "paused", "project_id": PROJECT}, None
            return {"run": {"id": "run_test"}}, None

        http = Mock()
        http.request.side_effect = request
        with tempfile.TemporaryDirectory() as folder:
            record = submit(http, Path(folder) / "receipt.json", "ticket", event)
        self.assertEqual(record["automation_id"], "aut_ea0cc0a169b84858b681cef980aec3a3")
        self.assertEqual([x[0] for x in calls], ["GET", "GET", "POST"])
        self.assertEqual(calls[-1][2], {"data": event})

    def test_native_overview_verifies_person_before_reading_any_source(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "settings.json").write_text(json.dumps({**SCOPE, "owner": OWNER}))
            http, callback = Mock(), Mock(return_value={"schema_version": "operations-overview/v1"})
            http.request.return_value = ({"status": "paused", "project_id": PROJECT}, None)
            hooks = {
                "cloud_identity": Mock(return_value={"automation_id": "aut_control"}),
                "overview": callback,
            }
            event = {"action": "delivery-control", "operation": "overview"}
            with patch("collegium_pipeline.control_plane.person_run") as person:
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    serve(event, root, {"PIPELINE_CONTROL_KEY": "fixture-key"}, hooks, http)
                person.assert_called_once()
                callback.assert_called_once()
                self.assertIn("COLLEGIUM_TICKET_RESULT=", out.getvalue())
                callback.reset_mock()
                person.side_effect = PolicyError("not manual")
                with self.assertRaises(PolicyError):
                    serve(event, root, {"PIPELINE_CONTROL_KEY": "fixture-key"}, hooks, http)
                callback.assert_not_called()

    def test_admitted_children_dependencies_exact_ci_and_current_intent(self):
        with tempfile.TemporaryDirectory() as folder:
            epic, child, job = (str(uuid4()) for _ in range(3))
            c = journal(
                Path(folder) / "state.sqlite",
                [
                    (
                        "epics",
                        epic,
                        {
                            "state": "running",
                            "tokens": 0,
                            "nodes": {"C": {"run_id": child, "state": "queued"}},
                            "graph": {"tickets": [{"key": "C", "depends_on": ["A", "B"]}]},
                        },
                    ),
                ],
            )
            c.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?)", (child, "org/repo", child, "d" * 64, None)
            )
            c.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?)",
                (job, "org/repo", child + ":0:validating:0", "d" * 64, "current"),
            )
            events = [
                (child, "admitted", {"purpose": "delivery"}),
                (epic, "epic_start", {"started_at": 10}),
                (job, "admitted", {"purpose": "delivery_worker"}),
                (job, "dispatch_request", {"intent": "old", "request": {"binding": {}}}),
                (job, "launched", {"intent": "old", "session_id": "ses_" + "e" * 32}),
                (
                    job,
                    "dispatch_request",
                    {"intent": "current", "stage": "planning", "request": {"binding": {}}},
                ),
            ]
            for run, kind, data in events:
                c.execute(
                    "INSERT INTO events(run_id,kind,data) VALUES(?,?,?)",
                    (run, kind, json.dumps(data)),
                )
            result = OPS.analyze(c, {}, now=lambda: 30)
            rows = {r["run_id"]: r for r in result["rows"]}
            self.assertEqual(result["canonical_runs"], 2)
            self.assertEqual(result["unknown_token_runs"], 1)
            self.assertFalse(rows[child]["document_initialized"])
            self.assertEqual(rows[child]["state"], "queued")
            self.assertEqual(rows[child]["state_reference"], "epic_node")
            self.assertEqual(rows[child]["parent_epics"], [epic])
            self.assertEqual(rows[epic]["dependencies"], {"C": ["A", "B"]})
            self.assertEqual(rows[epic]["age_reference"], "epic_start")
            self.assertEqual(rows[epic]["age_seconds"], 20)
            self.assertEqual(result["workers"][0]["stage"], "validating")
            self.assertIsNone(result["workers"][0]["session_id"])
            self.assertFalse(result["workers"][0]["launch_recorded"])
            c.execute(
                "INSERT INTO deliveries VALUES (?,?)",
                (
                    child,
                    json.dumps(
                        {
                            "state": "waiting_ci",
                            "tokens": 5,
                            "head": "f" * 40,
                            "review": {"verdict": "SECRET_TOKEN"},
                            "finalization_hold": {"required_action": "check_target_access"},
                        }
                    ),
                ),
            )
            for head, state in (("f" * 40, "green"), ("a" * 40, "red")):
                c.execute(
                    "INSERT INTO events(run_id,kind,data) VALUES(?,?,?)",
                    (
                        child,
                        "ci_observed",
                        json.dumps({"head": head, "state": state, "artifact_digest": "b" * 64}),
                    ),
                )
            updated = OPS.analyze(c, {})
            row = next(r for r in updated["rows"] if r["run_id"] == child)
            self.assertEqual(row["ci_snapshot"], "green")
            self.assertEqual(row["ci_evidence_digest"], "b" * 64)
            self.assertEqual(row["required_action"], "check_target_access")
            self.assertNotIn("SECRET_TOKEN", json.dumps(updated))
            c.close()

    def test_existing_lane_schema_values_and_packaged_script(self):
        import ast

        from collegium_pipeline.control_bundle import compact_script

        text = (ROOT / "scripts/control_operations.py").read_text()
        packed = compact_script(text)
        self.assertEqual(ast.dump(ast.parse(text)), ast.dump(ast.parse(packed)))
        for stage in ("validating", "reviewing"):
            self.assertEqual(
                OPS.worker_stage(str(uuid4()) + ":epic:" + "a" * 40 + ":" + stage), stage
            )
        self.assertEqual(
            OPS.worker_stage(str(uuid4()) + ":investigation:researching:risks:0:1"), "researching"
        )
        for state in (
            "paused",
            "waiting_final_pr_ci",
            "waiting_integration_revalidation",
            "awaiting_merge",
        ):
            self.assertIn(state, OPS.STATES)
        self.assertIsNone(OPS.hex_value("https://example.test/opaque", 40))
        self.assertIsNone(OPS.graph_key("https://example.test/opaque"))
        with tempfile.TemporaryDirectory() as folder:
            root, ticket = str(uuid4()), str(uuid4())
            c = journal(
                Path(folder) / "state.sqlite",
                [("deliveries", ticket, {"state": "waiting_ci", "head": "a" * 40, "tokens": 0})],
            )
            c.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?)", (root, "org/repo", root, "d" * 64, None)
            )
            for run, kind, data in [
                (root, "admitted", {"purpose": "investigation"}),
                (ticket, "ci_observed", {"head": "a" * 40, "state": "blocked"}),
            ]:
                c.execute(
                    "INSERT INTO events(run_id,kind,data) VALUES(?,?,?)",
                    (run, kind, json.dumps(data)),
                )
            result = OPS.analyze(c, {})
            rows = {r["run_id"]: r for r in result["rows"]}
            self.assertEqual(rows[root]["lane"], "investigate")
            self.assertFalse(rows[root]["document_initialized"])
            self.assertEqual(rows[ticket]["ci_snapshot"], "blocked")
            c.close()

    def test_independent_sources_capture_concurrently_and_aggregate_once(self):
        import threading

        barrier = threading.Barrier(3)
        with tempfile.TemporaryDirectory() as folder:
            data = {}
            sources = []
            for index in range(3):
                binding = {**SOURCE["binding"], "automation_id": "aut_" + str(index) * 32}
                sources.append({"binding": binding, "namespace": "delivery"})
                path = Path(folder) / (str(index) + ".sqlite")
                c = journal(
                    path, [("deliveries", str(uuid4()), {"state": "queued", "tokens": index})]
                )
                c.close()
                data[binding["automation_id"]] = path.read_bytes()

            def read(source, scope, http, directory, *, deadline):
                barrier.wait(timeout=2)
                store = source["binding"]["automation_id"]
                return data[store], {"state": "captured", "store": store}

            result = OPS.overview({**SCOPE, "sources": sources}, Mock(), read=read)
            self.assertTrue(result["complete"])
            self.assertEqual(result["canonical_runs"], 3)
            self.assertEqual(result["accounted_tokens"], 3)
            self.assertEqual(
                [x["store"] for x in result["sources"]],
                [s["binding"]["automation_id"] for s in sources],
            )

    def test_control_loader_retains_actual_runtime_and_identity_guards(self):
        import ast

        from collegium_pipeline.control_bundle import control_loader

        text = (ROOT / ".github/lap/collegium-pipeline-dev/controller/entry.py").read_text()
        original = ast.parse(text)
        compact = ast.parse(control_loader(text))
        functions = {n.name: ast.dump(n) for n in compact.body if isinstance(n, ast.FunctionDef)}
        self.assertEqual(set(functions), {"activate_runtime", "cloud_identity"})
        for node in original.body:
            if isinstance(node, ast.FunctionDef) and node.name in functions:
                self.assertEqual(ast.dump(node), functions[node.name])


class NativeStateReadTests(unittest.TestCase):
    def test_pinned_archive_requires_native_producer_and_only_uses_get(self):
        code = {"current": {"version": 3, "files": {"entry.py": "frozen"}}}
        calls = []
        version = {
            "version": 4,
            "is_current": True,
            "written_by_attempt": "att_" + "d" * 32,
            "committed_at": 2000,
        }
        producer = {
            "id": "run_" + "e" * 32,
            "automation_id": STORE,
            "code_ref": "v3",
            "status": "succeeded",
            "attempts": [{"id": version["written_by_attempt"]}],
        }
        target = {"kind": "script", "secrets": ["project/PIPELINE_CONTROL_KEY"]}

        def request(method, path):
            calls.append((method, path))
            self.assertEqual(method, "GET")
            if path.endswith("/code"):
                return code, None
            if path.endswith("/state/versions"):
                return {"current": 4, "versions": [version]}, None
            if path.endswith("/runs?limit=32"):
                return {"runs": [{"id": producer["id"]}]}, None
            if "/runs/" in path:
                return producer, None
            return {"id": STORE, "project_id": PROJECT, "status": "paused", "target": target}, None

        http = Mock(origin=DEV_SERVER)
        http.headers = {"X-Api-Key": "fixture-key"}
        http.request.side_effect = request
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            c = journal(directory / "source.sqlite", [])
            c.close()
            journal_bytes = (directory / "source.sqlite").read_bytes()
            checkpoint = pack(
                {
                    "schema_version": "checkpoint/v1",
                    "identity": {"automation_id": OWNER},
                    "journal": base64.b64encode(journal_bytes).decode(),
                }
            )
            sha = hashlib.sha256(checkpoint).hexdigest()

            def capture(*args, **kwargs):
                self.assertIn("--disable", args[0])
                self.assertIn("/state?version=4", kwargs["input"])
                with tarfile.open(directory / "state.tar", "w") as archive:
                    values = {
                        "head.json": json.dumps(
                            {"checkpoint": sha, "size": len(checkpoint)}
                        ).encode(),
                        sha + "/0": checkpoint,
                    }
                    for name, body in values.items():
                        entry = tarfile.TarInfo("checkpoints/delivery/" + name)
                        entry.size = len(body)
                        archive.addfile(entry, io.BytesIO(body))
                return Mock(returncode=0)

            with (
                patch.object(OPS, "store_binding_matches", return_value=True),
                patch.object(OPS.subprocess, "run", side_effect=capture),
            ):
                data, evidence = OPS.read_source(SOURCE, SCOPE, http, directory)
                self.assertEqual(data, journal_bytes)
                self.assertEqual(evidence["producer_attempt"], version["written_by_attempt"])
                self.assertFalse(evidence["mac_verified"])
                self.assertEqual(evidence["authentication"], "platform_state_provenance")
                producer["code_ref"] = "v2"
                with self.assertRaises(PolicyError):
                    OPS.read_source(SOURCE, SCOPE, http, directory)
            self.assertTrue(all(method == "GET" for method, _ in calls))

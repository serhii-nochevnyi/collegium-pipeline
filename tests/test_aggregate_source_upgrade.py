"""Read-only source-code custody around a native-shaped upgrade; no migration grant."""

import base64
import copy
import hashlib
import io
import json
import tarfile
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import test_aggregate_client_hold as clients
import test_aggregate_sources as stores
import test_aggregate_upgrade_transition as transitions

from collegium_pipeline.checkpoint_codec import pack
from scripts.aggregate import (
    actor,
    bindings,
    client_hold,
    native_execution,
    native_reply,
    origin,
    sources,
    state_file,
)
from scripts.aggregate.ledger import Denied


class SourceUpgradeTests(unittest.TestCase):
    def fixture(self, *, authority=None):
        client_owner = clients.AggregateClientHoldTests()
        self.addCleanup(client_owner.doCleanups)
        with ExitStack() as overrides:
            seed = getattr(self, "seed_request", None)
            if seed is not None:
                from uuid import UUID

                from collegium_pipeline import store

                overrides.enter_context(
                    patch.object(store, "uuid4", return_value=UUID(seed["root"]))
                )
                overrides.enter_context(
                    patch.object(
                        clients,
                        "NATIVE",
                        {
                            k: seed["command"]["origin"][k]
                            for k in ("automation_id", "run_id", "attempt_id")
                        },
                    )
                )
                overrides.enter_context(
                    patch.object(
                        clients,
                        "request",
                        return_value=copy.deepcopy(seed["command"]["arguments"]["request"]),
                    )
                )
            if authority is not None:
                overrides.enter_context(
                    patch.object(clients, "policy", return_value=copy.deepcopy(authority[0]))
                )
                overrides.enter_context(
                    patch.object(clients, "binding", return_value=copy.deepcopy(authority[1]))
                )
                overrides.enter_context(patch.object(clients, "OWNER", authority[1]["authority"]))
            folder, journal, root, client, command, checkpoints, source_config, policy, binding = (
                client_owner.fixture()
            )
        held = client.begin(root, command, request_id=seed["id"] if seed else None)
        client.prepare_submission(root, held["request_digest"])
        native_checkpoints = checkpoints
        if getattr(self, "registered_store_separate", False):
            import shutil

            from test_checkpoint_delta import Rpc

            from collegium_pipeline.recovery import Checkpoints

            rpc = Rpc(
                folder / "registered-store",
                owner=client.writer["automation_id"],
                project=source_config["project_id"],
            )
            shutil.copytree(checkpoints.http.directory, rpc.directory)
            registered = copy.deepcopy(source_config)
            registered["recovery_store"]["automation_id"] = "aut_" + "9" * 32
            native_checkpoints = Checkpoints(registered, rpc, rpc.key)
        _, snapshot = native_checkpoints.get()
        journal_bytes = base64.b64decode(snapshot["journal"], validate=True)
        packed = pack(snapshot, legacy=not getattr(checkpoints, "high_compression", False))
        checkpoint = hashlib.sha256(packed).hexdigest()
        store_owner = stores.AggregateSourceTests()
        self.addCleanup(store_owner.doCleanups)
        source, http, store_row, _, _ = store_owner.fixture()
        old_get = http.request.side_effect
        store_row["id"] = "aut_" + "9" * 32
        store_row["project_id"] = client.writer["project_id"]
        store_code, _ = old_get("GET", "/api/automations/" + store_row["id"] + "/code")
        if getattr(self, "native_rpc_store", False):
            store_row = {"id": store_row["id"], **copy.deepcopy(checkpoints.http.row)}
            store_code = copy.deepcopy(checkpoints.http.code)
            store_code["current"]["version"] = 3
        source.update(
            project_id=client.writer["project_id"],
            automation_id=client.writer["automation_id"],
            repositories={"org/repo": 123},
        )
        source["recovery_store"].update(
            automation_id=store_row["id"],
            owner=client.writer["automation_id"],
            approved_digest=origin.binding_digest(store_row, store_code),
        )
        row = {
            "id": source["automation_id"],
            "project_id": source["project_id"],
            "status": "paused",
            "running_run_id": None,
            "target": {"kind": "script", "command": "python3 controller/entry.py"},
        }
        code = {"current": {"version": 2, "files": {"entry.py": "old approved source"}}}
        run = {
            "id": client.writer["run_id"],
            "automation_id": client.writer["automation_id"],
            "status": "failed",
            "code_ref": "v2",
            "attempts": [{"id": client.writer["attempt_id"], "n": 1, "status": "failed"}],
        }
        run["item"] = {
            "source": "manual",
            "event": {"type": "lap.automation.manual", "data": {"action": "deliver"}},
        }
        source["approved_digest"] = origin.binding_digest(row, code)
        source_path = "/api/automations/" + source["automation_id"]

        seen_heads = {checkpoint: 2}
        exports = []
        if getattr(self, "export_checkpoint_reads", False):
            rpc = native_checkpoints.http
            request = rpc.request

            def exported_request(method, path, payload=None):
                result, headers = request(method, path, payload)
                if method == "POST":
                    # Every completed command exports state, including head/read.
                    number = 1000 + len(exports)
                    native = rpc.rows[0]
                    native.update(
                        id=f"run_{number:032x}",
                        automation_id=store_row["id"],
                        code_ref="v3",
                        attempts=[
                            {
                                "id": f"att_{number:032x}",
                                "status": "succeeded",
                                "ended_at": number * 10,
                            }
                        ],
                    )
                    exports.append((number, copy.deepcopy(native)))
                    result["run"]["id"] = native["id"]
                return result, headers

            self.enterContext(patch.object(rpc, "request", exported_request))

        def store_head():
            # Native metadata/archive GETs do not execute another RPC command.
            return json.loads(
                (native_checkpoints.http.directory / "delivery/head.json").read_text()
            )

        def get(method, path):
            self.assertEqual(method, "GET")
            value = (
                row
                if path == source_path
                else code
                if path == source_path + "/code"
                else run
                if path == source_path + "/runs/" + run["id"]
                else None
            )
            if value is not None:
                return copy.deepcopy(value), {}
            if getattr(self, "native_rpc_store", False):
                if path == "/api/automations/" + store_row["id"]:
                    return copy.deepcopy(store_row), {}
                if path == "/api/automations/" + store_row["id"] + "/code":
                    return copy.deepcopy(store_code), {}
            if exports:
                number, latest = exports[-1]
                if path.endswith("/state/versions"):
                    return {
                        "current": number,
                        "versions": [
                            {
                                "version": number,
                                "committed_at": number * 10,
                                "is_current": True,
                                "written_by_attempt": latest["attempts"][0]["id"],
                            }
                        ],
                    }, {}
                if path.endswith("/runs?limit=32"):
                    return {"runs": [{"id": row["id"]} for _, row in exports[-32:][::-1]]}, {}
                if "/runs/" in path:
                    return next(
                        copy.deepcopy(row) for _, row in exports if path.endswith("/" + row["id"])
                    ), {}
            current_head = store_head()["checkpoint"]
            advanced = current_head != checkpoint
            if advanced:
                version = seen_heads.setdefault(current_head, max(seen_heads.values()) + 1)
                http.fixture_versions.update(
                    current=version,
                    versions=[
                        {
                            "version": version,
                            "committed_at": version * 10,
                            "is_current": True,
                            "written_by_attempt": "att_" + current_head[:32],
                        }
                    ],
                )
            value, metadata = old_get(method, path)
            if advanced and path.endswith("/runs?limit=32"):
                value = {"runs": [{"id": "run_" + current_head[32:]}]}
            if "/runs/" in path:
                value["automation_id"] = store_row["id"]
                if advanced:
                    value.update(
                        id="run_" + current_head[32:],
                        code_ref="v3",
                        status="succeeded",
                        attempts=[
                            {
                                "id": "att_" + current_head[:32],
                                "status": "succeeded",
                                "ended_at": version * 10,
                            }
                        ],
                    )
            return value, metadata

        http.request.side_effect = get
        self.enterContext(patch.object(native_reply, "JsonHttp", return_value=http))

        def download(argv, **kwargs):
            self.assertEqual(argv[0], "curl")
            self.assertNotIn("--location", argv)
            self.assertIn(
                "/state?version="
                + str(exports[-1][0] if exports else http.fixture_versions["current"]),
                kwargs["input"],
            )
            from collegium_pipeline.checkpoint_codec import _head_value

            current_snapshot = _head_value(
                native_checkpoints.http.directory / "delivery", store_head()
            )
            current_packed = pack(
                current_snapshot, legacy=not getattr(checkpoints, "high_compression", False)
            )
            current_checkpoint = hashlib.sha256(current_packed).hexdigest()
            self.assertEqual(current_checkpoint, store_head()["checkpoint"])
            with tarfile.open(argv[argv.index("--output") + 1], "w") as archive:
                contents = [
                    (
                        "checkpoints/delivery/head.json",
                        json.dumps(
                            {"size": len(current_packed), "checkpoint": current_checkpoint}
                        ).encode(),
                    )
                ]
                contents += [
                    (
                        f"checkpoints/delivery/{current_checkpoint}/{i // 120_000}",
                        current_packed[i : i + 120_000],
                    )
                    for i in range(0, len(current_packed), 120_000)
                ]
                for name, data in contents:
                    member = tarfile.TarInfo(name)
                    member.size = len(data)
                    archive.addfile(member, io.BytesIO(data))
            return SimpleNamespace(returncode=0)

        self.enterContext(patch.object(sources.subprocess, "run", side_effect=download))
        return SimpleNamespace(
            source=source,
            http=http,
            row=row,
            code=code,
            run=run,
            client=client,
            journal=journal,
            root=root,
            policy=policy,
            binding=binding,
            journal_bytes=journal_bytes,
            source_path=source_path,
            download=download,
            folder=folder,
            config=source_config,
            checkpoints=checkpoints,
            registered_checkpoints=native_checkpoints,
        )

    def capture(self, f):
        return bindings.capture_source_upgrade(
            f.source, f.policy, f.binding["authority"]["project_id"], f.http
        )

    def test_complete_source_and_store_custody_is_captured_without_changing_original_requests(self):
        f = self.fixture()
        before = list(f.journal.connection.iterdump())
        original = copy.deepcopy(f.client.binding)
        capture = self.capture(f)
        self.assertEqual(self.capture(f), capture)
        self.assertEqual(capture["binding"], original)
        self.assertEqual(capture["producer"]["writer"], f.client.writer)
        self.assertEqual(capture["producer"]["code_ref"], "v2")
        self.assertEqual(capture["store"]["code_ref"], "v3")
        self.assertEqual(capture["journal_sha256"], hashlib.sha256(f.journal_bytes).hexdigest())
        self.assertEqual(
            capture["journal"]["tables"]["aggregate_client_requests"]["states"], {"1": 1}
        )
        self.assertEqual(capture["events"]["rows"], len(f.journal.events(f.root)))
        self.assertFalse(capture["native_grant"])
        self.assertFalse(capture["executable_migration"])
        self.assertEqual(list(f.journal.connection.iterdump()), before)
        self.assertEqual(f.client.binding, original)
        self.assertTrue(all(call.args[0] == "GET" for call in f.http.request.call_args_list))

    def test_source_code_or_original_writer_mismatch_stays_held(self):
        f = self.fixture()
        f.run["code_ref"] = "v1"
        with self.assertRaisesRegex(Denied, "source_upgrade_original_producer_differ"):
            self.capture(f)
        f.run["code_ref"] = "v2"
        f.row["running_run_id"] = f.run["id"]
        with self.assertRaisesRegex(Denied, "upgrade_authority_not_idle"):
            self.capture(f)

    def committed_successor(self):
        from test_aggregate_custody import KEY

        owner = transitions.AuthorityUpgradeTransitionTests()
        self.addCleanup(owner.doCleanups)
        g, authority_owner, config, writer, event, plan, row, run, directory = owner.transition()
        if getattr(self, "match_authority_request", False):
            self.seed_request = copy.deepcopy(g.request)
        f = self.fixture(authority=(g.policy, g.binding))
        hook = getattr(self, "before_source_upgrade", None)
        if hook is not None:
            hook(g, f)
        capture = self.capture(f)
        f.code["current"] = {"version": 3, "files": {"entry.py": "reviewed successor source"}}
        successor = copy.deepcopy(f.source)
        successor["approved_digest"] = origin.binding_digest(f.row, f.code)
        successor["source_upgrade"] = capture
        config["sources"] = [successor]
        authority_path = "/api/automations/" + authority_owner["automation_id"]
        source_get, authority_get = f.http.request.side_effect, g.http.request.side_effect
        store_path = "/api/automations/" + f.source["recovery_store"]["automation_id"]

        original_authority_run = copy.deepcopy(g.run)

        def get(method, path):
            if path == authority_path + "/runs/" + original_authority_run["id"]:
                return copy.deepcopy(original_authority_run), {}
            old_ack = getattr(g, "old_ack_run", None)
            if old_ack is not None and path == authority_path + "/runs/" + old_ack["id"]:
                return copy.deepcopy(old_ack), {}
            if path.startswith(f.source_path) or path.startswith(store_path):
                return source_get(method, path)
            value, metadata = authority_get(method, path)
            if path == authority_path + "/code":
                value["current"]["files"][native_execution.SETTINGS] = json.dumps(config)
            return value, metadata

        g.http.request.side_effect = get
        self.enterContext(patch.object(native_reply, "JsonHttp", return_value=g.http))
        actor.upgrade_exchange(directory, config, writer, event, g.http, KEY, plan)
        run["status"] = "succeeded"
        run["attempts"][0].update(status="succeeded", ended_at=12)
        g.run.clear()
        g.run.update(copy.deepcopy(run))
        g.versions.update(
            current=3,
            versions=[
                {
                    "version": 3,
                    "committed_at": 12,
                    "written_by_attempt": writer["attempt_id"],
                    "is_current": True,
                }
            ],
        )
        row["running_run_id"] = None
        code, _ = get("GET", authority_path + "/code")
        binding = copy.deepcopy(g.binding)
        binding["authority"]["approved_digest"] = origin.binding_digest(row, code)

        def download(argv, **kwargs):
            if store_path in kwargs["input"]:
                return f.download(argv, **kwargs)
            self.assertIn(
                authority_path + "/state?version=" + str(g.versions["current"]), kwargs["input"]
            )
            current_blob = (directory / state_file.NAME).read_bytes()
            with tarfile.open(argv[argv.index("--output") + 1], "w") as archive:
                member = tarfile.TarInfo(state_file.NAME)
                member.size = len(current_blob)
                archive.addfile(member, io.BytesIO(current_blob))
            return SimpleNamespace(returncode=0)

        self.enterContext(patch.object(sources.subprocess, "run", side_effect=download))
        g.authority_directory = directory
        g.authority_config = config
        return f, g, binding, capture, successor, download

    def test_committed_approved_successor_verifies_the_original_source_checkpoint_without_rebinding(
        self,
    ):
        f, g, binding, capture, successor, _ = self.committed_successor()
        before = list(f.journal.connection.iterdump())
        result = bindings.reviewed_source_upgrade(
            binding, f.policy, binding["authority"]["project_id"], successor, g.http
        )
        self.assertEqual(result["capture"], capture)
        self.assertEqual(result["source"], successor)
        self.assertEqual(result["source_code_ref"], "v3")
        self.assertEqual(result["native"]["code_ref"], "v4")
        self.assertFalse(result["native_grant"])
        self.assertFalse(result["executable_migration"])
        self.assertEqual(list(f.journal.connection.iterdump()), before)
        with self.assertRaisesRegex(Denied, "aggregate_binding_change_requires_migration"):
            client_hold.Holds(
                f.journal, binding, f.policy, binding["authority"]["project_id"], f.client.writer
            )
        self.assertTrue(all(call.args[0] == "GET" for call in g.http.request.call_args_list))

    def test_store_head_change_during_reviewed_preflight_cannot_verify_old_custody(self):
        f, g, binding, _, successor, download = self.committed_successor()
        store_path = "/api/automations/" + f.source["recovery_store"]["automation_id"]

        def advance(argv, **kwargs):
            reply = download(argv, **kwargs)
            if store_path in kwargs["input"]:
                f.http.fixture_versions["current"] = 3
                f.http.fixture_versions["versions"][0]["version"] = 3
            return reply

        with patch.object(sources.subprocess, "run", side_effect=advance):
            with self.assertRaisesRegex(Denied, "source_checkpoint_head_changed"):
                bindings.reviewed_source_upgrade(
                    binding, f.policy, binding["authority"]["project_id"], successor, g.http
                )


class ManualClientMigrationTests(unittest.TestCase):
    capture = SourceUpgradeTests.capture
    committed_successor = SourceUpgradeTests.committed_successor

    def fixture(self, *, authority=None):
        from collegium_pipeline.domain import Task
        from scripts.aggregate import admission

        f = SourceUpgradeTests.fixture(self, authority=authority)
        phase_root = f.journal.admit(
            Task("text", "phase-only-source-upgrade", "org/repo", "phase", "phase"),
            f.journal.get(f.root)["config_digest"],
        )
        job = f.journal.admit(
            Task("text", phase_root + ":0:planning:0", "org/repo", "job", "job"),
            f.journal.get(f.root)["config_digest"],
            purpose="delivery_worker",
        )
        flow = admission.WorkerAdmissions(f.client, f.http)
        flow.register_root(
            phase_root,
            {
                "root": phase_root,
                "domains": ["global", "project:" + f.client.writer["project_id"], "repository:123"],
                "tokens": {"work": 60, "validation": 20, "review": 20},
            },
            {"work": 20, "validation": 20, "review": 20},
        )
        with patch.object(f.client, "begin", side_effect=RuntimeError("before phase begin")):
            with self.assertRaisesRegex(RuntimeError, "before phase begin"):
                flow.ensure_job(phase_root, job, "work")
        f.phase_root = phase_root
        f.phase = json.loads(
            f.journal.connection.execute(
                "SELECT document FROM aggregate_admission_steps WHERE root=?", (phase_root,)
            ).fetchone()[0]
        )
        # A pre-metadata journal has original UUID rows but no origin sidecars.
        f.journal.connection.execute("DROP TABLE aggregate_client_request_bindings")
        f.journal.connection.execute("DROP TABLE aggregate_client_binding_anchors")
        bindings.durable_tick(f.journal, f.root, f.client.native)
        return f

    def manual(self):
        from collegium_pipeline.recovery import WriteAhead

        f, g, binding, capture, successor, _ = self.committed_successor()
        event = {"action": "deliver", "operation": "migrate-client", "root": f.root}
        writer = {**f.client.writer, "run_id": "run_" + "7" * 32, "attempt_id": "att_" + "8" * 32}
        run = {
            "id": writer["run_id"],
            "automation_id": writer["automation_id"],
            "status": "running",
            "code_ref": "v3",
            "started_by": {"kind": "person", "id": "usr_" + "6" * 32},
            "attempts": [{"id": writer["attempt_id"], "n": 1, "status": "running"}],
            "item": {"source": "manual", "event": {"type": "lap.automation.manual", "data": event}},
        }
        f.row["running_run_id"] = writer["run_id"]
        original_get = g.http.request.side_effect

        def get(method, path):
            if path == f.source_path + "/runs/" + writer["run_id"]:
                self.assertEqual(method, "GET")
                return copy.deepcopy(run), {}
            return original_get(method, path)

        g.http.request.side_effect = get
        native = {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")}
        f.journal.before_effect = WriteAhead(
            f.config, f.journal, f.folder / "state/artifacts", f.checkpoints, native
        ).save
        return f, g, binding, capture, writer, event, run

    def migrate(self, f, g, binding, writer, event):
        return bindings.migrate_client_binding(
            f.journal, binding, f.policy, binding["authority"]["project_id"], writer, event, g.http
        )

    def test_manual_cutover_preserves_unknown_request_and_phase_then_repeats_without_writing(self):
        f, g, binding, capture, writer, event, _ = self.manual()
        original_requests = [
            tuple(r)
            for r in f.journal.connection.execute("SELECT * FROM aggregate_client_requests")
        ]
        phase = copy.deepcopy(f.phase)
        root_document = f.journal.connection.execute(
            "SELECT document FROM aggregate_admission_roots WHERE root=?", (f.phase_root,)
        ).fetchone()[0]
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock

        from collegium_pipeline.recovery import WriteAhead, restore_checkpoint
        from collegium_pipeline.store import Journal

        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        restore_checkpoint(f.config, state, f.checkpoints, g.http, Mock())
        f.journal.close()
        f.journal = Journal(state / "journal.sqlite3")
        self.addCleanup(f.journal.close)
        f.journal.before_effect = WriteAhead(
            f.config,
            f.journal,
            state / "artifacts",
            f.checkpoints,
            {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")},
        ).save
        result = self.migrate(f, g, binding, writer, event)
        self.assertEqual(result["state"], "checkpointed")
        self.assertFalse(result["native_grant"])
        self.assertEqual(
            [
                tuple(r)
                for r in f.journal.connection.execute("SELECT * FROM aggregate_client_requests")
            ],
            original_requests,
        )
        self.assertEqual(
            f.journal.connection.execute(
                "SELECT document FROM aggregate_admission_roots WHERE root=?", (f.phase_root,)
            ).fetchone()[0],
            root_document,
        )
        self.assertEqual(
            json.loads(
                f.journal.connection.execute(
                    "SELECT document FROM aggregate_admission_steps WHERE root=?", (f.phase_root,)
                ).fetchone()[0]
            ),
            phase,
        )
        self.assertEqual(
            json.loads(
                f.journal.connection.execute(
                    "SELECT document FROM aggregate_client_binding WHERE id=1"
                ).fetchone()[0]
            ),
            binding,
        )
        self.assertEqual(
            f.journal.connection.execute(
                "SELECT binding_digest FROM aggregate_client_request_bindings "
                "WHERE request_digest=?",
                (phase["request_digest"],),
            ).fetchone()[0],
            bindings.digest(capture["binding"]),
        )
        before = list(f.journal.connection.iterdump())
        head = f.checkpoints.head()
        duplicate = self.migrate(f, g, binding, writer, event)
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["migration_id"], result["migration_id"])
        self.assertEqual(duplicate["checkpoint"], result["checkpoint"])
        self.assertEqual(f.checkpoints.head(), head)
        self.assertEqual(list(f.journal.connection.iterdump()), before)
        self.assertEqual(
            f.journal.connection.execute(
                "SELECT COUNT(*) FROM aggregate_client_binding_migrations"
            ).fetchone()[0],
            1,
        )

    def test_failed_first_fence_resumes_same_migration_and_original_journal(self):
        f, g, binding, _, writer, event, _ = self.manual()
        from collegium_pipeline.store import CheckpointError

        before = [
            tuple(r)
            for r in f.journal.connection.execute("SELECT * FROM aggregate_client_requests")
        ]
        with patch.object(
            f.checkpoints, "put", side_effect=RuntimeError("before native checkpoint")
        ):
            with self.assertRaisesRegex(CheckpointError, "before native checkpoint"):
                self.migrate(f, g, binding, writer, event)
        document = bindings._migration_document(f.journal.connection, binding)
        self.assertIsNotNone(document)
        result = self.migrate(f, g, binding, writer, event)
        self.assertEqual(result["migration_id"], document["migration_id"])
        self.assertEqual(
            [
                tuple(r)
                for r in f.journal.connection.execute("SELECT * FROM aggregate_client_requests")
            ],
            before,
        )
        self.assertTrue(self.migrate(f, g, binding, writer, event)["duplicate"])

    def test_non_person_cannot_change_the_journal(self):
        f, g, binding, _, writer, event, run = self.manual()
        before = list(f.journal.connection.iterdump())
        run["started_by"]["kind"] = "api_key"
        with self.assertRaisesRegex(Denied, "client_migration_requires_native_person_event"):
            self.migrate(f, g, binding, writer, event)
        self.assertEqual(list(f.journal.connection.iterdump()), before)

    def test_committed_fence_with_lost_reply_cold_restores_same_migration_without_another_write(
        self,
    ):
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock

        from collegium_pipeline.recovery import WriteAhead, restore_checkpoint
        from collegium_pipeline.store import CheckpointError, Journal

        f, g, binding, _, writer, event, run = self.manual()
        original = [
            tuple(r)
            for r in f.journal.connection.execute("SELECT * FROM aggregate_client_requests")
        ]
        put = f.checkpoints.put

        def lost_reply(value, parent):
            put(value, parent)
            raise RuntimeError("committed checkpoint reply lost")

        with patch.object(f.checkpoints, "put", side_effect=lost_reply):
            with self.assertRaisesRegex(CheckpointError, "committed checkpoint reply lost"):
                self.migrate(f, g, binding, writer, event)
        document = bindings._migration_document(f.journal.connection, binding)
        committed_head = f.checkpoints.head()
        run["status"] = "failed"
        run["attempts"][0]["status"] = "failed"
        f.row["running_run_id"] = None
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        restore_checkpoint(f.config, state, f.checkpoints, g.http, Mock())
        f.journal.close()
        f.journal = Journal(state / "journal.sqlite3")
        self.addCleanup(f.journal.close)
        current = {**writer, "run_id": "run_" + "a" * 32, "attempt_id": "att_" + "b" * 32}
        next_run = copy.deepcopy(run)
        next_run.update(
            id=current["run_id"],
            status="running",
            attempts=[{"id": current["attempt_id"], "n": 1, "status": "running"}],
        )
        f.row["running_run_id"] = current["run_id"]
        previous_get = g.http.request.side_effect

        def get(method, path):
            if path == f.source_path + "/runs/" + current["run_id"]:
                self.assertEqual(method, "GET")
                return copy.deepcopy(next_run), {}
            return previous_get(method, path)

        g.http.request.side_effect = get
        f.journal.before_effect = WriteAhead(
            f.config,
            f.journal,
            state / "artifacts",
            f.checkpoints,
            {k: current[k] for k in ("automation_id", "run_id", "attempt_id")},
        ).save
        result = self.migrate(f, g, binding, current, event)
        self.assertTrue(result["duplicate"])
        self.assertEqual(result["migration_id"], document["migration_id"])
        self.assertEqual(f.checkpoints.head(), committed_head)
        self.assertEqual(
            [
                tuple(r)
                for r in f.journal.connection.execute("SELECT * FROM aggregate_client_requests")
            ],
            original,
        )
        self.assertEqual(
            f.journal.connection.execute(
                "SELECT COUNT(*) FROM aggregate_client_binding_migrations"
            ).fetchone()[0],
            1,
        )


class ClientHistoryCustodyTests(unittest.TestCase):
    fixture = ManualClientMigrationTests.fixture
    capture = ManualClientMigrationTests.capture
    committed_successor = ManualClientMigrationTests.committed_successor
    manual = ManualClientMigrationTests.manual
    migrate = ManualClientMigrationTests.migrate

    def upgraded(self):
        from collegium_pipeline.recovery import WriteAhead
        from collegium_pipeline.store import Journal

        f, g, binding, capture, writer, event, _ = self.manual()
        self.migrate(f, g, binding, writer, event)
        f.journal.close()
        f.journal = Journal(f.folder / "state/journal.sqlite3")
        self.addCleanup(f.journal.close)
        f.journal.before_effect = WriteAhead(
            f.config,
            f.journal,
            f.folder / "state/artifacts",
            f.checkpoints,
            {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")},
        ).save
        client = client_hold.Holds(
            f.journal, binding, f.policy, binding["authority"]["project_id"], writer
        )
        wanted = client_hold.pending(f.journal, f.root)["document"]["request_digest"]
        return f, g, client, capture, wanted

    def test_committed_native_history_gates_old_requests_roots_and_fresh_current_requests(self):
        from collegium_pipeline.domain import Task

        f, g, client, capture, wanted = self.upgraded()
        with self.assertRaisesRegex(Denied, "request_binding_requires_authenticated_migration"):
            bindings.binding_for_request(client, f.root, wanted)
        verified = bindings.authorize_client_history(client, g.http)
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["transitions"], 1)
        self.assertFalse(verified["native_grant"])
        self.assertEqual(bindings.binding_for_request(client, f.root, wanted), capture["binding"])
        self.assertEqual(
            bindings.binding_for_phase(client, f.phase_root, "reserve", f.phase), capture["binding"]
        )
        self.assertEqual(bindings.binding_for_root(client, f.phase_root), capture["binding"])
        from scripts.aggregate import admission

        original_root = json.loads(
            f.journal.connection.execute(
                "SELECT document FROM aggregate_admission_roots WHERE root=?", (f.phase_root,)
            ).fetchone()[0]
        )
        admission.WorkerAdmissions(client, g.http).register_root(
            f.phase_root,
            original_root["reservation"],
            original_root["maxima"],
            max_phase_generations=original_root["max_phase_generations"],
            allow_job_abandonment=original_root["allow_job_abandonment"],
        )
        self.assertEqual(
            json.loads(
                f.journal.connection.execute(
                    "SELECT document FROM aggregate_admission_roots WHERE root=?", (f.phase_root,)
                ).fetchone()[0]
            ),
            original_root,
        )
        self.assertEqual(
            len(
                [
                    e
                    for e in f.journal.events(f.phase_root)
                    if e["kind"] == "aggregate_admission_root_registered"
                ]
            ),
            1,
        )
        root = f.journal.admit(
            Task("text", "after-migration", "org/repo", "new", "new"),
            f.journal.get(f.root)["config_digest"],
        )
        command = copy.deepcopy(
            client_hold.pending(f.journal, f.root)["document"]["request"]["command"]
        )
        command["arguments"]["request"]["root"] = root
        command["origin"] = client.writer
        fresh = client.begin(root, command)
        self.assertEqual(
            bindings.binding_for_request(client, root, fresh["request_digest"]), client.binding
        )
        self.assertEqual(bindings.binding_for_request(client, f.root, wanted), capture["binding"])

    def test_cold_reader_authenticates_native_history_without_controller_or_mutations(self):
        f, g, client, capture, wanted = self.upgraded()
        reader = SimpleNamespace(journal=f.journal, binding=client.binding, writer=client.writer)
        before = tuple(f.journal.connection.iterdump())
        checkpoint = f.checkpoints.head()
        calls = len(g.http.request.call_args_list)
        self.assertIs(bindings.reader_history(reader, g.http), reader)
        self.assertEqual(bindings.binding_for_request(reader, f.root, wanted), capture["binding"])
        self.assertEqual(
            bindings.binding_for_phase(reader, f.phase_root, "reserve", f.phase),
            capture["binding"],
        )
        self.assertEqual(bindings.binding_for_root(reader, f.phase_root), capture["binding"])
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.assertEqual(f.checkpoints.head(), checkpoint)
        observed = g.http.request.call_args_list[calls:]
        self.assertTrue(observed)
        self.assertTrue(all(call.args[0] == "GET" for call in observed))

    def test_cold_reader_without_native_access_keeps_original_journal_held(self):
        f, _, client, _, wanted = self.upgraded()
        reader = SimpleNamespace(journal=f.journal, binding=client.binding, writer=client.writer)
        before = tuple(f.journal.connection.iterdump())
        checkpoint = f.checkpoints.head()
        with self.assertRaisesRegex(Denied, "historical_receipt_requires_native_source_access"):
            bindings.reader_history(reader, None)
        with self.assertRaisesRegex(Denied, "request_binding_requires_authenticated_migration"):
            bindings.binding_for_request(reader, f.root, wanted)
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.assertEqual(f.checkpoints.head(), checkpoint)

    def test_old_request_cannot_be_relabelled_with_the_current_anchor(self):
        f, g, client, _, wanted = self.upgraded()
        bindings.authorize_client_history(client, g.http)
        f.journal.connection.execute(
            "UPDATE aggregate_client_request_bindings SET binding_digest=? WHERE request_digest=?",
            (bindings.digest(client.binding), wanted),
        )
        with self.assertRaisesRegex(Denied, "request_binding_issued_interval_differ"):
            bindings.binding_for_request(client, f.root, wanted)


class NativeAckHistoryTests(unittest.TestCase):
    match_authority_request = True
    fixture = ManualClientMigrationTests.fixture
    capture = ManualClientMigrationTests.capture
    committed_successor = ManualClientMigrationTests.committed_successor
    manual = ManualClientMigrationTests.manual
    migrate = ManualClientMigrationTests.migrate
    upgraded = ClientHistoryCustodyTests.upgraded

    def before_source_upgrade(self, g, f):
        import test_aggregate_native_state as native_fixtures

        _, _, row, code, _, _ = native_fixtures.AggregateNativeStateTests().fixture()
        self.assertEqual(
            origin.binding_digest(row, code), g.binding["authority"]["approved_digest"]
        )
        path = "/api/automations/" + g.writer["automation_id"]
        original_get = g.http.request.side_effect

        def before(method, url):
            if url == path:
                return copy.deepcopy(row), {}
            if url == path + "/code":
                return copy.deepcopy(code), {}
            return original_get(method, url)

        f.run["status"] = "running"
        f.run["attempts"][0]["status"] = "running"
        f.row["running_run_id"] = f.run["id"]
        g.http.request.side_effect = before
        try:
            with (
                patch.object(native_reply, "JsonHttp", return_value=g.http),
                patch.object(sources.subprocess, "run", side_effect=g.download),
            ):
                f.client.observe(f.root, bindings.digest(g.request), g.http)
                if getattr(self, "prepare_old_ack", False):
                    ack = f.client.prepare_ack(f.root, bindings.digest(g.request))["payload"][
                        "data"
                    ]["ack"]
                    native_run = "run_" + "c" * 32
                    native_item = "itm_1796253264547003851_abcdef123457"
                    g.old_ack_run = {
                        "id": native_run,
                        "automation_id": g.writer["automation_id"],
                        "status": "failed",
                        "code_ref": "v3",
                        "ended_at": 11,
                        "item_id": native_item,
                        "attempts": [
                            {"id": "att_" + "d" * 32, "n": 1, "status": "failed", "ended_at": 11}
                        ],
                        "item": {
                            "id": native_item,
                            "automation_id": g.writer["automation_id"],
                            "source": "manual",
                            "event": {
                                "type": "lap.automation.manual",
                                "data": {"action": "aggregate", "operation": "ack", "ack": ack},
                            },
                        },
                    }
                    f.client.record_ack_receipt(
                        f.root,
                        bindings.digest(g.request),
                        item_id=native_item,
                        native_run=native_run,
                    )
        finally:
            g.http.request.side_effect = original_get
        f.run["status"] = "failed"
        f.run["attempts"][0]["status"] = "failed"
        f.row["running_run_id"] = None

    def test_native_authorization_accepts_original_receipt_only_through_committed_migration(self):
        f, g, client, capture, wanted = self.upgraded()
        bindings.authorize_client_history(client, g.http)
        prepared = client.prepare_ack(f.root, wanted)
        ack = prepared["payload"]["data"]["ack"]
        self.finish_ack(f, g, client, capture, wanted, ack)
        from collegium_pipeline.store import Journal
        from scripts.aggregate import consumption

        # Open the durable journal without a live Controller or a write fence.
        f.journal.close()
        f.journal = Journal(f.folder / "state/journal.sqlite3")
        self.addCleanup(f.journal.close)
        reader = SimpleNamespace(journal=f.journal, binding=client.binding, writer=client.writer)
        original = tuple(f.journal.connection.iterdump())
        checkpoint = f.checkpoints.head()
        native_calls = len(g.http.request.call_args_list)
        bindings.reader_history(reader, g.http)
        request, observed = consumption._observed(reader, f.root, wanted)
        self.assertEqual(request["request"], g.request)
        self.assertEqual(observed["authority_binding"], capture["binding"])
        self.assertNotEqual(observed["authority_binding"], client.binding)
        self.assertEqual(tuple(f.journal.connection.iterdump()), original)
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertTrue(
            all(call.args[0] == "GET" for call in g.http.request.call_args_list[native_calls:])
        )

    def finish_ack(self, f, g, client, capture, wanted, ack):
        before = json.loads(
            f.journal.connection.execute(
                "SELECT document FROM aggregate_client_observations WHERE request_digest=?",
                (wanted,),
            ).fetchone()[0]
        )
        self.assertEqual(before["authority_binding"], capture["binding"])
        current_config = g.authority_config
        result = origin.authorize_ack(
            ack,
            f.policy,
            current_config["sources"],
            g.http,
            lambda source, **options: sources.read_snapshot(source, g.http, **options),
            client.binding["authority"],
        )
        self.assertEqual(result["ack"], ack)
        self.assertEqual(result["root"], f.root)
        self.assertFalse(result["native_grant"])
        self.assertEqual(ack["request"], g.request)

        from test_aggregate_custody import KEY

        auth_writer = {
            **client.binding["authority"],
            "run_id": "run_" + "9" * 32,
            "attempt_id": "att_" + "a" * 32,
        }
        del auth_writer["approved_digest"]
        auth_event = {"action": "aggregate", "operation": "ack", "ack": ack}
        auth_path = "/api/automations/" + auth_writer["automation_id"]
        item = "itm_1796253264547003850_abcdef123456"
        native_run = {
            "id": auth_writer["run_id"],
            "automation_id": auth_writer["automation_id"],
            "status": "running",
            "code_ref": "v4",
            "item_id": item,
            "attempts": [
                {
                    "id": auth_writer["attempt_id"],
                    "n": 1,
                    "status": "running",
                    "state_base_version": 3,
                }
            ],
            "item": {
                "id": item,
                "automation_id": auth_writer["automation_id"],
                "source": "manual",
                "event": {"type": "lap.automation.manual", "data": auth_event},
            },
        }
        original_get = g.http.request.side_effect
        row, _ = original_get("GET", auth_path)
        previous_run = copy.deepcopy(g.run)

        def running_ack(method, path):
            self.assertEqual(method, "GET")
            if path == auth_path:
                return {
                    **copy.deepcopy(row),
                    "running_run_id": native_run["id"]
                    if native_run["status"] == "running"
                    else None,
                }, {}
            if path == auth_path + "/runs/" + native_run["id"]:
                return copy.deepcopy(native_run), {}
            if path == auth_path + "/runs/" + previous_run["id"]:
                return copy.deepcopy(previous_run), {}
            if path == auth_path + "/runs?limit=32":
                return {"runs": [{"id": native_run["id"]}, {"id": previous_run["id"]}]}, {}
            return original_get(method, path)

        g.http.request.side_effect = running_ack
        client.record_ack_receipt(f.root, wanted, item_id=item, native_run=auth_writer["run_id"])
        target = bindings.ack_submission_target(client, g.http, ack, auth_writer["run_id"], item)
        self.assertEqual(target["authority_binding"], client.binding)
        self.assertEqual(target["code_ref"], "v4")
        self.assertNotEqual(target["authority_binding"], capture["binding"])
        directory = g.authority_directory
        original_state = state_file.decode(
            (directory / state_file.NAME).read_bytes(),
            f.policy,
            {k: auth_writer[k] for k in ("project_id", "automation_id")},
            KEY,
        )
        prepared_result = actor.exchange(
            directory,
            current_config,
            auth_writer,
            auth_event,
            g.http,
            KEY,
            lambda source, **options: sources.read_snapshot(source, g.http, **options),
        )
        self.assertTrue(prepared_result["requires_successful_native_commit"])
        self.assertEqual(prepared_result["state"], "prepared")
        self.assertEqual(prepared_result["ack_id"], ack["id"])
        native_run.update(status="succeeded", ended_at=50)
        native_run["attempts"][0].update(status="succeeded", ended_at=50)
        g.versions.update(
            current=4,
            versions=[
                {
                    "version": 4,
                    "committed_at": 50,
                    "written_by_attempt": auth_writer["attempt_id"],
                    "is_current": True,
                }
            ],
        )
        confirmed = client.confirm_ack(f.root, wanted, g.http)
        self.assertTrue(confirmed["acknowledged"])
        after_state = state_file.decode(
            (directory / state_file.NAME).read_bytes(),
            f.policy,
            {k: auth_writer[k] for k in ("project_id", "automation_id")},
            KEY,
        )
        self.assertEqual(
            json.loads(original_state["checkpoint"])["body"]["snapshot"],
            json.loads(after_state["checkpoint"])["body"]["snapshot"],
        )
        self.assertEqual(original_state["registry"], after_state["registry"])
        self.assertEqual(after_state["responses"], [])
        self.assertEqual(
            f.journal.connection.execute(
                "SELECT state FROM aggregate_client_requests WHERE request_digest=?", (wanted,)
            ).fetchone()[0],
            2,
        )
        self.assertEqual(
            json.loads(
                f.journal.connection.execute(
                    "SELECT document FROM aggregate_client_observations WHERE request_digest=?",
                    (wanted,),
                ).fetchone()[0]
            ),
            before,
        )


class InflightAckHistoryTests(unittest.TestCase):
    match_authority_request = True
    prepare_old_ack = True
    fixture = NativeAckHistoryTests.fixture
    capture = NativeAckHistoryTests.capture
    committed_successor = NativeAckHistoryTests.committed_successor
    manual = NativeAckHistoryTests.manual
    migrate = NativeAckHistoryTests.migrate
    upgraded = NativeAckHistoryTests.upgraded
    before_source_upgrade = NativeAckHistoryTests.before_source_upgrade
    finish_ack = NativeAckHistoryTests.finish_ack

    def test_exact_terminal_old_ack_rearms_once_and_keeps_original_request(self):
        f, g, client, capture, wanted = self.upgraded()
        bindings.authorize_client_history(client, g.http)
        old = copy.deepcopy(g.old_ack_run["item"]["event"]["data"]["ack"])
        original_request = copy.deepcopy(client_hold.pending(f.journal, f.root)["document"])
        result = client.rearm_ack(f.root, wanted, g.http)
        self.assertTrue(result["retry_ready"])
        self.assertFalse(result["may_post"])
        proof = [
            e["data"]
            for e in f.journal.events(f.root)
            if e["kind"] == "aggregate_ack_terminal_not_applied"
        ]
        self.assertEqual(len(proof), 1)
        self.assertEqual(proof[0]["historical_target"]["code_ref"], "v3")
        self.assertEqual(proof[0]["terminal"]["run_id"], g.old_ack_run["id"])
        self.assertEqual(client_hold.pending(f.journal, f.root)["document"], original_request)
        prepared = client.prepare_ack(f.root, wanted)
        new = prepared["payload"]["data"]["ack"]
        self.assertNotEqual(new["id"], old["id"])
        self.assertEqual(new["request"], old["request"])
        self.assertEqual(new["receipt_digest"], old["receipt_digest"])
        self.assertFalse(client.prepare_ack(f.root, wanted)["may_post"])
        self.finish_ack(f, g, client, capture, wanted, new)

    def test_running_old_ack_stays_held_without_new_ids_or_checkpoint(self):
        f, g, client, _, wanted = self.upgraded()
        bindings.authorize_client_history(client, g.http)
        g.old_ack_run["status"] = "running"
        g.old_ack_run["attempts"][0]["status"] = "running"
        before = list(f.journal.connection.iterdump())
        checkpoint = f.checkpoints.head()
        with self.assertRaisesRegex(Denied, "ack_native_run_not_exact_terminal"):
            client.rearm_ack(f.root, wanted, g.http)
        self.assertEqual(list(f.journal.connection.iterdump()), before)
        self.assertEqual(f.checkpoints.head(), checkpoint)


class PermanentBarrierHistoryTests(unittest.TestCase):
    fixture = ManualClientMigrationTests.fixture
    capture = ManualClientMigrationTests.capture
    committed_successor = ManualClientMigrationTests.committed_successor
    manual = ManualClientMigrationTests.manual
    migrate = ManualClientMigrationTests.migrate
    upgraded = ClientHistoryCustodyTests.upgraded

    def refused_job(self, f, client, label):
        from collegium_pipeline.domain import Task, select_model
        from collegium_pipeline.platform import Collegium, WorkerBinding, agent_digest
        from collegium_pipeline.store import CheckpointError
        from scripts.aggregate import job_abandonment

        job = f.journal.admit(
            Task("text", f.phase_root + ":0:planning:" + label, "org/repo", label, label),
            f.journal.get(f.phase_root)["config_digest"],
            purpose="delivery_worker",
        )
        selection = select_model("planner")
        agent = {
            "id": "agent_service",
            "project_id": client.writer["project_id"],
            "model": "openai/" + selection.model,
            "runtime": "aranarium-aws",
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

        def read_agent(method, path):
            self.assertEqual((method, path), ("GET", "/api/agents/agent_service"))
            return copy.deepcopy(agent), {}

        http = SimpleNamespace(request=read_agent)
        # The real missing-controller checkpoint guard refuses before session POST.
        with patch.object(f.journal, "aggregate_policy_required", True, create=True):
            with self.assertRaisesRegex(CheckpointError, "verified native controller"):
                Collegium(http).dispatch(
                    f.journal,
                    job,
                    f.journal.get(job)["version"],
                    binding=binding,
                    selection=selection,
                    prompt="Service barrier proof",
                    execution_enabled=True,
                )
        job_abandonment.abandon(client, f.phase_root, job)
        return job

    def before_source_upgrade(self, g, f):
        f.old_barrier_job = self.refused_job(f, f.client, "before-cutover")

    def test_old_and_new_barriers_use_their_own_birth_and_native_history_without_relaunch(self):
        from scripts.aggregate import job_abandonment, settlements

        f, g, client, capture, _ = self.upgraded()
        original_requests = list(
            f.journal.connection.execute(
                "SELECT request_digest,root,document,state FROM aggregate_client_requests"
            )
        )
        bindings.authorize_client_history(client, g.http)
        source = g.authority_config["sources"][0]

        def prove(job):
            command = {
                "operation": "absent_job",
                "arguments": {"job": job},
                "origin": client.writer,
            }
            before = f.journal.connection.execute("SELECT MAX(sequence)+1 FROM events").fetchone()[
                0
            ]
            return settlements.checked(
                f.journal.connection,
                command,
                f.phase_root,
                before,
                source,
                g.http,
                policy=f.policy,
                authority_binding=client.binding["authority"],
                source_code_ref="v3",
            )

        def barrier(job):
            return json.loads(
                f.journal.connection.execute(
                    "SELECT document FROM aggregate_job_abandonments WHERE job=?", (job,)
                ).fetchone()[0]
            )

        old = barrier(f.old_barrier_job)
        self.assertEqual(old["binding_digest"], bindings.digest(capture["binding"]))
        before_native = len(g.http.request.call_args_list)
        old_proof = prove(f.old_barrier_job)
        self.assertEqual(old_proof["kind"], "source_job_permanent_absence")
        job_abandonment.abandon(client, f.phase_root, f.old_barrier_job)
        self.assertEqual(barrier(f.old_barrier_job), old)
        self.assertEqual(prove(f.old_barrier_job), old_proof)
        self.assertEqual(
            len(
                [
                    e
                    for e in f.journal.events(f.phase_root)
                    if e["kind"] == "aggregate_job_permanently_abandoned" and e["data"] == old
                ]
            ),
            1,
        )

        fresh = self.refused_job(f, client, "after-cutover")
        self.assertEqual(barrier(fresh)["binding_digest"], bindings.digest(client.binding))
        self.assertNotEqual(barrier(fresh)["binding_digest"], old["binding_digest"])
        self.assertEqual(prove(fresh)["kind"], "source_job_permanent_absence")
        self.assertEqual(
            list(
                f.journal.connection.execute(
                    "SELECT request_digest,root,document,state FROM aggregate_client_requests"
                )
            ),
            original_requests,
        )
        self.assertTrue(
            all(call.args[0] == "GET" for call in g.http.request.call_args_list[before_native:])
        )
        self.assertFalse(
            any(
                e["kind"] in {"session_created", "launched"}
                for job in (f.old_barrier_job, fresh)
                for e in f.journal.events(job)
            )
        )

    def test_migrated_barrier_without_native_context_stays_held(self):
        from scripts.aggregate import settlements

        f, g, client, _, _ = self.upgraded()
        before = tuple(f.journal.connection.iterdump())
        command = {
            "operation": "absent_job",
            "arguments": {"job": f.old_barrier_job},
            "origin": client.writer,
        }
        with self.assertRaisesRegex(Denied, "source_migration_context_missing"):
            settlements.checked(
                f.journal.connection,
                command,
                f.phase_root,
                f.journal.connection.execute("SELECT MAX(sequence)+1 FROM events").fetchone()[0],
                g.authority_config["sources"][0],
                g.http,
            )
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)


class SourceEventHistoryTests(unittest.TestCase):
    fixture = ManualClientMigrationTests.fixture
    capture = ManualClientMigrationTests.capture
    committed_successor = ManualClientMigrationTests.committed_successor
    manual = ManualClientMigrationTests.manual
    migrate = ManualClientMigrationTests.migrate
    upgraded = ClientHistoryCustodyTests.upgraded

    def scenario(self):
        f, g, client, capture, _ = self.upgraded()
        pin = {
            "schema_version": "aggregate-source-pin/v1",
            **{k: capture["source"][k] for k in ("project_id", "automation_id", "approved_digest")},
            "policy_digest": bindings.digest(f.policy),
        }
        event = next(e for e in f.journal.events(f.root) if e["kind"] == "aggregate_command_intent")
        return f, g, client, pin, event

    def verify(self, f, g, client, pin, event):
        return bindings.source_event_history(
            f.journal,
            g.http,
            f.policy,
            client.binding["authority"]["project_id"],
            pin,
            f.client.writer,
            f.root,
            event,
        )

    def test_exact_captured_old_source_event_is_authenticated_without_a_write(self):
        f, g, client, pin, event = self.scenario()
        original = tuple(f.journal.connection.iterdump())
        checkpoint = f.checkpoints.head()
        calls = len(g.http.request.call_args_list)
        self.assertTrue(self.verify(f, g, client, pin, event))
        self.assertTrue(self.verify(f, g, client, pin, event))
        self.assertEqual(tuple(f.journal.connection.iterdump()), original)
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertTrue(
            all(call.args[0] == "GET" for call in g.http.request.call_args_list[calls:])
        )

    def test_earlier_writer_uses_its_own_identical_code_revision_in_captured_history(self):
        f, g, client, pin, event = self.scenario()
        writer = {
            **f.client.writer,
            "run_id": "run_" + "91" * 16,
            "attempt_id": "att_" + "92" * 16,
        }
        earlier = {
            "id": writer["run_id"],
            "automation_id": writer["automation_id"],
            "status": "failed",
            "code_ref": "v1",
            "attempts": [{"id": writer["attempt_id"], "n": 1, "status": "failed"}],
        }
        historical = {"current": {"version": 1, "files": {"entry.py": "old approved source"}}}
        self.assertEqual(origin.binding_digest(f.row, historical), pin["approved_digest"])
        original_get = g.http.request.side_effect

        def get(method, path):
            self.assertEqual(method, "GET")
            if path == f.source_path + "/runs/" + writer["run_id"]:
                return copy.deepcopy(earlier), {}
            if path == f.source_path + "/code?version=1":
                return copy.deepcopy(historical), {}
            return original_get(method, path)

        g.http.request.side_effect = get
        before, checkpoint = tuple(f.journal.connection.iterdump()), f.checkpoints.head()

        def verify():
            return bindings.source_event_history(
                f.journal,
                g.http,
                f.policy,
                client.binding["authority"]["project_id"],
                pin,
                writer,
                f.root,
                event,
            )

        for _ in range(2):
            self.assertTrue(verify())
        historical["current"]["files"]["entry.py"] = "different unapproved source"
        with self.assertRaisesRegex(Denied, "source_event_original_code_differ"):
            verify()
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.assertEqual(f.checkpoints.head(), checkpoint)

    def test_post_cutover_event_cannot_borrow_the_old_source_approval(self):
        f, g, client, pin, _ = self.scenario()
        f.journal.record(f.root, "service_source_provenance_note", {"after_cutover": True})
        event = f.journal.events(f.root)[-1]
        bindings.durable_tick(f.journal, f.root, client.native)
        original = tuple(f.journal.connection.iterdump())
        checkpoint = f.checkpoints.head()
        with self.assertRaisesRegex(Denied, "source_event_outside_captured_prefix"):
            self.verify(f, g, client, pin, event)
        self.assertEqual(tuple(f.journal.connection.iterdump()), original)
        self.assertEqual(f.checkpoints.head(), checkpoint)

    def test_controller_cold_configuration_authenticates_history_automatically(self):
        from scripts.aggregate import controller

        f, g, client, _, _ = self.scenario()
        settings = {
            "schema_version": "aggregate-source/v1",
            "authority_project": client.binding["authority"]["project_id"],
            "policy": f.policy,
            "budgets": {
                "delivery": {
                    "tokens": {"work": 60, "validation": 20, "review": 20},
                    "maximum": {"work": 20, "validation": 20, "review": 20},
                }
            },
        }
        config = {
            **f.config,
            "server": origin.DEV,
            "project_id": client.writer["project_id"],
            "repository_id": 123,
            "max_total_tokens": 100,
            "aggregate_admission": settings,
        }
        source = g.authority_config["sources"][0]
        pin = {
            "schema_version": "aggregate-source-pin/v1",
            **{k: source[k] for k in ("project_id", "automation_id", "approved_digest")},
            "policy_digest": bindings.digest(f.policy),
        }
        env = {
            bindings.VARIABLE: json.dumps(client.binding),
            controller.SOURCE_VARIABLE: json.dumps(pin),
        }
        before = tuple(f.journal.connection.iterdump())
        checkpoint = f.checkpoints.head()
        context = controller.configure(config, f.journal, env, g.http, client.native)
        self.assertIs(f.journal.aggregate_native_controller, context)
        original = client_hold.pending(f.journal, f.root)["document"]["request_digest"]
        self.assertNotEqual(
            bindings.binding_for_request(context.client, f.root, original), client.binding
        )
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.assertEqual(f.checkpoints.head(), checkpoint)


class MigrationRestoreCustodyTests(unittest.TestCase):
    fixture = ManualClientMigrationTests.fixture
    capture = ManualClientMigrationTests.capture
    committed_successor = ManualClientMigrationTests.committed_successor
    manual = ManualClientMigrationTests.manual
    migrate = ManualClientMigrationTests.migrate

    def staged(self, f):
        from collegium_pipeline.store import Journal

        _, snapshot = f.checkpoints.get()
        folder = f.folder / "custody-stage"
        folder.mkdir(exist_ok=True)
        path = folder / "journal.sqlite3"
        path.write_bytes(base64.b64decode(snapshot["journal"], validate=True))
        journal = Journal(path)
        self.addCleanup(journal.close)
        return journal

    def check(self, journal, f, g, binding, writer, event):
        return bindings.migration_restore_checked(
            journal, binding, f.policy, binding["authority"]["project_id"], writer, event, g.http
        )

    def test_signed_staging_before_and_after_cutover_preserves_every_original_obligation(self):
        f, g, binding, _, writer, event, _ = self.manual()
        staging = self.staged(f)
        before = tuple(staging.connection.iterdump())
        checkpoint = f.checkpoints.head()
        calls = len(g.http.request.call_args_list)
        proof = self.check(staging, f, g, binding, writer, event)
        self.assertIsNone(proof["migration_id"])
        self.assertFalse(proof["external_effects_reconciled"])
        self.assertFalse(proof["native_grant"])
        self.assertFalse(proof["journal_mutated"])
        self.assertEqual(tuple(staging.connection.iterdump()), before)
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertTrue(
            all(call.args[0] == "GET" for call in g.http.request.call_args_list[calls:])
        )
        staging.close()

        result = self.migrate(f, g, binding, writer, event)
        staging = self.staged(f)
        before = tuple(staging.connection.iterdump())
        checkpoint = f.checkpoints.head()
        proof = self.check(staging, f, g, binding, writer, event)
        self.assertEqual(proof["migration_id"], result["migration_id"])
        self.assertFalse(proof["external_effects_reconciled"])
        self.assertEqual(tuple(staging.connection.iterdump()), before)
        self.assertEqual(f.checkpoints.head(), checkpoint)

    def test_non_person_cannot_authorize_import_or_settle_external_actions(self):
        f, g, binding, _, writer, event, run = self.manual()
        staging = self.staged(f)
        before = tuple(staging.connection.iterdump())
        checkpoint = f.checkpoints.head()
        run["started_by"] = {"kind": "automation"}
        with self.assertRaises(Denied):
            self.check(staging, f, g, binding, writer, event)
        self.assertEqual(tuple(staging.connection.iterdump()), before)
        self.assertEqual(f.checkpoints.head(), checkpoint)


class MigrationImportTests(unittest.TestCase):
    fixture = ManualClientMigrationTests.fixture
    capture = ManualClientMigrationTests.capture
    committed_successor = ManualClientMigrationTests.committed_successor
    manual = ManualClientMigrationTests.manual
    migrate = ManualClientMigrationTests.migrate
    refused_job = PermanentBarrierHistoryTests.refused_job
    before_source_upgrade = PermanentBarrierHistoryTests.before_source_upgrade

    def test_signed_import_and_repeat_keep_external_recovery_held_then_migrate_once(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock

        from collegium_pipeline import cloud_hooks, continuation_recovery, recovery
        from collegium_pipeline.domain import PolicyError
        from collegium_pipeline.store import Journal

        f, g, binding, _, writer, event, _ = self.manual()
        original = [
            tuple(row)
            for row in f.journal.connection.execute(
                "SELECT * FROM aggregate_client_requests ORDER BY request_digest"
            )
        ]
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        migration = {
            "binding": binding,
            "policy": f.policy,
            "authority_project": binding["authority"]["project_id"],
            "writer": writer,
            "event": event,
        }
        checkpoint = f.checkpoints.head()
        with (
            patch.object(
                recovery,
                "reconcile_workers",
                side_effect=AssertionError("no worker reconciliation"),
            ),
            patch.object(
                recovery, "reconcile_broker", side_effect=AssertionError("no broker reconciliation")
            ),
            patch.object(
                continuation_recovery,
                "reconcile",
                side_effect=AssertionError("no continuation reconciliation"),
            ),
        ):
            receipt = recovery.restore_checkpoint(
                f.config, state, f.checkpoints, g.http, Mock(), migration=migration
            )
            restored = Journal(state / "journal.sqlite3")
            self.addCleanup(restored.close)
            before = tuple(restored.connection.iterdump())
            repeated = recovery.restore_checkpoint(
                f.config, state, f.checkpoints, g.http, Mock(), migration=migration
            )
        self.assertTrue(repeated["already_imported"])
        self.assertEqual(tuple(restored.connection.iterdump()), before)
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertFalse(receipt["external_effects_reconciled"])
        self.assertFalse((state / "reconciled").exists())
        self.assertTrue((state / "migration-restored").exists())
        self.assertFalse(
            cloud_hooks.recovered_attempts_accounted(f.run, state, writer["automation_id"])
        )
        with self.assertRaisesRegex(PolicyError, "does not reconcile external effects"):
            recovery.validate_import_receipt(restored, receipt)
        self.assertEqual(
            [
                tuple(row)
                for row in restored.connection.execute(
                    "SELECT * FROM aggregate_client_requests ORDER BY request_digest"
                )
            ],
            original,
        )
        self.assertFalse(
            any(
                e["kind"] in {"launched", "session_created"}
                for e in restored.events(f.old_barrier_job)
            )
        )

        f.journal.close()
        f.journal = restored
        restored.before_effect = recovery.WriteAhead(
            f.config,
            restored,
            state / "artifacts",
            f.checkpoints,
            {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")},
        ).save
        result = self.migrate(f, g, binding, writer, event)
        checkpoint = f.checkpoints.head()
        repeated = self.migrate(f, g, binding, writer, event)
        self.assertEqual(repeated["migration_id"], result["migration_id"])
        self.assertTrue(repeated["duplicate"])
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertEqual(
            [
                tuple(row)
                for row in restored.connection.execute(
                    "SELECT * FROM aggregate_client_requests ORDER BY request_digest"
                )
            ],
            original,
        )
        self.assertFalse(
            cloud_hooks.recovered_attempts_accounted(f.run, state, writer["automation_id"])
        )


class PublicMigrationTests(unittest.TestCase):
    native_rpc_store = True

    def capture(self, f):
        if getattr(self, "registered_store_separate", False):
            checkpoint, value = f.checkpoints.get()
            head = f.registered_checkpoints.head()["checkpoint"]
            if head != checkpoint:
                self.assertEqual(f.registered_checkpoints.put(value, head), checkpoint)
        return SourceUpgradeTests.capture(self, f)

    committed_successor = ManualClientMigrationTests.committed_successor
    manual = ManualClientMigrationTests.manual
    migrate = ManualClientMigrationTests.migrate
    refused_job = PermanentBarrierHistoryTests.refused_job
    before_source_upgrade = PermanentBarrierHistoryTests.before_source_upgrade

    def fixture(self, *, authority=None):
        from test_checkpoint_delta import Rpc

        self.native_rpc_store = True

        def store(*args, **kwargs):
            rpc = Rpc(*args, **{**kwargs, "project": "prj_" + "e" * 32})
            rpc.config["recovery_store"]["automation_id"] = (
                "aut_" + ("f" if getattr(self, "registered_store_separate", False) else "9") * 32
            )
            rpc.config["repository_id"] = 123
            rpc.config["server"] = origin.DEV
            from dataclasses import asdict

            from collegium_pipeline.domain import select_model
            from collegium_pipeline.platform import WorkerBinding, agent_digest

            selection = select_model("planner")
            agent = {
                "id": "agent_service",
                "project_id": rpc.config["project_id"],
                "model": "openai/" + selection.model,
                "runtime": "aranarium-aws",
                "config": {"effort": selection.effort},
            }
            worker = WorkerBinding(
                agent["id"],
                agent["project_id"],
                agent["runtime"],
                "env_service",
                agent["model"],
                selection,
                agent_digest(agent),
            )
            rpc.config["workers"] = {"planner": asdict(worker)}
            return rpc

        # Establish the real project/repository scope before admitting any row.
        with patch.object(clients, "Rpc", side_effect=store):
            return ManualClientMigrationTests.fixture(self, authority=authority)

    def public_config(self, f, binding, writer):
        from collegium_pipeline.config import config_digest

        config = {
            **f.config,
            "server": origin.DEV,
            "project_id": writer["project_id"],
            "repository_id": 123,
            "max_total_tokens": 100,
            "aggregate_admission": {
                "schema_version": "aggregate-source/v1",
                "authority_project": binding["authority"]["project_id"],
                "policy": f.policy,
                "budgets": {
                    "delivery": {
                        "tokens": {"work": 60, "validation": 20, "review": 20},
                        "maximum": {"work": 20, "validation": 20, "review": 20},
                    }
                },
            },
        }
        env = {
            "PIPELINE_CONTROL_KEY": f.checkpoints.key,
            bindings.VARIABLE: json.dumps(binding),
            "LAP_AUTOMATION_ID": writer["automation_id"],
            "LAP_RUN_ID": writer["run_id"],
            "LAP_ATTEMPT_ID": writer["attempt_id"],
        }
        return config, env, {config_digest(f.config): f.config}

    def invoke(self, f, g, binding, writer, event, state):
        from contextlib import redirect_stdout
        from unittest.mock import Mock

        from collegium_pipeline import cloud_hooks, recovery

        config, env, profiles = self.public_config(f, binding, writer)
        output = io.StringIO()
        cli = Mock(side_effect=AssertionError("migration cannot enter delivery CLI"))
        # Real signed store/serializer, with its fixture transport replacing only construction.
        with (
            patch.object(recovery, "Checkpoints", return_value=f.checkpoints),
            redirect_stdout(output),
        ):
            code = cloud_hooks.cloud_delivery(
                event, state, config, None, env, g.http, cli, profiles=profiles
            )
        self.assertEqual(code, 0)
        cli.assert_not_called()
        values = [
            line.split("=", 1)[1]
            for line in output.getvalue().splitlines()
            if line.startswith("COLLEGIUM_MIGRATION_RESULT=")
        ]
        self.assertEqual(len(values), 1)
        return json.loads(values[0])

    def test_public_cold_start_repeat_and_successful_prior_session_reuse_same_migration(self):
        self.check_public_migration()

    def test_public_migration_survives_state_exports_from_checkpoint_reads(self):
        self.export_checkpoint_reads = True
        self.check_public_migration()

    def check_public_migration(self):
        import tempfile
        from pathlib import Path

        from collegium_pipeline import cloud_hooks
        from collegium_pipeline.store import Journal

        f, g, binding, capture, writer, event, run = self.manual()
        if getattr(self, "export_checkpoint_reads", False):
            from scripts.aggregate import native_state

            self.assertEqual(f.checkpoints.head()["checkpoint"], capture["store"]["checkpoint"])
            owner = {
                "project_id": f.source["project_id"],
                **{k: f.source["recovery_store"][k] for k in ("automation_id", "approved_digest")},
            }
            metadata = native_state.committed(g.http, owner)
            self.assertGreater(metadata["version"], capture["store"]["version"])
            self.assertNotEqual(metadata["producer_run"], capture["store"]["producer_run"])
        original = [
            tuple(row)
            for row in f.journal.connection.execute(
                "SELECT * FROM aggregate_client_requests ORDER BY request_digest"
            )
        ]
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        first = self.invoke(f, g, binding, writer, event, state)
        checkpoint = f.checkpoints.head()
        repeated = self.invoke(f, g, binding, writer, event, state)
        self.assertFalse(first["duplicate"])
        self.assertTrue(repeated["duplicate"])
        self.assertEqual(repeated["migration_id"], first["migration_id"])
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertFalse(repeated["external_effects_reconciled"])
        self.assertTrue(repeated["delivery_resume_requires_reconciliation"])
        self.assertFalse((state / "cloud-fence.json").exists())
        self.assertFalse(
            cloud_hooks.recovered_attempts_accounted(f.run, state, writer["automation_id"])
        )

        run["status"] = "succeeded"
        run["attempts"][0]["status"] = "succeeded"
        current = {**writer, "run_id": "run_" + "c" * 32, "attempt_id": "att_" + "d" * 32}
        next_run = copy.deepcopy(run)
        next_run.update(
            id=current["run_id"],
            status="running",
            attempts=[{"id": current["attempt_id"], "n": 1, "status": "running"}],
        )
        f.row["running_run_id"] = current["run_id"]
        previous = g.http.request.side_effect

        def get(method, path):
            if path == f.source_path + "/runs/" + current["run_id"]:
                self.assertEqual(method, "GET")
                return copy.deepcopy(next_run), {}
            return previous(method, path)

        g.http.request.side_effect = get
        cold = Path(self.enterContext(tempfile.TemporaryDirectory()))
        result = self.invoke(f, g, binding, current, event, cold)
        self.assertTrue(result["duplicate"])
        self.assertEqual(result["migration_id"], first["migration_id"])
        self.assertEqual(f.checkpoints.head(), checkpoint)
        journal = Journal(cold / "journal.sqlite3")
        self.addCleanup(journal.close)
        self.assertEqual(
            [
                tuple(row)
                for row in journal.connection.execute(
                    "SELECT * FROM aggregate_client_requests ORDER BY request_digest"
                )
            ],
            original,
        )
        self.assertEqual(
            journal.connection.execute(
                "SELECT COUNT(*) FROM aggregate_client_binding_migrations"
            ).fetchone()[0],
            1,
        )
        self.assertFalse(
            any(
                e["kind"] in {"launched", "session_created"}
                for e in journal.events(f.old_barrier_job)
            )
        )

    def test_non_person_public_import_cannot_write_a_journal_or_checkpoint(self):
        import tempfile
        from pathlib import Path

        f, g, binding, _, writer, event, run = self.manual()
        run["started_by"] = {"kind": "api_key"}
        checkpoint = f.checkpoints.head()
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with self.assertRaisesRegex(Denied, "requires_native_person_event"):
            self.invoke(f, g, binding, writer, event, state)
        self.assertFalse((state / "journal.sqlite3").exists())
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertFalse((state / "reconciled").exists())


class MigrationRecoveryHandoffTests(unittest.TestCase):
    fixture = PublicMigrationTests.fixture
    capture = PublicMigrationTests.capture
    committed_successor = PublicMigrationTests.committed_successor
    manual = PublicMigrationTests.manual
    migrate = PublicMigrationTests.migrate
    refused_job = PublicMigrationTests.refused_job
    before_source_upgrade = PublicMigrationTests.before_source_upgrade
    public_config = PublicMigrationTests.public_config
    invoke = PublicMigrationTests.invoke

    def scenario(self, *, changed_agent=False):
        import tempfile
        from pathlib import Path

        f, g, binding, _, writer, event, run = self.manual()
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.invoke(f, g, binding, writer, event, state)
        run["status"] = "succeeded"
        run["attempts"][0]["status"] = "succeeded"
        current = {**writer, "run_id": "run_" + "c" * 32, "attempt_id": "att_" + "d" * 32}
        next_run = copy.deepcopy(run)
        next_run.update(
            id=current["run_id"],
            status="running",
            attempts=[{"id": current["attempt_id"], "n": 1, "status": "running"}],
        )
        next_run["item"]["event"]["data"] = {"action": "reconcile"}
        f.row["running_run_id"] = current["run_id"]
        config, env, profiles = self.public_config(f, binding, current)
        worker = f.config["workers"]["planner"]
        agent = {
            "id": worker["agent_id"],
            "project_id": worker["project_id"],
            "model": worker["api_model"],
            "runtime": worker["runtime"],
            "config": {"effort": worker["selection"]["effort"]},
        }
        if changed_agent:
            agent["config"]["changed"] = True
        previous = g.http.request.side_effect

        def get(method, path):
            self.assertEqual(method, "GET")
            if path == f.source_path + "/runs/" + current["run_id"]:
                return copy.deepcopy(next_run), {}
            if path == f.source_path + "/runs?limit=100":
                return {
                    "runs": [
                        {"id": current["run_id"]},
                        {"id": writer["run_id"]},
                        {"id": f.run["id"]},
                    ]
                }, {}
            if path == "/api/agents/agent_service":
                return copy.deepcopy(agent), {}
            if path == "/session?project_id=" + current["project_id"] + "&foreign=none":
                return [], {}
            return previous(method, path)

        g.http.request.side_effect = get
        return f, g, binding, current, config, env, profiles, state

    def recover(self, f, g, config, env, profiles, state):
        from collegium_pipeline import cloud_hooks, recovery

        with patch.object(recovery, "Checkpoints", return_value=f.checkpoints):
            return cloud_hooks.reconcile_controller(
                config,
                state,
                g.http,
                env["PIPELINE_CONTROL_KEY"],
                profiles=profiles,
                current_identity=cloud_hooks.cloud_identity(env),
            )

    def test_real_observation_checkpoint_and_receipts_release_old_attempt_then_repeat_without_write(
        self,
    ):
        from collegium_pipeline import cloud_hooks
        from collegium_pipeline.store import Journal

        f, g, _, current, config, env, profiles, state = self.scenario()
        self.assertFalse(
            cloud_hooks.recovered_attempts_accounted(f.run, state, current["automation_id"])
        )
        from collegium_pipeline.recovery import ExternalRecoveryRequired

        with self.assertRaises(ExternalRecoveryRequired):
            cloud_hooks.cloud_fence({"action": "reconcile"}, state, env, g.http)
        result = self.recover(f, g, config, env, profiles, state)
        self.assertEqual(result["mode"], "migration_ancestors_reconciled")
        self.assertTrue(
            cloud_hooks.recovered_attempts_accounted(f.run, state, current["automation_id"])
        )
        fence, identity = cloud_hooks.cloud_fence({"action": "reconcile"}, state, env, g.http)
        self.assertEqual(identity["run_id"], current["run_id"])
        self.assertEqual(fence, state / "cloud-fence.json")
        checkpoint = f.checkpoints.head()
        journal = Journal(state / "journal.sqlite3")
        self.addCleanup(journal.close)
        before = tuple(journal.connection.iterdump())
        repeated = self.recover(f, g, config, env, profiles, state)
        self.assertTrue(repeated["duplicate"])
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertFalse(
            any(
                e["kind"] in {"launched", "session_created"}
                for e in journal.events(f.old_barrier_job)
            )
        )
        self.assertEqual(
            journal.connection.execute("SELECT state FROM aggregate_client_requests").fetchone()[0],
            1,
        )

    def test_failed_real_worker_observation_cannot_create_reconciled_receipt_or_checkpoint(self):
        from collegium_pipeline import cloud_hooks
        from collegium_pipeline.domain import PolicyError

        f, g, _, current, config, env, profiles, state = self.scenario(changed_agent=True)
        checkpoint = f.checkpoints.head()
        with self.assertRaisesRegex(PolicyError, "worker configuration changed"):
            self.recover(f, g, config, env, profiles, state)
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertFalse(
            cloud_hooks.recovered_attempts_accounted(f.run, state, current["automation_id"])
        )
        self.assertFalse((state / "reconciled").exists())

    def test_cold_normal_recovery_reconstructs_ancestor_receipts_from_native_history(self):
        import tempfile
        from pathlib import Path

        from collegium_pipeline import cloud_hooks
        from collegium_pipeline.store import Journal

        f, g, _, current, config, env, profiles, _ = self.scenario()
        cold = Path(self.enterContext(tempfile.TemporaryDirectory()))
        result = self.recover(f, g, config, env, profiles, cold)
        self.assertEqual(result["mode"], "migration_ancestors_reconciled")
        self.assertTrue(
            cloud_hooks.recovered_attempts_accounted(f.run, cold, current["automation_id"])
        )
        journal = Journal(cold / "journal.sqlite3")
        self.addCleanup(journal.close)
        self.assertEqual(
            journal.connection.execute("SELECT state FROM aggregate_client_requests").fetchone()[0],
            1,
        )
        self.assertFalse(
            any(
                e["kind"] in {"launched", "session_created"}
                for e in journal.events(f.old_barrier_job)
            )
        )

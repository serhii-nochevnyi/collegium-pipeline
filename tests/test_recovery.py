"""Lose the whole controller snapshot, retain independent store and external effects."""

import base64
import contextlib
import copy
import hashlib
import io
import json
import random
import runpy
import shutil
import tempfile
import unittest
import zlib
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from test_delivery import BASE, Repository

from collegium_pipeline.artifacts import Artifacts
from collegium_pipeline.broker import PRBroker
from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import PolicyError, Task, select_model
from collegium_pipeline.platform import Collegium, WorkerBinding, agent_digest
from collegium_pipeline.recovery import (
    STORE_RETENTION_PATCH,
    Checkpoints,
    WriteAhead,
    mac,
    restore_checkpoint,
    store_binding_matches,
    unpack,
)
from collegium_pipeline.store import Journal
from collegium_pipeline.transport import RemoteError

ROOT = Path(__file__).resolve().parents[1]
STORE = runpy.run_path(str(ROOT / "scripts/recovery_store.py"))["handle"]


class DiskStore:
    """Same signed/chunked server handler on a filesystem independent of the controller."""

    def __init__(self, path):
        self.path = path
        self.key = "test-control-secret-never-in-checkpoint"
        self.owner = "aut_owner"
        self.refuse = False

    def call(self, action, **fields):
        if self.refuse:
            raise PolicyError("No adopted checkpoint acknowledgement")
        event = {
            "action": action,
            "namespace": "delivery",
            "owner": self.owner,
            "request_id": uuid4().hex,
            **fields,
        }
        return STORE({**event, "mac": mac(event, self.key)}, self.path, self.owner, self.key)

    def head(self):
        return self.call("head")["head"]

    put = Checkpoints.put
    get = Checkpoints.get


class AgentsHttp:
    def __init__(self, agent, *, lose=None):
        self.agent = agent
        self.sessions = []
        self.messages = []
        self.turns = []
        self.lose = lose
        self.posts = []
        self.prior = {
            "id": "run_lost",
            "automation_id": "aut_owner",
            "status": "cancelled",
            "started_at": 1,
            "item": {"event": {"data": {"action": "deliver"}}},
            "attempts": [{"id": "att_lost", "n": 1, "status": "cancelled"}],
        }

    def request(self, method, path, payload=None, **kwargs):
        if method == "POST":
            self.posts.append((path, payload, kwargs))
            if path == "/session":
                session = {
                    "id": "ses_known",
                    "project_id": "project",
                    "agent_id": "agent_test",
                    "environment_id": "base",
                    **payload,
                }
                self.sessions.append(session)
                result = session
                kind = "session"
            elif path == "/session/ses_known/prompt_async":
                key = kwargs["headers"]["Idempotency-Key"]
                if not self.turns:
                    self.messages.append(
                        {
                            "type": "user.message",
                            "content": payload["parts"],
                            "traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01",
                        }
                    )
                    self.turns.append(
                        {
                            "id": "run_turn",
                            "session_id": "ses_known",
                            "trace_id": "a" * 32,
                            "idempotency_key": key,
                        }
                    )
                else:
                    assert self.turns[0]["idempotency_key"] == key
                result = {"turn_id": "run_turn"}
                kind = "prompt"
            else:
                raise AssertionError(path)
            if self.lose == kind:
                self.lose = None
                raise RemoteError("Response lost after effect", unknown_outcome=True)
            return result, {}
        if path == "/api/agents/agent_test":
            return self.agent, {}
        if path.startswith("/session?project_id="):
            return self.sessions, {}
        if path == "/session/ses_known/runtime_events/list":
            return {"data": self.messages, "has_more": False}, {}
        if path == "/session/ses_known":
            return self.sessions[0], {}
        if path.startswith("/api/agents/agent_test/runs"):
            return {"runs": self.turns}, {}
        if path == "/session/ses_known/turns/run_turn":
            return self.turns[0], {}
        if path == "/api/automations/aut_owner/runs/run_lost":
            return self.prior, {}
        raise AssertionError((method, path))


class RecoveryTests(unittest.TestCase):
    def test_investigate_read_checkpoint_origins_remain_recoverable(self):
        from unittest.mock import Mock

        from collegium_pipeline.recovery import checkpoint_origin_checked

        identity = {
            "automation_id": "aut_owner",
            "run_id": "run_original",
            "attempt_id": "att_original",
        }
        config = {"recovery_store": {"owner": "aut_owner"}, "investigation": {"enabled": True}}
        for operation in ("status", "evidence", "decision-preview"):
            with self.subTest(operation=operation):
                event = {"action": "investigate", "operation": operation, "run_id": "INV-1"}
                prior = {
                    "id": identity["run_id"],
                    "automation_id": identity["automation_id"],
                    "status": "failed",
                    "attempts": [{"id": identity["attempt_id"], "n": 1}],
                    "item": {"event": {"data": event}},
                }
                http = Mock()
                http.request.return_value = (prior, {})
                result = checkpoint_origin_checked(config, {"identity": identity}, http)
                self.assertEqual(result[1], event)
                self.assertFalse(result[3])
                http.request.assert_called_once_with(
                    "GET", "/api/automations/aut_owner/runs/run_original"
                )
                with self.assertRaises(PolicyError):
                    checkpoint_origin_checked(
                        {**config, "investigation": None}, {"identity": identity}, http
                    )

    def test_checkpoint_queued_post_tracks_item_without_scanning_old_run_details(self):
        owner = self

        class Http:
            submissions = 0
            lists = 0
            details = 0

            def request(self, method, path, payload=None):
                if method == "POST":
                    self.submissions += 1
                    self.event = payload["data"]
                    return {"run": None, "item": {"id": "itm_queued"}}, {}
                if path.endswith("?limit=100"):
                    self.lists += 1
                    rows = [{"id": str(n), "item_id": "itm_other"} for n in range(100)]
                    if self.lists > 1:
                        rows = [{"id": "run_found", "item_id": "itm_queued"}]
                    return {"runs": rows}, {}
                self.assert_detail_path(path)
                self.details += 1
                event = self.event
                result = {
                    "owner": owner.store.owner,
                    "namespace": "service",
                    "request_id": event["request_id"],
                    "head": None,
                }
                return {
                    "status": "succeeded",
                    "item_id": "itm_queued",
                    "output_cut": False,
                    "output_tail": json.dumps({**result, "mac": mac(result, owner.store.key)}),
                }, {}

            @staticmethod
            def assert_detail_path(path):
                if not path.endswith("/runs/run_found"):
                    raise AssertionError("Must not scan unrelated old run details")

        http = Http()
        checkpoints = Checkpoints(
            self.config, http, self.store.key, namespace="service", pause=lambda _: None
        )
        checkpoints.checked = True
        self.assertIsNone(checkpoints.head())
        self.assertEqual((http.submissions, http.lists, http.details), (1, 2, 1))

    def test_checkpoint_rpc_waits_for_queued_waiting_and_running_without_resubmission(self):
        owner = self

        class Http:
            statuses = ["queued", "waiting", "running", "succeeded"]
            submissions = 0

            def request(self, method, path, payload=None):
                if method == "POST":
                    self.submissions += 1
                    self.event = payload["data"]
                    return {"run": {"id": "run_queued"}}, {}
                status = self.statuses.pop(0)
                event = self.event
                result = {
                    "owner": owner.store.owner,
                    "namespace": event["namespace"],
                    "request_id": event["request_id"],
                    "head": None,
                }
                return {
                    "status": status,
                    "output_cut": False,
                    "output_tail": json.dumps({**result, "mac": mac(result, owner.store.key)}),
                }, {}

        http = Http()
        checkpoints = Checkpoints(
            self.config, http, self.store.key, namespace="service", pause=lambda _: None
        )
        checkpoints.checked = True
        self.assertIsNone(checkpoints.head())
        self.assertEqual(http.submissions, 1)
        self.assertEqual(http.statuses, [])

    def test_service_checkpoint_namespace_is_isolated_and_unknown_names_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            for namespace in ("delivery", "diagnostic", "service"):
                event = {
                    "action": "head",
                    "namespace": namespace,
                    "owner": "aut_owner",
                    "request_id": uuid4().hex,
                }
                result = STORE(
                    {**event, "mac": mac(event, "fixture-key")}, folder, "aut_owner", "fixture-key"
                )
                self.assertIsNone(result["head"])
                self.assertTrue((Path(folder) / namespace).is_dir())
            event = {**event, "namespace": "../delivery"}
            with self.assertRaises(ValueError):
                STORE(
                    {**event, "mac": mac(event, "fixture-key")}, folder, "aut_owner", "fixture-key"
                )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.state = self.path / "controller"
        self.state.mkdir()
        self.store = DiskStore(self.path / "independent")
        self.selection = select_model("executor", profile="claude")
        self.agent = {
            "id": "agent_test",
            "project_id": "project",
            "model": "sonnet",
            "runtime": "aranarium-aws",
            "harness": "claude-code",
            "model_connection_id": "mcn_private",
            "config": {"effort": "low"},
        }
        self.binding = WorkerBinding(
            "agent_test",
            "project",
            "aranarium-aws",
            "base",
            "sonnet",
            self.selection,
            agent_digest(self.agent),
            "claude-code",
            "mcn_private",
        )
        self.config = {
            "repository": "owner/repo",
            "repository_id": 123,
            "project_id": "project",
            "base_branch": "main",
            "execution_enabled": True,
            "broker_enabled": True,
            "execution_profile": "delivery",
            "allowed_paths": ["src/"],
            "recovery_store": {
                "automation_id": "aut_store",
                "owner": "aut_owner",
                "approved_digest": "d" * 64,
            },
            "workers": {"executor": asdict(self.binding)},
        }
        self.journal = Journal(self.state / "journal.sqlite3")
        self.root = self.journal.admit(
            Task("text", "test", "owner/repo", "Recovery", "Acceptance"), config_digest(self.config)
        )
        self.artifacts = Artifacts(self.state / "artifacts")
        self.artifact = self.artifacts.put({"candidate": "immutable"})
        self.identity = {
            "automation_id": "aut_owner",
            "run_id": "run_lost",
            "attempt_id": "att_lost",
        }
        self.write = WriteAhead(
            self.config, self.journal, self.artifacts.directory, self.store, self.identity
        )
        self.journal.before_effect = self.write.save
        self.github = Repository()
        self.http = AgentsHttp(self.agent)

    def tearDown(self):
        self.journal.close()
        self.tmp.cleanup()

    def lose_snapshot(self):
        self.journal.close()
        shutil.rmtree(self.state)
        self.state.mkdir()
        self.journal = Journal(self.state / "journal.sqlite3")

    def restore(self):
        self.journal.close()
        try:
            return restore_checkpoint(self.config, self.state, self.store, self.http, self.github)
        finally:
            self.journal = Journal(self.state / "journal.sqlite3")

    def dispatch(self):
        return Collegium(self.http).dispatch(
            self.journal,
            self.root,
            0,
            binding=self.binding,
            selection=self.selection,
            prompt="Exact diagnostic prompt",
            execution_enabled=True,
        )

    def test_lost_session_response_and_snapshot_recover_one_existing_session(self):
        self.http.lose = "session"
        with self.assertRaises(RemoteError):
            self.dispatch()
        self.assertEqual(len(self.http.sessions), 1)
        self.lose_snapshot()
        receipt = self.restore()
        self.assertEqual(receipt["external_mutations"], 0)
        self.assertEqual(receipt["workers"][0]["session_id"], "ses_known")
        self.assertEqual(
            self.artifact, Artifacts(self.state / "artifacts").put({"candidate": "immutable"})
        )
        self.assertEqual(len(self.http.posts), 1)
        result = Collegium(self.http).resume_dispatch(
            self.journal,
            self.root,
            binding=self.binding,
            selection=self.selection,
            prompt="Exact diagnostic prompt",
            execution_enabled=True,
        )
        self.assertEqual(result["turn_id"], "run_turn")
        self.assertEqual(len(self.http.sessions), 1)
        self.assertEqual(len(self.http.turns), 1)
        self.assertTrue(self.restore()["already_imported"])
        self.assertEqual(len(self.http.turns), 1)

    def test_lost_prompt_response_and_whole_snapshot_recover_original_turn(self):
        self.http.lose = "prompt"
        with self.assertRaises(RemoteError):
            self.dispatch()
        self.lose_snapshot()
        result = self.restore()
        self.assertEqual(result["workers"][0]["turn_id"], "run_turn")
        self.assertEqual(len(self.http.posts), 2)
        prior_posts = len(self.http.posts)
        for _ in range(2):
            Collegium(self.http).resume_dispatch(
                self.journal,
                self.root,
                binding=self.binding,
                selection=self.selection,
                prompt="Exact diagnostic prompt",
                execution_enabled=True,
            )
        self.assertEqual(len(self.http.posts), prior_posts)
        self.assertEqual(len(self.http.turns), 1)

    def test_checkpoint_ack_failure_prevents_even_session_creation(self):
        self.store.refuse = True
        with self.assertRaises(PolicyError):
            self.dispatch()
        self.assertEqual(self.http.posts, [])

    def test_no_effect_checkpoint_failure_can_resume_without_duplicate_agent(self):
        from collegium_pipeline.recovery import reconcile_existing

        self.store.refuse = True
        with self.assertRaises(PolicyError):
            self.dispatch()
        self.store.refuse = False
        result = reconcile_existing(self.config, self.journal, self.http, self.github)
        self.assertTrue(result["workers"][0]["not_started"])
        Collegium(self.http).resume_dispatch(
            self.journal,
            self.root,
            binding=self.binding,
            selection=self.selection,
            prompt="Exact diagnostic prompt",
            execution_enabled=True,
        )
        self.assertEqual(len(self.http.sessions), 1)
        self.assertEqual(len(self.http.turns), 1)

    def test_no_effect_checkpoint_failure_can_resume_one_commit(self):
        from collegium_pipeline.recovery import reconcile_existing

        self.journal.before_effect = None
        branch = self.broker().branch(self.root, BASE)
        self.journal.before_effect = self.write.save
        self.store.refuse = True
        changes = {"src/app.py": "value=1"}
        with self.assertRaises(PolicyError):
            self.broker().commit(self.root, branch, BASE, changes, 0)
        self.store.refuse = False
        result = reconcile_existing(self.config, self.journal, self.http, self.github)
        self.assertTrue(result["broker"][0]["not_started"])
        self.broker().commit(self.root, branch, BASE, changes, 0)
        self.assertEqual(sum(op == "commit" for op, _ in self.github.writes), 1)

    def test_absent_or_mismatched_named_session_stays_blocked(self):
        self.http.lose = "session"
        with self.assertRaises(RemoteError):
            self.dispatch()
        self.http.sessions[0]["project_id"] = "another"
        self.lose_snapshot()
        with self.assertRaises(PolicyError):
            self.restore()
        self.assertFalse((self.state / "reconciled/run_lost.json").exists())
        self.http.sessions.clear()
        with self.assertRaises(PolicyError):
            self.restore()
        self.assertEqual(len(self.http.posts), 1)

    def broker(self):
        return PRBroker(self.config, self.journal, self.github)

    def test_lost_commit_response_and_snapshot_never_create_second_commit(self):
        self.journal.before_effect = None
        branch = self.broker().branch(self.root, BASE)
        self.journal.before_effect = self.write.save
        self.github.lose = "commit"
        changes = {"src/app.py": "value = 1\n"}
        with self.assertRaises(RemoteError):
            self.broker().commit(self.root, branch, BASE, changes, 0)
        head = self.github.ref(branch)
        self.lose_snapshot()
        self.assertEqual(self.restore()["broker"]["head"], head)
        self.assertEqual(self.broker().commit(self.root, branch, BASE, changes, 0), head)
        self.assertEqual(sum(op == "commit" for op, _ in self.github.writes), 1)

    def test_lost_pr_response_and_snapshot_never_create_second_pr(self):
        self.journal.before_effect = None
        branch = self.broker().branch(self.root, BASE)
        head = self.broker().commit(self.root, branch, BASE, {"src/app.py": "value = 1\n"}, 0)
        self.journal.connection.execute(
            "CREATE TABLE deliveries(run_id TEXT PRIMARY KEY,document TEXT)"
        )
        self.journal.connection.execute(
            "INSERT INTO deliveries VALUES(?,?)",
            (self.root, json.dumps({"head": head, "base": BASE})),
        )
        self.journal.before_effect = self.write.save
        self.github.lose = "pr"
        with self.assertRaises(RemoteError):
            self.broker().open_pr(self.root, branch, head, BASE, "Diagnostic")
        self.lose_snapshot()
        receipt = self.restore()
        self.assertEqual(receipt["broker"]["number"], 1)
        self.assertEqual(
            self.broker().open_pr(self.root, branch, head, BASE, "Diagnostic")["number"], 1
        )
        self.assertEqual(sum(op == "pr" for op, _ in self.github.writes), 1)
        self.assertTrue(self.restore()["already_imported"])

    def test_store_cas_authentication_incomplete_upload_and_decompression_bounds(self):
        first = self.store.put({"first": True}, None)
        with self.assertRaises(ValueError):
            self.store.put({"stale": True}, None)
        self.assertEqual(self.store.get(), (first, {"first": True}))
        event = {"owner": "aut_owner", "request_id": uuid4().hex, "action": "head", "mac": "forged"}
        with self.assertRaises(ValueError):
            STORE(event, self.store.path, self.store.owner, self.store.key)
        blob = b"not-complete"
        identity = hashlib.sha256(blob).hexdigest()
        self.store.call("begin", checkpoint=identity, parent=first, size=len(blob))
        with self.assertRaises(OSError):
            self.store.call("finish", checkpoint=identity)
        self.assertEqual(self.store.head()["checkpoint"], first)
        with self.assertRaises(PolicyError):
            unpack(zlib.compress(b"{}") + b"trailing")
        self.assertNotIn(self.store.key, (self.store.path / "delivery/head.json").read_text())

    def test_new_upload_prunes_only_unreadable_generation_and_keeps_current_head(self):
        first = self.store.put({"first": True}, None)
        second = self.store.put({"second": True}, first)
        data = zlib.compress(b'{"third":true}')
        third = hashlib.sha256(data).hexdigest()
        self.store.call("begin", checkpoint=third, parent=second, size=len(data))
        folder = self.store.path / "delivery"
        self.assertFalse((folder / first).exists())
        self.assertEqual(self.store.get(), (second, {"second": True}))
        # Abandoning an incomplete upload must still preserve the readable head.
        fourth = self.store.put({"fourth": True}, second)
        self.assertFalse((folder / third).exists())
        self.assertEqual(self.store.get(), (fourth, {"fourth": True}))

    def test_serialized_state_upload_stays_within_two_generation_byte_budget(self):
        original = self.store.call
        maximum = 0

        def bounded(action, **fields):
            nonlocal maximum
            result = original(action, **fields)
            size = sum(p.stat().st_size for p in self.store.path.rglob("*") if p.is_file())
            maximum = max(maximum, size)
            self.assertLess(size, 400_000, "platform would reject state upload")
            return result

        self.store.call = bounded
        parent = None
        for seed in range(4):
            value = {"bytes": base64.b64encode(random.Random(seed).randbytes(145_000)).decode()}
            parent = self.store.put(value, parent)
            self.assertEqual(self.store.get(), (parent, value))
        self.assertGreater(maximum, 290_000)

    def test_retention_compatibility_keeps_every_other_code_and_scope_byte_pinned(self):
        from collegium_pipeline.native_broker import binding_digest

        source = (ROOT / "scripts/recovery_store.py").read_text()
        start = source.index("# CHECKPOINT_DELTA_DISPATCH_BEGIN\n")
        end = source.index("def main():", start)
        retention = source[:start] + source[end:]
        legacy = retention.replace(STORE_RETENTION_PATCH, "", 1)
        self.assertNotEqual(source, legacy)
        row = {
            "project_id": "project",
            "status": "paused",
            "triggers": [],
            "target": {"kind": "script", "secrets": ["project/PIPELINE_CONTROL_KEY"]},
        }
        old = {
            "current": {
                "files": {
                    "recovery_store.py": legacy,
                    "recovery_scope.json": '{"owner":"aut_owner"}',
                }
            }
        }
        approved = binding_digest(row, old)
        new = copy.deepcopy(old)
        new["current"]["files"]["recovery_store.py"] = source
        new["current"]["files"]["checkpoint_codec.py"] = (
            ROOT / "scripts/compat/checkpoint_codec_xz_v2.py"
        ).read_text()
        self.assertTrue(store_binding_matches(row, old, approved))
        self.assertTrue(store_binding_matches(row, new, approved))
        self.assertNotEqual(binding_digest(row, new), approved)
        origin = copy.deepcopy(new)
        origin["current"]["files"]["checkpoint_codec.py"] = (
            ROOT / "src/collegium_pipeline/checkpoint_codec.py"
        ).read_text()
        self.assertFalse(store_binding_matches(row, origin, approved))
        for field, value in [
            ("project_id", "other"),
            ("status", "active"),
            ("triggers", [{"kind": "schedule"}]),
            ("target", {"secrets": ["different"]}),
        ]:
            with self.subTest(field=field):
                self.assertFalse(store_binding_matches({**row, field: value}, new, approved))
        for path, value in [
            ("recovery_store.py", source + "\n# unreviewed code\n"),
            ("recovery_scope.json", '{"owner":"another"}'),
            ("checkpoint_codec.py", "# unreviewed helper"),
        ]:
            changed = copy.deepcopy(new)
            changed["current"]["files"][path] = value
            self.assertFalse(store_binding_matches(row, changed, approved))

    def test_authenticated_rpc_recovers_lost_submit_without_resubmitting(self):
        from collegium_pipeline.native_broker import binding_digest

        owner = self
        row = {
            "project_id": "project",
            "status": "paused",
            "triggers": [],
            "target": {
                "kind": "script",
                "secrets": ["project/PIPELINE_CONTROL_KEY"],
                "repositories": [],
                "variables": [],
                "mcp_servers": [],
            },
        }
        code = {"current": {"files": {"recovery_scope.json": json.dumps({"owner": "aut_owner"})}}}
        cfg = copy.deepcopy(self.config)
        cfg["recovery_store"]["approved_digest"] = binding_digest(row, code)

        class Http:
            submissions = 0
            kept = None

            def request(self, method, path, payload=None):
                if method == "POST":
                    self.submissions += 1
                    event = payload["data"]
                    result = STORE(event, owner.store.path, owner.store.owner, owner.store.key)
                    self.kept = {
                        "id": "run_rpc",
                        "status": "succeeded",
                        "output_cut": False,
                        "item": {"event": {"data": event}},
                        "output_tail": json.dumps({**result, "mac": mac(result, owner.store.key)}),
                    }
                    raise RemoteError("Submission response lost", unknown_outcome=True)
                if path.endswith("/code"):
                    return code, {}
                if path.endswith("?limit=100"):
                    return {"runs": [{"id": "run_rpc"}]}, {}
                if path.endswith("/runs/run_rpc"):
                    return self.kept, {}
                return row, {}

        http = Http()
        self.assertIsNone(Checkpoints(cfg, http, self.store.key).head())
        self.assertEqual(http.submissions, 1)
        self.assertNotIn(self.store.key, json.dumps(http.kept))

    def test_missing_broker_effect_does_not_publish_a_replacement(self):
        self.journal.before_effect = None
        branch = self.broker().branch(self.root, BASE)
        self.journal.before_effect = self.write.save

        def lose_before_effect(operation, payload):
            raise RemoteError("No observable effect", unknown_outcome=True)

        self.github.mutate = lose_before_effect
        with self.assertRaises(RemoteError):
            self.broker().commit(self.root, branch, BASE, {"src/app.py": "value=1"}, 0)
        self.lose_snapshot()
        with self.assertRaisesRegex(PolicyError, "Unresolved external action"):
            self.restore()
        self.assertEqual(sum(op == "commit" for op, _ in self.github.writes), 0)

    def test_detached_import_receipt_is_rejected(self):
        self.http.lose = "prompt"
        with self.assertRaises(RemoteError):
            self.dispatch()
        self.lose_snapshot()
        self.restore()
        self.journal.connection.execute("DELETE FROM events WHERE kind='checkpoint_recovered'")
        with self.assertRaisesRegex(PolicyError, "detached"):
            self.restore()

    def test_read_only_tick_can_be_restored_without_external_effects(self):
        self.write.save({"kind": "tick", "run_id": self.root})
        self.lose_snapshot()
        result = self.restore()
        self.assertEqual(result["workers"], [])
        self.assertIsNone(result["broker"])
        self.assertEqual(self.http.posts, [])
        WriteAhead(self.config, self.journal, self.state / "artifacts", self.store, self.identity)

    def test_external_checkpoint_advance_cannot_be_silently_overwritten(self):
        current = self.write.save({"kind": "tick", "run_id": self.root})
        self.store.put({"advanced": True}, current)
        with self.assertRaisesRegex(PolicyError, "advanced"):
            WriteAhead(
                self.config, self.journal, self.state / "artifacts", self.store, self.identity
            )
        with self.assertRaises(ValueError):
            self.write.save({"kind": "tick", "run_id": self.root})
        self.assertEqual(self.http.posts, [])

    def test_committed_checkpoint_with_lost_ack_can_resume_one_agent(self):
        from collegium_pipeline.recovery import reconcile_existing

        original = self.store.call
        lost = [False]

        def call(action, **fields):
            result = original(action, **fields)
            if action == "finish" and not lost[0]:
                lost[0] = True
                raise PolicyError("Checkpoint acknowledgement unknown")
            return result

        self.store.call = call
        with self.assertRaises(PolicyError):
            self.dispatch()
        self.assertEqual(self.http.posts, [])
        self.assertTrue((self.state / "checkpoint-pending.json").exists())
        self.journal.close()
        self.journal = Journal(self.state / "journal.sqlite3")
        self.write = WriteAhead(
            self.config, self.journal, self.state / "artifacts", self.store, self.identity
        )
        self.journal.before_effect = self.write.save
        reconcile_existing(self.config, self.journal, self.http, self.github)
        self.write.save({"kind": "tick", "run_id": self.root})
        Collegium(self.http).resume_dispatch(
            self.journal,
            self.root,
            binding=self.binding,
            selection=self.selection,
            prompt="Exact diagnostic prompt",
            execution_enabled=True,
        )
        self.assertEqual(len(self.http.sessions), 1)
        self.assertEqual(len(self.http.turns), 1)

    def test_lost_tick_checkpoint_ack_can_be_adopted_without_rolling_back_state(self):
        original = self.store.call

        def call(action, **fields):
            result = original(action, **fields)
            if action == "finish":
                raise PolicyError("Checkpoint acknowledgement unknown")
            return result

        self.store.call = call
        with self.assertRaises(PolicyError):
            self.write.save({"kind": "tick", "run_id": self.root})
        self.store.call = original
        WriteAhead(self.config, self.journal, self.state / "artifacts", self.store, self.identity)
        self.assertEqual(self.http.posts, [])
        self.assertFalse((self.state / "checkpoint-pending.json").exists())

    def test_lost_tick_adoption_retries_after_its_ack_before_local_head(self):
        original = self.store.call

        def lose(action, **fields):
            result = original(action, **fields)
            if action == "finish":
                raise PolicyError("Checkpoint acknowledgement unknown")
            return result

        self.store.call = lose
        with self.assertRaises(PolicyError):
            self.write.save({"kind": "tick", "run_id": self.root})
        self.store.call = original
        head = self.state / "checkpoint-head.json"
        old_head = head.read_bytes() if head.exists() else None
        replace = Path.replace

        def cut(path, target):
            if Path(target) == head:
                raise RuntimeError("cut after tick adoption ACK before local head")
            return replace(path, target)

        with patch.object(Path, "replace", new=cut):
            with self.assertRaisesRegex(RuntimeError, "after tick adoption ACK"):
                WriteAhead(
                    self.config, self.journal, self.state / "artifacts", self.store, self.identity
                )
        self.assertTrue((self.state / "checkpoint-pending.json").exists())
        self.assertEqual(head.read_bytes() if head.exists() else None, old_head)
        self.assertEqual(
            sum(e["kind"] == "checkpoint_ack_reconciled" for e in self.journal.events(self.root)), 1
        )
        untrusted = Journal(":memory:")
        self.addCleanup(untrusted.close)
        self.journal.connection.backup(untrusted.connection)
        ack = next(
            e for e in untrusted.events(self.root) if e["kind"] == "checkpoint_ack_reconciled"
        )
        untrusted.connection.execute(
            "UPDATE events SET data=? WHERE sequence=?",
            (json.dumps({**ack["data"], "checkpoint": "f" * 64}), ack["sequence"]),
        )
        with self.assertRaisesRegex(PolicyError, "checkpoint advanced"):
            WriteAhead(self.config, untrusted, self.state / "artifacts", self.store, self.identity)
        self.assertTrue((self.state / "checkpoint-pending.json").exists())
        WriteAhead(self.config, self.journal, self.state / "artifacts", self.store, self.identity)
        self.assertFalse((self.state / "checkpoint-pending.json").exists())
        self.assertEqual(json.loads(head.read_text()), self.store.head()["checkpoint"])
        self.assertEqual(
            sum(e["kind"] == "checkpoint_ack_reconciled" for e in self.journal.events(self.root)), 1
        )
        self.assertEqual(self.http.posts, [])

    def test_stale_pending_descriptor_never_hides_a_different_store_head(self):
        current = self.write.save({"kind": "tick", "run_id": self.root})
        (self.state / "checkpoint-pending.json").write_text(
            json.dumps(
                {
                    "checkpoint": current,
                    "parent": None,
                    "identity": self.identity,
                    "config_digest": config_digest(self.config),
                    "operation_digest": "old",
                }
            )
        )
        self.store.put({"advanced": True}, current)
        with self.assertRaisesRegex(PolicyError, "advanced"):
            WriteAhead(
                self.config, self.journal, self.state / "artifacts", self.store, self.identity
            )
        self.assertEqual(self.http.posts, [])

    def test_fixed_github_probe_cancel_restore_and_same_mode_replay(self):
        probe = runpy.run_path(str(ROOT / "scripts/bundle_controller.py"))["github_recovery_probe"]
        self.journal.close()
        config = {
            **self.config,
            "execution_enabled": False,
            "broker_enabled": False,
            "allowed_paths": ["tests/test_live_service.py"],
        }
        records = {}
        raw_mutate = self.github.mutate
        owner = self

        class Cut(BaseException):
            pass

        class Http:
            def request(self, method, path):
                assert method == "GET"
                return records[path.rsplit("/", 1)[-1]], {}

        def factory(*args):
            owner.github.mutate = raw_mutate
            return owner.github

        def call(mode):
            identity = "run_" + uuid4().hex
            event = {"action": "recovery-probe", "mode": mode}
            records[identity] = {
                "id": identity,
                "automation_id": "aut_owner",
                "status": "running",
                "started_at": len(records) + 1,
                "item": {"event": {"data": event}},
                "attempts": [{"id": "att_test", "n": 1, "status": "running"}],
            }
            env = {
                "LAP_AUTOMATION_ID": "aut_owner",
                "LAP_RUN_ID": identity,
                "LAP_ATTEMPT_ID": "att_test",
                "PIPELINE_CONTROL_KEY": self.store.key,
            }
            output = io.StringIO()
            try:
                with (
                    patch("collegium_pipeline.recovery.Checkpoints", return_value=self.store),
                    patch("collegium_pipeline.native_broker.NativeGithubApp", side_effect=factory),
                    patch("time.sleep", side_effect=Cut),
                    contextlib.redirect_stdout(output),
                ):
                    probe(event, self.state, config, env, Http())
            except Cut:
                records[identity]["status"] = "cancelled"
                records[identity]["attempts"][0]["status"] = "cancelled"
                self.assertTrue(json.loads(output.getvalue())["response_withheld"])
                return None
            records[identity]["status"] = "succeeded"
            return json.loads(output.getvalue())

        prepared = call("github-prepare")
        for mode in ("github-commit", "github-pr"):
            backup = self.path / "adopted"
            shutil.copytree(self.state, backup)
            self.assertIsNone(call(mode))
            shutil.rmtree(self.state)
            shutil.copytree(backup, self.state)
            shutil.rmtree(backup)
            first = call("github-recover")
            self.assertEqual(first["root"], prepared["root"])
            self.assertTrue(call("github-recover")["already_imported"])
            for _ in range(2):
                result = call(mode)
                self.assertEqual(result["mutation_calls"], 0)
        final = call("github-inspect")
        self.assertEqual(final["admissions"], 1)
        self.assertEqual(final["integrity"], "ok")
        self.assertEqual([o for o, _ in self.github.writes].count("commit"), 1)
        self.assertEqual([o for o, _ in self.github.writes].count("pr"), 1)

    def test_config_drift_and_still_running_origin_prevent_import(self):
        self.http.lose = "session"
        with self.assertRaises(RemoteError):
            self.dispatch()
        self.lose_snapshot()
        self.http.prior["status"] = "running"
        with self.assertRaises(PolicyError):
            self.restore()
        self.http.prior["status"] = "cancelled"
        self.config["allowed_paths"].append("broader/")
        with self.assertRaises(PolicyError):
            self.restore()
        self.assertEqual(
            self.journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0], 0
        )

    def test_lost_service_finalization_restores_only_its_signed_existing_admission(self):
        self.store.namespace = "service"
        original = self.store.call
        self.store.call = lambda action, **fields: original(action, namespace="service", **fields)
        self.http.prior["item"]["event"]["data"] = {"action": "service-test", "mode": "finalize"}
        self.write.save({"kind": "tick", "run_id": self.root})
        self.lose_snapshot()
        self.restore()
        self.assertEqual(self.journal.get(self.root)["config_digest"], config_digest(self.config))
        self.assertEqual(self.http.posts, [])


if __name__ == "__main__":
    unittest.main()

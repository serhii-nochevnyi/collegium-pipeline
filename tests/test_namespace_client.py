"""Real signed cache/store handlers behind a fixture platform gateway; no model runs."""

import base64
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_checkpoint_delta
import test_epic_templates

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import epic_namespace_broker as broker

from collegium_pipeline import aggregate_recovery
from collegium_pipeline.artifacts import Artifacts
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_templates import Registry, Template
from collegium_pipeline.namespace_client import Contexts, namespace_policy, pending, role_for_config
from collegium_pipeline.native_broker import MARKER, ScriptTransport, binding_digest
from collegium_pipeline.recovery import (
    Checkpoints,
    WriteAhead,
    reconcile_existing,
    recovery_profiles,
    restore_checkpoint,
)
from collegium_pipeline.store import Journal
from collegium_pipeline.transport import RemoteError

ROOT = Path(__file__).resolve().parents[1]


class Gateway:
    def __init__(self, config, directory, store):
        self.config, self.directory, self.store = config, directory, store
        self.identity = {
            "automation_id": config["recovery_store"]["owner"],
            "run_id": "run_original",
            "attempt_id": "att_original",
        }
        self.event = None
        self.status = "running"
        self.rows, self.helpers, self.effects = {}, {}, []
        self.lose = False
        self.key = store.key
        for role, binding in (("child", "native_broker"), ("integration", "integration_broker")):
            aid = config["epic_delivery"][binding]["automation_id"]
            row = {
                "project_id": config["project_id"],
                "status": "paused",
                "triggers": [],
                "target": {
                    "kind": "script",
                    "command": "python3 epic_namespace_broker.py",
                    "secrets": ["project/PIPELINE_CONTROL_KEY"],
                    "variables": [],
                    "mcp_servers": [],
                    "repositories": [
                        {
                            "type": "github_repository",
                            "url": "https://github.com/" + config["repository"],
                            "connection": config["github_connection_id"],
                            "access": "contributor",
                        }
                    ],
                },
            }
            policy = namespace_policy(config, role)
            files = {
                "epic_namespace_broker.py": (ROOT / "scripts/epic_namespace_broker.py").read_text(),
                "namespace_scope.json": json.dumps(policy),
                "broker_scope.json": json.dumps(
                    {
                        "repository": config["repository"],
                        "base_branch": config["epic_delivery"]["final_branch"],
                        "allowed_paths": config["allowed_paths"],
                    }
                ),
            }
            self.helpers[aid] = {
                "role": role,
                "row": row,
                "code": {"current": {"version": 1, "files": files}},
                "policy": policy,
            }

    def request(self, method, path, payload=None):
        owner = "/api/automations/" + self.identity["automation_id"]
        if path == owner:
            return {
                "status": "paused",
                "project_id": self.config["project_id"],
                "running_run_id": self.identity["run_id"] if self.status == "running" else None,
            }, {}
        if path == owner + "/runs/" + self.identity["run_id"]:
            return {
                "id": self.identity["run_id"],
                "automation_id": self.identity["automation_id"],
                "status": self.status,
                "started_at": 1,
                "started_by": {"kind": "person", "id": "usr_fixture"},
                "attempts": [{"id": self.identity["attempt_id"], "n": 1, "status": self.status}],
                "item": {
                    "source": "manual",
                    "event": {"type": "lap.automation.manual", "data": self.event},
                },
            }, {}
        if path == "/api/projects/" + self.config["project_id"] + "/github-connections":
            return {
                "connections": [{"id": self.config["github_connection_id"], "kind": "github_app"}]
            }, {}
        aid = path.split("/")[3]
        if aid == self.store.config["recovery_store"]["automation_id"]:
            return self.store.request(method, path, payload)
        helper = self.helpers[aid]
        if path.endswith("/code") or "/code?version=" in path:
            return helper["code"], {}
        if method == "POST":
            request = broker.native.decode_request(payload["data"])
            try:
                status, value = broker.handle(
                    helper["policy"], request, self.directory / aid, self.key, self
                )
            except broker.native.PreEffectRefused as exc:
                status, value = (
                    400,
                    {
                        "code": "broker_pre_effect_refused",
                        "effect_not_started": True,
                        "message": str(exc),
                    },
                )
            rid = "run_cache_" + str(len(self.rows))
            self.rows[rid] = {
                "id": rid,
                "automation_id": aid,
                "code_ref": "v1",
                "item": {"event": {"data": payload["data"]}},
                "status": "succeeded",
                "output_cut": False,
                "output_tail": MARKER
                + json.dumps(
                    {
                        "request_digest": broker.native.identity(request),
                        "status": status,
                        "body": value,
                    }
                ),
            }
            if request["method"] != "GET":
                self.effects.append(
                    (
                        helper["role"],
                        request["payload"]["body"]["operation"],
                        request["payload"]["body"]["payload"],
                    )
                )
                if self.lose:
                    self.lose = False
                    raise RemoteError("Lost accepted cache RPC response", unknown_outcome=True)
            return {"run": {"id": rid}}, {}
        if "/runs/" in path:
            return self.rows[path.rsplit("/", 1)[1]], {}
        return helper["row"], {}


class NamespaceClientTests(unittest.TestCase):
    def setUp(self):
        self.f = test_epic_templates.EpicTemplateTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = test_checkpoint_delta.Rpc(
            self.f.f.directory.parent / "signed-control-store",
            owner=self.f.parent["recovery_store"]["owner"],
            project=self.f.parent["project_id"],
        )
        self.f.parent["recovery_store"] = self.store.config["recovery_store"]
        self.f.parent["github_connection_id"] = "ghc_fixture_app"
        preview = Template(self.f.parent, self.f.definition).profile(
            "00000000-0000-4000-8000-000000000000", execution=True
        )
        self.gateway = Gateway(preview, self.f.f.directory.parent / "helper-caches", self.store)
        for key in ("native_broker", "integration_broker"):
            binding = self.f.definition["delivery"][key]
            helper = self.gateway.helpers[binding["automation_id"]]
            binding["approved_digest"] = binding_digest(helper["row"], helper["code"])
        self.template = Template(self.f.parent, self.f.definition)
        self.engine, self.result = self.template.admit(
            self.f.f.journal, copy.deepcopy(self.f.fixture.graph), self.f.engine
        )
        self.gateway.event = {
            "action": "epic",
            "operation": "start",
            "profile": "epic-template",
            "graph": self.result["graph"],
        }
        self.registry = Registry(
            recovery_profiles(self.f.f.fixture.config, self.f.parent), templates=[self.template]
        )
        self.root = self.result["run_id"]
        self.contexts = Contexts(
            self.engine.config,
            self.f.f.journal,
            self.gateway,
            self.engine.artifacts,
            self.root,
            self.store.key,
            self.gateway.identity,
        )

    def test_two_role_cache_preparation_repeats_without_writes_or_journal_growth(self):
        first = self.contexts.prepare()
        self.assertTrue(all(v["complete"] for v in first))
        self.assertEqual(len(self.gateway.effects), 4)
        before = len(self.f.f.journal.events(self.root))
        self.assertEqual(self.contexts.prepare(), first)
        self.assertEqual(len(self.gateway.effects), 4)
        # Read-only helper RPC metadata may grow; cache ACKs/intents must not.
        self.assertEqual(
            len(
                [
                    e
                    for e in self.f.f.journal.events(self.root)[before:]
                    if e["kind"].startswith("epic_context")
                ]
            ),
            0,
        )
        self.assertEqual(pending(self.f.f.journal), [])
        self.assertEqual(self.gateway.rows[next(iter(self.gateway.rows))]["status"], "succeeded")
        self.assertFalse(
            any(e["kind"] == "broker_rpc_intent" for e in self.f.f.journal.events(self.root))
        )

    def test_idempotent_mode_cannot_send_repository_actions_and_final_role_stays_ordinary(self):
        for method, path in (
            ("NS_ACTION", "/repos/owner/repo/epic-namespace"),
            ("POST", "/repos/owner/repo/git/refs"),
        ):
            with self.assertRaises(PolicyError):
                self.contexts.transport("child").request(method, path, {}, idempotent_context=True)
        final = {
            **self.engine.config,
            "native_broker": self.engine.config["epic_delivery"]["final_broker"],
            "base_branch": "main",
        }
        self.assertIsNone(role_for_config(final))
        with self.assertRaises(PolicyError):
            ScriptTransport(final, self.gateway, self.f.f.journal, self.root).request(
                "NS_CONTEXT", "/repos/owner/repo/epic-context", {}, idempotent_context=True
            )
        self.assertEqual(self.gateway.effects, [])

    def lose_part_reply(self, *, part_only=False):
        checkpoints = Checkpoints(self.engine.config, self.gateway, self.store.key)
        writer = WriteAhead(
            self.engine.config,
            self.f.f.journal,
            self.engine.artifacts.directory,
            checkpoints,
            self.gateway.identity,
            profiles=self.registry,
        )
        self.f.f.journal.before_effect = writer.save
        if part_only:
            request = self.gateway.request

            def at_part(method, path, payload=None):
                if method == "POST":
                    decoded = broker.native.decode_request(payload["data"])
                    if decoded.get("method") == "NS_CONTEXT":
                        self.gateway.lose = (
                            decoded["payload"]["body"]["operation"] == "context-part"
                        )
                return request(method, path, payload)

            self.enterContext(patch.object(self.gateway, "request", side_effect=at_part))
        else:
            self.gateway.lose = True
        with self.assertRaises(RemoteError):
            self.contexts.prepare_role("child")
        return checkpoints

    def test_acknowledged_context_keeps_its_original_recovery_result_on_repeat(self):
        checkpoints = self.lose_part_reply(part_only=True)
        first = reconcile_existing(
            self.engine.config,
            self.f.f.journal,
            self.gateway,
            None,
            profiles=self.registry,
            control_key=self.store.key,
            artifacts=self.engine.artifacts,
            broker_details=True,
        )
        self.assertTrue(first["broker"][0]["evidence"]["observed"])
        self.assertEqual(pending(self.f.f.journal), [])
        repeated = reconcile_existing(
            self.engine.config,
            self.f.f.journal,
            self.gateway,
            None,
            profiles=self.registry,
            control_key=self.store.key,
            artifacts=self.engine.artifacts,
            broker_details=True,
        )
        self.assertIsNone(repeated)
        before = tuple(self.f.f.journal.connection.iterdump())
        jobs, effects = len(self.gateway.rows), copy.deepcopy(self.gateway.effects)
        for _ in range(2):
            restored = aggregate_recovery._completed_context_observations(
                self.engine.config,
                self.f.f.journal,
                self.gateway,
                self.registry,
                self.store.key,
                self.engine.artifacts,
            )
            self.assertEqual(restored, first["broker"])
            self.assertEqual(
                aggregate_recovery._with_completed_observations(repeated, restored), first
            )
        helper = next(
            e["data"]
            for e in reversed(self.f.f.journal.events(self.root))
            if e["kind"] == "broker_rpc_started"
        )
        changed = copy.deepcopy(self.gateway.rows[helper["remote_run"]])
        reply = json.loads(changed["output_tail"].removeprefix(MARKER))
        changed["output_tail"] = MARKER + json.dumps({**reply, "request_digest": "f" * 64})
        with patch.dict(self.gateway.rows, {helper["remote_run"]: changed}):
            with self.assertRaisesRegex(PolicyError, "original read response differs"):
                aggregate_recovery._completed_context_observations(
                    self.engine.config,
                    self.f.f.journal,
                    self.gateway,
                    self.registry,
                    self.store.key,
                    self.engine.artifacts,
                )
        self.assertEqual(tuple(self.f.f.journal.connection.iterdump()), before)
        self.assertEqual(len(self.gateway.rows), jobs)
        self.assertEqual(self.gateway.effects, effects)
        self.assertEqual(checkpoints.get()[0], checkpoints.head()["checkpoint"])

    def test_signed_context_read_and_ack_tail_survive_interrupted_reconciliation(self):
        self.check_signed_context_tail()

    def test_queued_context_read_tail_recovers_without_a_second_helper(self):
        self.check_signed_context_tail(queued=True)

    def test_failed_context_read_does_not_block_recovery_retry(self):
        self.check_signed_context_tail(incomplete="failed")

    def test_truncated_context_read_does_not_prove_ack_or_block_retry(self):
        self.check_signed_context_tail(incomplete="truncated")

    def check_signed_context_tail(self, *, queued=False, incomplete=None):
        from scripts.aggregate import bindings

        checkpoints = self.lose_part_reply(part_only=True)
        checkpoint, value = checkpoints.get()
        data = base64.b64decode(value["journal"])
        baseline_path = self.f.f.directory.parent / "native-context-baseline.sqlite3"
        baseline_path.write_bytes(data)
        baseline = Journal(baseline_path)
        try:
            sequence = baseline.connection.execute("SELECT MAX(sequence) FROM events").fetchone()[0]
            actual = {
                "events": {"last_sequence": sequence},
                "journal": bindings._client_journal_witness(baseline),
            }
        finally:
            baseline.close()
        if incomplete:
            request = self.gateway.request

            def incomplete_read(method, path, payload=None):
                result, headers = request(method, path, payload)
                if (
                    method == "POST"
                    and broker.native.decode_request(payload["data"])["method"] == "GET"
                ):
                    row = self.gateway.rows[result["run"]["id"]]
                    if incomplete == "failed":
                        row["status"] = "failed"
                    else:
                        row["output_cut"] = True
                return result, headers

            with patch.object(self.gateway, "request", side_effect=incomplete_read):
                with self.assertRaisesRegex(RemoteError, "failed or output is incomplete"):
                    reconcile_existing(
                        self.engine.config,
                        self.f.f.journal,
                        self.gateway,
                        None,
                        profiles=self.registry,
                        control_key=self.store.key,
                        artifacts=self.engine.artifacts,
                    )
            helpers, contexts = aggregate_recovery._read_helper_tails(
                self.engine.config,
                self.f.f.journal,
                self.gateway,
                self.registry,
                sequence,
                self.store.key,
                self.engine.artifacts,
            )
            self.assertFalse(contexts)
            self.assertEqual(
                aggregate_recovery._memory_matches(
                    self.f.f.journal,
                    data,
                    actual,
                    checkpoint,
                    value,
                    [],
                    read_helpers=helpers,
                    contexts=contexts,
                ),
                [],
            )
        if queued:
            request = self.gateway.request

            def queue_read(method, path, payload=None):
                if method == "GET" and path.endswith("/runs?limit=100"):
                    aid = path.split("/")[3]
                    return {
                        "runs": [
                            {"id": row["id"], "item_id": row.get("item_id")}
                            for row in self.gateway.rows.values()
                            if row["automation_id"] == aid
                        ]
                    }, {}
                result, headers = request(method, path, payload)
                if (
                    method == "POST"
                    and broker.native.decode_request(payload["data"]).get("method") == "GET"
                ):
                    row = self.gateway.rows[result["run"]["id"]]
                    item = "itm_" + row["id"]
                    row["item_id"] = row["item"]["id"] = item
                    return {"run": None, "item": {"id": item}}, headers
                return result, headers

            self.enterContext(patch.object(self.gateway, "request", side_effect=queue_read))
        result = reconcile_existing(
            self.engine.config,
            self.f.f.journal,
            self.gateway,
            None,
            profiles=self.registry,
            control_key=self.store.key,
            artifacts=self.engine.artifacts,
        )
        self.assertTrue(result["broker"][0]["observed"])
        before = tuple(self.f.f.journal.connection.iterdump())
        native_jobs, effects = len(self.gateway.rows), copy.deepcopy(self.gateway.effects)
        for _ in range(2):
            helpers, contexts = aggregate_recovery._read_helper_tails(
                self.engine.config,
                self.f.f.journal,
                self.gateway,
                self.registry,
                sequence,
                self.store.key,
                self.engine.artifacts,
            )
            self.assertEqual(
                aggregate_recovery._memory_matches(
                    self.f.f.journal,
                    data,
                    actual,
                    checkpoint,
                    value,
                    [],
                    read_helpers=helpers,
                    contexts=contexts,
                ),
                [],
            )
        if queued:
            wrong_queue = Journal(":memory:")
            try:
                self.f.f.journal.connection.backup(wrong_queue.connection)
                queue = next(
                    e
                    for e in wrong_queue.events(self.root)
                    if e["kind"] == "broker_rpc_queued" and e["sequence"] > sequence
                )
                wrong_queue.connection.execute(
                    "UPDATE events SET data=? WHERE sequence=?",
                    (json.dumps({**queue["data"], "item_id": "itm_unrelated"}), queue["sequence"]),
                )
                checked, context_acks = aggregate_recovery._read_helper_tails(
                    self.engine.config,
                    wrong_queue,
                    self.gateway,
                    self.registry,
                    sequence,
                    self.store.key,
                    self.engine.artifacts,
                )
                with self.assertRaisesRegex(PolicyError, "local state differs"):
                    aggregate_recovery._memory_matches(
                        wrong_queue,
                        data,
                        actual,
                        checkpoint,
                        value,
                        [],
                        read_helpers=checked,
                        contexts=context_acks,
                    )
            finally:
                wrong_queue.close()
        altered = Journal(":memory:")
        try:
            self.f.f.journal.connection.backup(altered.connection)
            ack = next(
                e
                for e in altered.events(self.root)
                if e["kind"] == "epic_context_acknowledged" and e["sequence"] > sequence
            )
            changed = {**ack["data"], "observed": False}
            altered.connection.execute(
                "UPDATE events SET data=? WHERE sequence=?",
                (json.dumps(changed), ack["sequence"]),
            )
            with self.assertRaisesRegex(PolicyError, "local state differs"):
                aggregate_recovery._memory_matches(
                    altered,
                    data,
                    actual,
                    checkpoint,
                    value,
                    [],
                    read_helpers=helpers,
                    contexts=contexts,
                )
        finally:
            altered.close()
        self.assertEqual(tuple(self.f.f.journal.connection.iterdump()), before)
        self.assertEqual(len(self.gateway.rows), native_jobs)
        self.assertEqual(self.gateway.effects, effects)
        self.assertEqual(checkpoints.head()["checkpoint"], checkpoint)

    def test_lost_accepted_part_restores_signed_checkpoint_and_resumes_without_reupload(self):
        checkpoints = self.lose_part_reply()
        self.assertEqual(len(pending(self.f.f.journal)), 1)
        downloaded = checkpoints.get()
        self.assertEqual(downloaded[1]["operation"]["kind"], "epic_context")
        self.gateway.status = "failed"
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            receipt = restore_checkpoint(
                self.engine.config,
                state,
                checkpoints,
                self.gateway,
                Mock(),
                checkpoint_data=downloaded,
                profiles=self.registry,
            )
            self.assertTrue(receipt["broker"]["observed"])
            self.assertFalse(receipt["broker"]["repository_mutation"])
            self.assertEqual(receipt["workers"], [])
            journal = Journal(state / "journal.sqlite3")
            try:
                self.assertEqual(pending(journal), [])
                self.gateway.status = "running"
                self.gateway.identity = {
                    **self.gateway.identity,
                    "run_id": "run_resumed",
                    "attempt_id": "att_resumed",
                }
                self.gateway.event = {
                    "action": "epic",
                    "operation": "resume",
                    "profile": "epic-template",
                    "run_id": self.root,
                }
                artifacts = Artifacts(state / "artifacts")
                journal.before_effect = WriteAhead(
                    self.engine.config,
                    journal,
                    artifacts.directory,
                    checkpoints,
                    self.gateway.identity,
                    profiles=self.registry,
                ).save
                resumed = Contexts(
                    self.engine.config,
                    journal,
                    self.gateway,
                    artifacts,
                    self.root,
                    self.store.key,
                    self.gateway.identity,
                )
                self.assertTrue(all(v["complete"] for v in resumed.prepare()))
                self.assertEqual(len(self.gateway.effects), 4)
                self.assertEqual(
                    sum(
                        role == "child" and op == "context-part"
                        for role, op, _ in self.gateway.effects
                    ),
                    1,
                )
                self.assertEqual(pending(journal), [])
                self.assertFalse(
                    any(e["kind"] == "broker_rpc_intent" for e in journal.events(self.root))
                )
            finally:
                journal.close()

    def test_ordinary_lane_reconciles_pending_epic_cache_with_explicit_key_and_artifact(self):
        self.lose_part_reply()
        result = reconcile_existing(
            self.f.parent,
            self.f.f.journal,
            self.gateway,
            Mock(),
            profiles=self.registry,
            control_key=self.store.key,
            artifacts=self.engine.artifacts,
        )
        self.assertEqual(result["mode"], "adopted_journal")
        self.assertEqual(result["workers"], [])
        self.assertEqual(len(result["broker"]), 1)
        self.assertEqual(result["broker"][0]["kind"], "epic_context")
        self.assertTrue(result["broker"][0]["observed"])
        self.assertFalse(result["broker"][0]["repository_mutation"])
        self.assertEqual(pending(self.f.f.journal), [])
        self.assertEqual(len(self.gateway.effects), 1)

    def test_signed_checkpoint_missing_context_artifact_refuses_before_remote_cache_read(self):
        checkpoints = self.lose_part_reply()
        original, value = checkpoints.get()
        changed = copy.deepcopy(value)
        del changed["artifacts"][self.contexts.artifact]
        # Authenticated but semantically incomplete state must be rejected too.
        bad = checkpoints.put(changed, original)
        downloaded = checkpoints.get()
        self.assertEqual(downloaded[0], bad)
        self.gateway.status = "failed"
        before = len(self.gateway.rows)
        with (
            tempfile.TemporaryDirectory() as folder,
            self.assertRaisesRegex(PolicyError, "artifact"),
        ):
            restore_checkpoint(
                self.engine.config,
                Path(folder),
                checkpoints,
                self.gateway,
                Mock(),
                checkpoint_data=downloaded,
                profiles=self.registry,
            )
        self.assertEqual(len(self.gateway.rows), before)
        self.assertEqual(len(self.gateway.effects), 1)


if __name__ == "__main__":
    unittest.main()

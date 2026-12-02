"""Real signed cache/store handlers behind a fixture platform gateway; no model runs."""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import test_checkpoint_delta
import test_epic_templates

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import epic_namespace_broker as broker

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

    def lose_part_reply(self):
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
        self.gateway.lose = True
        with self.assertRaises(RemoteError):
            self.contexts.prepare_role("child")
        return checkpoints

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

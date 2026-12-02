"""Typed controller actions against signed helpers and an actual bare Git remote."""

import copy
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_epic_integration_broker
import test_namespace_client

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_integration import Actions, reconcile
from collegium_pipeline.recovery import Checkpoints, WriteAhead, restore_checkpoint
from collegium_pipeline.transport import RemoteError


class NamespaceActionTests(unittest.TestCase):
    def setUp(self):
        self.f = test_namespace_client.NamespaceClientTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.git = test_epic_integration_broker.IntegrationBrokerTests()
        self.git.setUp()
        self.addCleanup(self.git.doCleanups)
        self.f.f.f.shared.refs["main"] = self.git.seed
        graph = copy.deepcopy(self.f.f.fixture.graph)
        graph["epic"]["source_id"] += "-actions"
        for node in graph["tickets"]:
            node["task"]["source_id"] += "-actions"
        self.engine, self.result = self.f.template.admit(self.f.f.f.journal, graph, self.f.f.engine)
        self.root = self.result["run_id"]
        self.gateway = self.f.gateway
        self.gateway.event = {
            "action": "epic",
            "operation": "start",
            "profile": "epic-template",
            "graph": self.result["graph"],
        }
        original = test_namespace_client.broker.handle

        def read(path):
            try:
                return self.git.read(path)
            except IndexError:
                if "/git/ref/heads/" in path:
                    return None
                raise

        def handle(*args, **kwargs):
            return original(*args, **kwargs, read=read, remote=str(self.git.remote))

        provider = patch.object(
            test_namespace_client.broker.native,
            "http_request",
            side_effect=lambda method, path, payload=None: (200, read(path)),
        )
        provider.start()
        self.addCleanup(provider.stop)
        self.patch = patch.object(test_namespace_client.broker, "handle", side_effect=handle)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.actions = Actions(
            self.engine.config,
            self.engine.journal,
            self.gateway,
            self.root,
            self.f.store.key,
            self.gateway.identity,
            artifacts=self.engine.artifacts,
        )

    def test_prepare_then_ensure_repeats_without_git_or_context_duplicates(self):
        before = len(self.engine.journal.events(self.root))
        self.assertIsNone(self.actions.contexts)
        with self.assertRaises(PolicyError):
            self.actions.ensure(self.engine)
        # No Git intent or cache transfer was admitted implicitly.
        self.assertEqual(self.gateway.effects, [])
        self.assertFalse(
            any(
                e["kind"] == "broker_intent" for e in self.engine.journal.events(self.root)[before:]
            )
        )
        self.actions.prepare_context()
        first = self.actions.ensure(self.engine)
        second = self.actions.ensure(self.engine)
        self.assertEqual(first, second)
        self.assertEqual(first["sha"], self.git.seed)
        self.assertEqual(first["ref"], "collegium-integration/" + self.root)
        self.assertEqual(
            [e[1] for e in self.gateway.effects],
            [
                "context-part",
                "context-finish",
                "context-part",
                "context-finish",
                "integration-action",
            ],
        )
        self.assertEqual(
            self.git.git("ls-remote", "origin", "refs/heads/main").split()[0], self.git.seed
        )

    def test_lost_git_reply_observes_original_effect_with_explicit_key_and_no_host_identity(self):
        self.actions.prepare_context()
        checkpoints = Checkpoints(self.engine.config, self.gateway, self.f.store.key)
        writer = WriteAhead(
            self.engine.config,
            self.engine.journal,
            self.engine.artifacts.directory,
            checkpoints,
            self.gateway.identity,
            profiles=self.f.registry,
        )
        self.engine.journal.before_effect = writer.save
        self.gateway.lose = True
        with self.assertRaises(RemoteError):
            self.actions.ensure(self.engine)
        operation = next(
            e["data"]["operation"]
            for e in reversed(self.engine.journal.events(self.root))
            if e["kind"] == "effect_attempt"
            and e["data"]["operation"].get("operation") == "epic_integration"
        )
        downloaded = checkpoints.get()
        before = list(self.gateway.effects)
        self.gateway.status = "succeeded"
        with patch.dict("os.environ", {}, clear=True):
            result = reconcile(
                self.engine.config,
                self.engine.journal,
                self.gateway,
                operation,
                control_key=self.f.store.key,
                artifacts=self.engine.artifacts,
            )
        self.assertEqual(result["sha"], self.git.seed)
        self.assertEqual(self.gateway.effects, before)
        self.gateway.status = "failed"
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {}, clear=True):
            restored = restore_checkpoint(
                self.engine.config,
                Path(folder),
                checkpoints,
                self.gateway,
                Mock(),
                checkpoint_data=downloaded,
                profiles=self.f.registry,
            )
        self.assertEqual(restored["broker"]["sha"], self.git.seed)
        self.assertEqual(self.gateway.effects, before)
        with self.assertRaises(PolicyError):
            reconcile(self.engine.config, self.engine.journal, self.gateway, operation)

    def test_exact_pre_effect_refusal_allows_fresh_authorized_resume(self):
        self.actions.prepare_context()
        checkpoints = Checkpoints(self.engine.config, self.gateway, self.f.store.key)
        self.engine.journal.before_effect = WriteAhead(
            self.engine.config,
            self.engine.journal,
            self.engine.artifacts.directory,
            checkpoints,
            self.gateway.identity,
            profiles=self.f.registry,
        ).save
        handler = test_namespace_client.broker.handle.side_effect
        aid = self.engine.config["epic_delivery"]["integration_broker"]["automation_id"]

        def lose_cache(policy, request, *args, **kwargs):
            if request["method"] == "NS_ACTION":
                shutil.rmtree(self.gateway.directory / aid / "contexts")
            return handler(policy, request, *args, **kwargs)

        test_namespace_client.broker.handle.side_effect = lose_cache
        try:
            with self.assertRaises(RemoteError):
                self.actions.ensure(self.engine)
        finally:
            test_namespace_client.broker.handle.side_effect = handler
        operation = next(
            e["data"]["operation"]
            for e in reversed(self.engine.journal.events(self.root))
            if e["kind"] == "effect_attempt"
            and e["data"]["operation"].get("operation") == "epic_integration"
        )
        receipt = reconcile(
            self.engine.config,
            self.engine.journal,
            self.gateway,
            operation,
            control_key=self.f.store.key,
            artifacts=self.engine.artifacts,
        )
        self.assertTrue(receipt["not_started"])
        self.assertFalse(receipt["evidence"]["historical_code_migration"])
        self.assertEqual(
            self.git.git("ls-remote", "origin", "refs/heads/collegium-integration/" + self.root), ""
        )
        self.gateway.identity = {
            **self.gateway.identity,
            "run_id": "run_resume",
            "attempt_id": "att_resume",
        }
        self.gateway.event = {
            "action": "epic",
            "operation": "resume",
            "profile": "epic-template",
            "run_id": self.root,
        }
        resumed = Actions(
            self.engine.config,
            self.engine.journal,
            self.gateway,
            self.root,
            self.f.store.key,
            self.gateway.identity,
            artifacts=self.engine.artifacts,
        )
        resumed.prepare_context()
        result = resumed.ensure(self.engine)
        self.assertEqual(result["sha"], self.git.seed)
        writes = len(self.gateway.effects)
        self.assertEqual(resumed.ensure(self.engine), result)
        self.assertEqual(len(self.gateway.effects), writes)


if __name__ == "__main__":
    unittest.main()

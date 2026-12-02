import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_epic_profile

from collegium_pipeline.config import config_digest
from collegium_pipeline.credentials import DEV_SERVER
from collegium_pipeline.domain import PolicyError, Task, digest
from collegium_pipeline.epic_profile import publication_policy
from collegium_pipeline.recovery import reconcile_broker, reconcile_existing
from collegium_pipeline.recovery_clients import observation_client
from collegium_pipeline.store import Journal


class RecoveryClientTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.journal = Journal(Path(temp.name) / "journal.sqlite3")
        self.addCleanup(self.journal.close)
        self.http = object()
        self.provided = Mock()
        self.provided.ref.side_effect = AssertionError("Wrong originating broker was reused")
        self.profile = {
            "server": DEV_SERVER,
            "project_id": "prj_" + "a" * 32,
            "repository": "owner/repo",
            "repository_id": 123,
            "base_branch": "main",
            "broker_transport": "collegium_script",
            "native_broker": {"automation_id": "aut_" + "1" * 32, "approved_digest": "a" * 64},
        }

    def intent(self, root, payload):
        operation = {
            "kind": "broker",
            "run_id": root,
            "key": "branch",
            "operation": "branch",
            "payload": payload,
        }
        self.journal.record(
            root,
            "broker_intent",
            {
                "key": "branch",
                "identity": digest(
                    {"run": root, "key": "branch", "operation": "branch", "payload": payload}
                ),
            },
        )
        self.journal.record(root, "effect_attempt", {"operation": operation})
        return operation

    def test_mixed_frozen_profiles_get_their_own_native_observation_clients(self):
        profiles = []
        roots = []
        for number in [1, 2]:
            profile = {
                **self.profile,
                "native_broker": {
                    "automation_id": "aut_" + str(number) * 32,
                    "approved_digest": "a" * 64,
                },
            }
            root = self.journal.admit(
                Task("text", str(number), "owner/repo", "t", "r"), config_digest(profile)
            )
            roots.append(root)
            profiles.append(profile)
            self.intent(root, {"ref": "refs/heads/collegium/" + root, "sha": "b" * 40})
        selected = []

        def native(profile, http, journal, root):
            self.assertIs(http, self.http)
            self.assertIs(journal, self.journal)
            selected.append((root, profile["native_broker"]["automation_id"]))
            client = Mock()
            client.ref.return_value = "b" * 40
            return client

        with patch("collegium_pipeline.native_broker.NativeGithubApp", side_effect=native):
            result = reconcile_existing(
                profiles[0],
                self.journal,
                self.http,
                self.provided,
                profiles={config_digest(p): p for p in profiles},
            )
        self.assertCountEqual(
            selected,
            [
                (root, p["native_broker"]["automation_id"])
                for root, p in zip(roots, profiles, strict=True)
            ],
        )
        self.assertEqual(result["external_mutations"], 0)
        self.provided.ref.assert_not_called()
        self.provided.mutate.assert_not_called()

    def test_final_epic_recovery_uses_the_final_role_and_target(self):
        fixture = test_epic_profile.EpicProfileTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        config = {**fixture.config, "broker_transport": "collegium_script"}
        fixture.f.config = config
        engine = fixture.f.new_engine()
        root = engine.admit(fixture.graph)["run_id"]
        doc = engine.load(root)
        doc["integration_head"] = "d" * 40
        policy = publication_policy(config, root, doc)
        doc["final_pr"] = {
            "policy_digest": digest(policy),
            "head": "d" * 40,
            "target_head": fixture.f.base,
        }
        engine.save(root, doc)
        payload = {"ref": "refs/heads/collegium/" + root, "sha": "d" * 40}
        fixture.f.journal.record(
            root,
            "broker_intent",
            {
                "key": "branch",
                "identity": digest(
                    {"run": root, "key": "branch", "operation": "branch", "payload": payload}
                ),
            },
        )
        operation = {"run_id": root, "key": "branch", "operation": "branch", "payload": payload}
        client = Mock()
        client.ref.return_value = "d" * 40
        with patch(
            "collegium_pipeline.native_broker.NativeGithubApp", return_value=client
        ) as native:
            result = reconcile_broker(
                config,
                fixture.f.journal,
                self.provided,
                operation,
                http=self.http,
            )
        selected, http, journal, selected_root = native.call_args.args
        self.assertEqual(selected["base_branch"], "main")
        self.assertEqual(selected["native_broker"], config["epic_delivery"]["final_broker"])
        self.assertNotEqual(selected["native_broker"], config["native_broker"])
        self.assertIs(http, self.http)
        self.assertIs(journal, fixture.f.journal)
        self.assertEqual(selected_root, root)
        self.assertEqual(result, {"branch": "collegium/" + root})
        self.provided.ref.assert_not_called()

    def test_integration_recovery_receives_explicit_raw_platform_http(self):
        operation = {"operation": "epic_integration", "run_id": "root"}
        with patch(
            "collegium_pipeline.epic_integration.reconcile", return_value={"observed": True}
        ) as typed:
            result = reconcile_broker(
                self.profile,
                self.journal,
                self.provided,
                operation,
                http=self.http,
                control_key="explicit-control-key",
                artifacts="immutable-artifact-directory",
            )
        typed.assert_called_once_with(
            self.profile,
            self.journal,
            self.http,
            operation,
            control_key="explicit-control-key",
            artifacts="immutable-artifact-directory",
        )
        self.assertEqual(result, {"observed": True})

    def test_missing_native_http_cannot_fall_back_to_another_broker(self):
        with self.assertRaisesRegex(PolicyError, "explicit platform HTTP"):
            observation_client(
                self.profile, self.journal, "root", http=None, provided=self.provided
            )
        self.assertFalse(self.provided.mock_calls)

    def test_observation_client_refuses_mutation_for_supplied_prototype_too(self):
        client = observation_client({}, self.journal, "root", http=None, provided=self.provided)
        with self.assertRaisesRegex(PolicyError, "cannot mutate"):
            client.mutate("branch", {"ref": "refs/heads/main", "sha": "a" * 40})
        self.provided.mutate.assert_not_called()

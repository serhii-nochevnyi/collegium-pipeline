"""Canonical full-member settlement and real signed checkpoint target recovery."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_checkpoint_delta
import test_epic_templates
import test_target_authority

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import target_client, target_prepare, target_revision
from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_templates import Registry, Template
from collegium_pipeline.native_broker import binding_digest
from collegium_pipeline.recovery import (
    Checkpoints,
    WriteAhead,
    recovery_profiles,
    restore_checkpoint,
)
from collegium_pipeline.store import Journal


class TargetClientTests(unittest.TestCase):
    def setUp(self):
        self.f = test_epic_templates.EpicTemplateTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.rpc = test_checkpoint_delta.Rpc(
            Path(self.temp.name),
            owner=self.f.parent["recovery_store"]["owner"],
            project=self.f.parent["project_id"],
        )
        self.f.parent["recovery_store"] = copy.deepcopy(self.rpc.config["recovery_store"])
        for role in ("native_broker", "integration_broker", "final_broker"):
            binding = self.f.definition["delivery"][role]
            binding["approved_digest"] = binding_digest(
                *test_target_authority.old_helper(
                    self.f.parent["project_id"], binding["automation_id"]
                )
            )
        self.f.template = Template(self.f.parent, self.f.definition)
        self.f.registry = Registry(
            recovery_profiles(self.f.f.fixture.config, self.f.parent), templates=[self.f.template]
        )
        self.engine, admitted = self.f.admit("-target-client")
        self.root, self.journal = admitted["run_id"], self.engine.journal
        doc = self.engine.load(self.root)
        original = doc["epic_publication"]["target_head"]
        source, target = "3" * 40, "f" * 40
        doc["epic_publication"]["bootstrap"]["action"] = {
            "kind": "ensure",
            "expected_head": None,
            "previous_closed": None,
            "target_head": original,
        }
        doc["epic_publication"]["bootstrap"]["state"] = "ready"
        doc.update(
            base=original,
            integration_head=source,
            native_head=source,
            state="waiting_final_target_refresh",
            paused=True,
            finalization_hold={
                "schema_version": "epic-finalization-hold/v1",
                "code": "final_target_changed",
                "expected_target": original,
                "observed_target": target,
                "source_head": source,
                "required_action": "review_target_revision",
            },
        )
        for n in doc["nodes"].values():
            n.update(
                state="merged",
                merged={"head": "2" * 40},
                native_merge={"ref": self.engine.config["base_branch"], "sha": "3" * 40},
            )
        self.engine.save(self.root, doc)
        self.jobs = []
        for index, owner in enumerate(
            [self.root, *[n["run_id"] for n in doc["nodes"].values()]], 1
        ):
            task = json.loads(self.journal.get(owner)["task"])
            job = self.f.worker(self.engine.config, owner, task)
            self.jobs.append(job)
            self.journal.record(
                job,
                "dispatch_request",
                {
                    "request": {
                        "binding": {
                            "agent_id": "agent_" + "a" * 32,
                            "project_id": self.engine.config["project_id"],
                        }
                    }
                },
            )
            self.journal.record(
                job,
                "launched",
                {"session_id": "ses_" + str(index) * 32, "turn_id": "run_" + str(index) * 32},
            )
            self.journal.connection.execute(
                "UPDATE runs SET state='worker_completed' WHERE id=?", (job,)
            )
        config = self.engine.config
        self.policy = {
            "schema_version": "epic-target-policy/v1",
            **{k: config[k] for k in ("server", "project_id", "repository", "repository_id")},
            "owner": config["recovery_store"]["owner"],
            "root_id": self.root,
            "integration_branch": config["base_branch"],
            "final_branch": config["epic_delivery"]["final_branch"],
            "origin_digest": config["epic_origin"]["template_digest"],
            "config_digest": config_digest(config),
            "graph_digest": doc["graph_digest"],
            "bootstrap_digest": contract.identity(doc["epic_publication"]["bootstrap"]["action"]),
            "admission_target": original,
            "children": {k: n["run_id"] for k, n in doc["nodes"].items()},
            "allowed_paths": sorted({p for n in doc["graph"]["tickets"] for p in n["paths"]}),
            "original_helpers": sorted(
                {
                    config["epic_delivery"][k]["automation_id"]
                    for k in ("native_broker", "integration_broker", "final_broker")
                }
            ),
            "original_helper_pins": {
                config["epic_delivery"][k]["automation_id"]: config["epic_delivery"][k][
                    "approved_digest"
                ]
                for k in ("native_broker", "integration_broker", "final_broker")
            },
        }
        event_core = {
            "hold_digest": contract.identity(doc["finalization_hold"]),
            "expected_head": source,
            "target_head": target,
        }
        self.http = test_target_authority.OwnerHttp(self.policy, event_core)
        self.engine.http = self.http
        self.identity = {
            "automation_id": self.policy["owner"],
            "run_id": self.http.run["id"],
            "attempt_id": self.http.run["attempts"][0]["id"],
        }
        self.binding = {"automation_id": "aut_" + "e" * 32, "approved_digest": "9" * 64}

    def prepare(self):
        return target_client.Actions.prepare(
            self.engine,
            self.root,
            self.policy,
            self.binding,
            self.identity,
            self.rpc.key,
            clock=lambda: 100,
        )

    def test_preparer_checks_root_children_and_combined_jobs_without_changing_acceptance(self):
        before = copy.deepcopy(self.engine.load(self.root))
        value = target_prepare.prepare(self.engine, self.root, self.policy, intent_timestamp=100)
        self.assertEqual(len(value["settlement"]["sessions"]), len(self.jobs))
        self.assertEqual(value["settlement"]["children"], self.policy["children"])
        self.assertEqual(self.engine.load(self.root), before)
        worker = self.jobs[-1]
        self.journal.connection.execute(
            "UPDATE runs SET pending_intent='uncertain' WHERE id=?", (worker,)
        )
        with self.assertRaisesRegex(PolicyError, "worker dispatch"):
            target_prepare.prepare(self.engine, self.root, self.policy, intent_timestamp=100)

    def test_unknown_rpc_submission_and_final_publication_intent_are_not_settled(self):
        self.journal.record(self.root, "broker_rpc_intent", {"key": "a" * 64})
        with self.assertRaisesRegex(PolicyError, "helper submission"):
            self.prepare()
        self.journal.record(
            self.root, "broker_rpc_refused", {"key": "a" * 64, "remote_run_created": False}
        )
        self.journal.record(
            self.root, "broker_intent", {"key": "pr", "identity": "a" * 64, "operation": "pr"}
        )
        self.journal.record(
            self.root, "broker_done", {"key": "pr", "identity": "a" * 64, "result": {}}
        )
        with self.assertRaisesRegex(PolicyError, "final publication intent"):
            self.prepare()

    def test_known_mutating_helper_must_be_authoritatively_terminal(self):
        worker = self.jobs[0]
        self.journal.record(worker, "broker_rpc_intent", {"key": "b" * 64})
        self.journal.record(
            worker,
            "broker_rpc_started",
            {"key": "b" * 64, "mutation": True, "remote_run": self.http.helper["id"]},
        )
        self.http.helper.update(status="running", ended_at=None)
        with self.assertRaisesRegex(PolicyError, "active or unverified"):
            self.prepare()
        self.http.helper.update(status="succeeded", ended_at=1000)
        action = self.prepare()
        self.assertEqual(
            action.prepared["settlement"]["helper_runs"],
            [
                {
                    "run_id": self.http.helper["id"],
                    "automation_id": self.http.helper["automation_id"],
                }
            ],
        )

    def test_lost_ack_signed_cold_restore_observes_original_helper_without_second_mutation(self):
        action = self.prepare()
        original = copy.deepcopy(self.engine.load(self.root))
        external, writes = {}, []
        binding, policy, key = self.binding, self.policy, self.rpc.key

        class Transport:
            def __init__(self, config, *args, **kwargs):
                assert config["native_broker"] == binding and "epic_origin" not in config
                self.config = config

            def scope(self):
                return None

            def request(self, method, path, payload):
                body = target_revision.verified(payload["proof"], policy, key)["body"]
                if method == "GET":
                    assert body["purpose"] == "observe"
                    return {"observed": bool(external), **external}, {}
                assert method == "TARGET_REVISION" and body["purpose"] == "write"
                writes.append(body["action_id"])
                external.update(
                    sha=target_revision.commit_identity(body["core"], policy, key, tree="5" * 40),
                    ref=policy["integration_branch"],
                    receipt=target_revision.receipt(body["core"], policy, key, tree="5" * 40),
                    target_current=True,
                    observed_target=body["core"]["target_head"],
                    already_observed=True,
                )
                from collegium_pipeline.transport import RemoteError

                raise RemoteError("Accepted target publication ACK lost", unknown_outcome=True)

        store = Checkpoints(self.engine.config, self.rpc, key)
        writer = WriteAhead(
            self.engine.config,
            self.journal,
            self.f.f.directory,
            store,
            self.identity,
            profiles=self.f.registry,
        )
        self.journal.before_effect = writer.save
        with patch.object(target_client, "ScriptTransport", Transport):
            # Reconstruct after the exact witness exists to exercise real PRBroker.
            action = target_client.Actions(
                self.engine.config, self.journal, self.http, self.root, key, observation_only=False
            )
            from collegium_pipeline.transport import RemoteError

            with self.assertRaises(RemoteError):
                action.perform()
            repeated_action = self.prepare()
            self.assertTrue(repeated_action.observation_only)
            self.assertFalse(
                any(
                    e["kind"] == "epic_target_retry_authority"
                    for e in self.journal.events(self.root)
                )
            )
            checkpoint = store.get()
            self.http.run.update(status="failed")
            self.http.run["attempts"][0]["status"] = "failed"
            with tempfile.TemporaryDirectory() as folder:
                state = Path(folder)
                result = restore_checkpoint(
                    self.engine.config,
                    state,
                    store,
                    self.http,
                    Mock(),
                    checkpoint_data=checkpoint,
                    profiles=self.f.registry,
                )
                repeated = restore_checkpoint(
                    self.engine.config,
                    state,
                    store,
                    self.http,
                    Mock(),
                    checkpoint_data=checkpoint,
                    profiles=self.f.registry,
                )
                self.assertEqual(result["external_mutations"], 0)
                self.assertTrue(repeated["already_imported"])
                restored = Journal(state / "journal.sqlite3")
                try:
                    recovered = target_client.Actions(
                        self.engine.config, restored, self.http, self.root, key
                    )
                    receipt = recovered.perform()
                    self.assertEqual(receipt["sha"], external["sha"])
                    doc = json.loads(
                        restored.connection.execute(
                            "SELECT document FROM epics WHERE run_id=?", (self.root,)
                        ).fetchone()[0]
                    )
                    self.assertEqual(doc, original)
                finally:
                    restored.close()
        self.assertEqual(len(writes), 1)

    def test_write_needs_fresh_checkpoint_and_positive_failure_renews_only_the_same_core(self):
        from collegium_pipeline.store import CheckpointError

        action = self.prepare()
        result, writes = {}, []

        def request(method, path, payload):
            if method == "GET":
                return {"observed": bool(result), **result}, {}
            body = target_revision.verified(payload["proof"], self.policy, self.rpc.key)["body"]
            writes.append(body["action_id"])
            result.update(
                sha=target_revision.commit_identity(
                    body["core"], self.policy, self.rpc.key, tree="5" * 40
                ),
                ref=self.policy["integration_branch"],
                receipt=target_revision.receipt(
                    body["core"], self.policy, self.rpc.key, tree="5" * 40
                ),
                already_observed=True,
                observed_target=body["core"]["target_head"],
                target_current=True,
            )
            return {}, {}

        transport = Mock()
        transport.request.side_effect = request
        action.transport = transport
        with self.assertRaisesRegex(PolicyError, "checkpoint"):
            action.mutate("epic_target_revision", action.prepared["core"])
        transport.request.assert_not_called()
        with self.assertRaisesRegex(PolicyError, "write-ahead"):
            action.perform()
        transport.request.assert_not_called()
        self.journal.before_effect = lambda operation: None
        with self.assertRaises(CheckpointError):
            action.perform()
        self.assertEqual(writes, [])
        renewed = target_client.Actions.prepare(
            self.engine,
            self.root,
            self.policy,
            self.binding,
            self.identity,
            self.rpc.key,
            clock=lambda: 200,
        )
        self.assertFalse(renewed.observation_only)
        self.assertEqual(renewed.prepared, action.prepared)
        self.assertEqual(renewed.body["observe"], action.body["observe"])
        self.assertEqual(renewed.write_authority["body"]["issued_at"], 200)
        renewed.transport = transport
        writer = WriteAhead(
            self.engine.config,
            self.journal,
            self.f.f.directory,
            Checkpoints(self.engine.config, self.rpc, self.rpc.key),
            self.identity,
            profiles=self.f.registry,
        )
        self.journal.before_effect = writer.save
        self.assertEqual(renewed.perform()["sha"], result["sha"])
        self.assertEqual(len(writes), 1)
        with self.assertRaises(PolicyError):
            renewed.mutate("epic_target_revision", renewed.prepared["core"])
        self.assertEqual(len(writes), 1)

    def test_associationless_recovered_effect_requires_all_exact_old_helpers_idle(self):
        descriptor = {
            "kind": "broker",
            "run_id": self.root,
            "key": "prior-integration",
            "operation": "epic_integration",
            "payload": {"prior": True},
        }
        identity = contract.identity(
            {
                "run": self.root,
                "key": descriptor["key"],
                "operation": descriptor["operation"],
                "payload": descriptor["payload"],
            }
        )
        self.journal.record(
            self.root,
            "broker_intent",
            {"key": descriptor["key"], "operation": descriptor["operation"], "identity": identity},
        )
        self.journal.record(self.root, "effect_attempt", {"operation": descriptor})
        self.journal.record(
            self.root,
            "broker_done",
            {"key": descriptor["key"], "identity": identity, "result": {"sha": "3" * 40}},
        )
        old = self.http.old[self.policy["original_helpers"][0]]
        old[0]["running_run_id"] = "run_" + "6" * 32
        with self.assertRaisesRegex(PolicyError, "pinned helpers to be idle"):
            self.prepare()
        old[0]["running_run_id"] = None
        original_files = copy.deepcopy(old[1]["current"]["files"])
        old[1]["current"]["files"]["original.py"] = "Changed helper"
        with self.assertRaisesRegex(PolicyError, "pinned helpers to be idle"):
            self.prepare()
        old[1]["current"]["files"] = original_files
        action = self.prepare()
        self.assertEqual(action.prepared["settlement"]["helper_runs"], [])
        self.assertEqual(
            action.prepared["settlement"]["helpers_idle"], self.policy["original_helpers"]
        )

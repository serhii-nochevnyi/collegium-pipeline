"""Frozen repository witness uses actual admission, settlement and adoption readers."""

import copy
import unittest
from unittest.mock import patch

import test_target_client

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import (
    target_client,
    target_prepare,
    target_repo,
    target_repo_witness,
    target_revision,
    target_state,
)
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_integration import Actions as IntegrationActions
from collegium_pipeline.epic_templates import VALIDATION_ROOT, Template


class RepositoryWitnessTests(unittest.TestCase):
    def setUp(self):
        fixture = test_target_client.TargetClientTests()

        def admitted_template(parent, definition):
            definition = copy.deepcopy(definition)
            ceiling = target_repo.policy_for_config(
                Template(parent, definition).profile(VALIDATION_ROOT)
            )
            definition["execution"]["target_policy"] = {
                "schema_version": "epic-target-grant/v1",
                "mode": "disjoint_once",
                "max_advances": 1,
                "ceiling_digest": contract.identity(ceiling),
                "helper_binding": {"automation_id": "aut_" + "9" * 32, "approved_digest": "9" * 64},
            }
            if getattr(self, "native_helper", False):
                from pathlib import Path

                from collegium_pipeline import target_repo_package
                from collegium_pipeline.native_broker import binding_digest

                helper = target_repo_package.automation(
                    Path(__file__).resolve().parents[1],
                    ceiling,
                    parent["github_connection_id"],
                    "repo-target-fixture",
                )
                row = {
                    "id": "aut_" + "9" * 32,
                    "project_id": helper["project_id"],
                    "status": "paused",
                    "triggers": helper["triggers"],
                    "target": {
                        "kind": "script",
                        **{
                            k: helper.get(k, [])
                            for k in (
                                "command",
                                "secrets",
                                "repositories",
                                "variables",
                                "mcp_servers",
                            )
                        },
                    },
                }
                code = {"current": {"version": 1, "files": helper["code"]["files"]}}
                definition["execution"]["target_policy"]["helper_binding"]["approved_digest"] = (
                    binding_digest(row, code)
                )
                self.helper_metadata = row, code
            return Template(parent, definition)

        with patch.object(test_target_client, "Template", side_effect=admitted_template):
            fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        engine, root, journal, key = fixture.engine, fixture.root, fixture.journal, fixture.rpc.key
        self.ceiling = target_repo.policy_for_config(engine.config)
        self.event = {
            "action": "epic",
            "operation": "start",
            "profile": "epic-template",
            "graph": engine.load(root)["graph"],
        }
        fixture.http.run["item"]["event"]["data"] = copy.deepcopy(self.event)
        action = IntegrationActions(
            engine.config,
            journal,
            engine.http,
            root,
            key,
            fixture.identity,
            artifacts=engine.artifacts,
        )
        original = engine.load(root)["epic_publication"]["target_head"]
        core = action.core(
            {"kind": "probe", "operation": "ensure", "head": original, "target_head": original}
        )
        probe = {
            "core": core,
            "pr": {"number": 90, "node_id": "PR_probe"},
            "sha": original,
            "ref": engine.config["base_branch"],
            "state": "open",
        }
        name = "integration:" + core["action_id"]
        identity = contract.identity(
            {"run": root, "key": name, "operation": "epic_integration", "payload": core}
        )
        journal.record(root, "epic_integration_prepared", {"core": core})
        journal.record(
            root,
            "broker_intent",
            {"key": name, "identity": identity, "operation": "epic_integration"},
        )
        journal.record(
            root,
            "broker_done",
            {
                "key": name,
                "identity": identity,
                "result": {k: v for k, v in probe.items() if k != "core"},
            },
        )
        doc = engine.load(root)
        doc["ci_probe"] = probe
        engine.save(root, doc)
        self.capability = target_repo.create(engine, root, self.ceiling, key)
        self.policy, _ = target_repo.literal_policies(self.capability, self.ceiling, key)
        self.prepared = target_prepare.prepare(engine, root, self.policy, intent_timestamp=100)
        frames = {
            purpose: target_revision.request(
                self.prepared["core"],
                self.policy,
                key,
                purpose=purpose,
                native_identity=fixture.identity,
                issued_at=100,
                expires_at=1000,
            )
            for purpose in ("write", "observe")
        }
        self.proof = target_repo_witness.create(
            engine.config, root, self.capability, self.prepared, frames, self.event, key
        )

    def test_roundtrip_through_existing_original_state_reader(self):
        f = self.f
        f.journal.record(f.root, "epic_target_prepared", self.proof)
        event, body = target_state.original(f.engine.config, f.journal, f.root, f.rpc.key)
        self.assertEqual(event["data"], self.proof)
        self.assertEqual(body["prepared"], self.prepared)
        for purpose in ("write", "observe"):
            wire = target_repo_witness.payload(body, purpose)
            from collegium_pipeline import target_repo_authority

            auth, policy, _ = target_repo_authority.checked(wire, self.ceiling, f.rpc.key)
            self.assertEqual(auth["purpose"], purpose)
            self.assertEqual(policy, self.policy)
        self.assertNotIn("graph", body["owner_authority"])

    def test_foreign_grant_or_changed_original_request_is_rejected(self):
        f = self.f
        changed = copy.deepcopy(self.proof["body"])
        changed["binding"]["automation_id"] = "aut_" + "8" * 32
        with self.assertRaisesRegex(PolicyError, "frozen admitted grant"):
            target_client.checked(
                contract.signed(changed, f.rpc.key), f.engine.config, f.root, f.rpc.key
            )
        changed = copy.deepcopy(self.proof["body"])
        changed["owner_authority"]["observe"] = changed["owner_authority"]["write"]
        with self.assertRaises(ValueError):
            target_client.checked(
                contract.signed(changed, f.rpc.key), f.engine.config, f.root, f.rpc.key
            )

    def test_signed_cold_restore_observes_original_rpc_without_second_write(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock

        from collegium_pipeline import target_repo_authority, target_repo_client
        from collegium_pipeline.recovery import Checkpoints, WriteAhead, restore_checkpoint
        from collegium_pipeline.store import Journal
        from collegium_pipeline.transport import RemoteError

        f = self.f
        external, writes = {}, []
        fixture = self

        class Transport:
            def __init__(self, config, http, journal, root, key, policy, capability):
                self.config = {
                    k: v
                    for k, v in config.items()
                    if k not in {"epic_origin", "epic_delivery", "epic_service_test", "pr_draft"}
                }
                self.config["native_broker"] = capability["body"]["grant"]["helper_binding"]

            def scope(self):
                return None

            def request(self, method, path, payload):
                auth, policy, _ = target_repo_authority.checked(payload, fixture.ceiling, f.rpc.key)
                target_repo_authority.owner_checked(payload, fixture.ceiling, f.rpc.key, f.http)
                core = payload["request"]["proof"]["body"]["core"]
                if method == "GET":
                    if auth["purpose"] != "observe":
                        raise AssertionError("Readback cannot carry write authority")
                    return {"observed": bool(external), **external}, {}
                if (method, auth["purpose"]) != ("TARGET_REPO_REVISION", "write"):
                    raise AssertionError("Only the original typed target may write")
                writes.append(contract.identity(payload))
                external.update(
                    sha=target_revision.commit_identity(core, policy, f.rpc.key, tree="5" * 40),
                    ref=policy["integration_branch"],
                    receipt=target_revision.receipt(core, policy, f.rpc.key, tree="5" * 40),
                    target_current=True,
                    observed_target=core["target_head"],
                    already_observed=True,
                )
                raise RemoteError("Target publication ACK lost", unknown_outcome=True)

        original = copy.deepcopy(f.engine.load(f.root))
        store = Checkpoints(f.engine.config, f.rpc, f.rpc.key)
        writer = WriteAhead(
            f.engine.config,
            f.journal,
            f.f.f.directory,
            store,
            f.identity,
            profiles=f.f.registry,
        )
        f.journal.before_effect = writer.save
        with patch.object(target_repo_client, "Transport", Transport):
            action = target_repo_client.Actions.prepare(
                f.engine,
                f.root,
                f.identity,
                self.event,
                f.rpc.key,
                clock=lambda: 100,
            )
            with self.assertRaises(RemoteError):
                action.perform()
            self.assertTrue(
                target_repo_client.Actions.prepare(
                    f.engine,
                    f.root,
                    f.identity,
                    self.event,
                    f.rpc.key,
                ).observation_only
            )
            checkpoint = store.get()
            f.http.run["status"] = "failed"
            f.http.run["attempts"][0]["status"] = "failed"
            with tempfile.TemporaryDirectory() as temporary:
                state = Path(temporary)
                first = restore_checkpoint(
                    f.engine.config,
                    state,
                    store,
                    f.http,
                    Mock(),
                    checkpoint_data=checkpoint,
                    profiles=f.f.registry,
                )
                second = restore_checkpoint(
                    f.engine.config,
                    state,
                    store,
                    f.http,
                    Mock(),
                    checkpoint_data=checkpoint,
                    profiles=f.f.registry,
                )
                self.assertEqual(first["external_mutations"], 0)
                self.assertTrue(second["already_imported"])
                restored = Journal(state / "journal.sqlite3")
                try:
                    receipt = target_repo_client.Actions(
                        f.engine.config,
                        restored,
                        f.http,
                        f.root,
                        f.rpc.key,
                    ).perform()
                    self.assertEqual(receipt["sha"], external["sha"])
                    doc = json.loads(
                        restored.connection.execute(
                            "SELECT document FROM epics WHERE run_id=?",
                            (f.root,),
                        ).fetchone()[0]
                    )
                    self.assertEqual(doc, original)
                finally:
                    restored.close()
        self.assertEqual(len(writes), 1)

    def test_proven_unstarted_retry_keeps_core_and_uses_actual_resume_owner(self):
        from collegium_pipeline import target_repo_client
        from collegium_pipeline.config import config_digest

        f = self.f
        first = target_repo_client.Actions.prepare(
            f.engine,
            f.root,
            f.identity,
            self.event,
            f.rpc.key,
            clock=lambda: 100,
        )
        # No independent write-ahead hook means no intent/RPC was submitted.
        with self.assertRaisesRegex(PolicyError, "write-ahead"):
            first.perform()
        current = {
            "automation_id": f.identity["automation_id"],
            "run_id": "run_" + "7" * 32,
            "attempt_id": "att_" + "8" * 32,
        }
        resume = {
            "action": "epic",
            "operation": "resume",
            "profile": "epic-template",
            "run_id": f.root,
        }
        f.http.run.update(id=current["run_id"])
        f.http.run["attempts"][0]["id"] = current["attempt_id"]
        f.http.run["item"]["event"]["data"] = resume
        f.http.owner["running_run_id"] = current["run_id"]
        retried = target_repo_client.Actions.prepare(
            f.engine,
            f.root,
            current,
            resume,
            f.rpc.key,
            clock=lambda: 101,
        )
        self.assertFalse(retried.observation_only)
        self.assertEqual(retried.prepared, first.prepared)
        self.assertEqual(
            retried.payload("write")["request"]["proof"]["body"]["native_identity"], current
        )
        self.assertEqual(retried.payload("observe"), first.payload("observe"))
        value = {
            "operation": retried.descriptor(),
            "identity": current,
            "epic_origins": f.f.registry.origins(f.journal),
            "epic_origin": f.engine.config["epic_origin"],
            "config_digest": config_digest(f.engine.config),
        }
        f.f.registry.validate_checkpoint(
            f.journal, value, origin_event=resume, control_key=f.rpc.key
        )
        value["identity"] = f.identity
        with self.assertRaisesRegex(PolicyError, "original owner"):
            f.f.registry.validate_checkpoint(
                f.journal, value, origin_event=resume, control_key=f.rpc.key
            )
        # A second positive no-effect renewal remains monotonic even if the
        # caller's clock has not advanced; it never replaces the core/observer.
        again = target_repo_client.Actions.prepare(
            f.engine,
            f.root,
            current,
            resume,
            f.rpc.key,
            clock=lambda: 101,
        )
        self.assertEqual(again.write_authority["body"]["issued_at"], 102)
        self.assertEqual(again.prepared, first.prepared)
        self.assertEqual(
            len([e for e in f.journal.events(f.root) if e["kind"] == "epic_target_prepared"]), 1
        )

    def test_completed_typed_no_effect_rpc_is_not_an_original_mutating_helper(self):
        from collegium_pipeline import target_repo_client

        f = self.f
        action = target_repo_client.Actions.prepare(
            f.engine,
            f.root,
            f.identity,
            self.event,
            f.rpc.key,
            clock=lambda: 100,
        )
        descriptor = action.descriptor()
        expected = contract.identity(
            {
                "run": f.root,
                "key": descriptor["key"],
                "operation": descriptor["operation"],
                "payload": descriptor["payload"],
            }
        )
        f.journal.record(
            f.root,
            "broker_intent",
            {"key": descriptor["key"], "identity": expected, "operation": descriptor["operation"]},
        )
        sequence = f.journal.events(f.root)[-1]["sequence"]
        f.journal.record(f.root, "effect_attempt", {"operation": descriptor})
        rpc_key = contract.identity(action.write_requests()[0])
        f.journal.record(f.root, "broker_rpc_intent", {"key": rpc_key})
        remote = "run_" + "9" * 32
        f.journal.record(
            f.root, "broker_rpc_started", {"key": rpc_key, "mutation": True, "remote_run": remote}
        )
        f.journal.record(f.root, "effect_not_started", {"operation": descriptor})
        f.journal.record(
            f.root,
            "broker_not_started",
            {
                "key": descriptor["key"],
                "identity": expected,
                "intent_sequence": sequence,
                "descriptor_digest": contract.identity(descriptor),
                "evidence": {"request_digest": rpc_key, "native_run": remote},
            },
        )
        retried = target_repo_client.Actions.prepare(
            f.engine,
            f.root,
            f.identity,
            self.event,
            f.rpc.key,
            clock=lambda: 101,
        )
        self.assertFalse(retried.observation_only)
        self.assertEqual(retried.prepared, action.prepared)
        self.assertEqual(len(retried.renewals), 1)
        # The canonical journal still contains the original exact RPC evidence.
        self.assertEqual(
            len([e for e in f.journal.events(f.root) if e["kind"] == "broker_rpc_started"]), 1
        )

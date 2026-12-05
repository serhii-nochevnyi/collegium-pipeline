"""Real durable checkpoint and original readback for the separate probe close."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_target_state

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import target_probe_client, target_state
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_profile import publication_policy
from collegium_pipeline.recovery import restore_checkpoint
from collegium_pipeline.store import Journal
from collegium_pipeline.transport import RemoteError


class TargetProbeClientTests(unittest.TestCase):
    def setUp(self):
        self.s = test_target_state.TargetStateTests()
        self.s.setUp()
        self.addCleanup(self.s.doCleanups)
        self.native = self.s.probe()
        self.release = self.s.release()
        self.engine, self.root, self.key = self.s.engine, self.s.root, self.s.f.rpc.key
        target_state.adopt(self.engine, self.root, self.release)
        doc = self.engine.load(self.root)
        self.policy = {
            "schema_version": "epic-target-probe-policy/v1",
            "target_policy_digest": contract.identity(self.s.f.policy),
            "probe": copy.deepcopy(doc["ci_probe"]["pr"]),
            "creation_digest": contract.identity(doc["ci_probe"]["core"]),
            "required_checks": [{"name": "quality", "app_slug": "github-actions"}],
        }
        doc.update(state="closing_integration_probe", paused=False)
        publication = publication_policy(
            self.engine.config, self.root, doc, journal=self.s.journal, control_key=self.key
        )
        doc["final_pr"] = {
            "head": self.release["sha"],
            "target_head": self.release["observed_target"],
            "pr": {"number": 99, "node_id": "PR_final"},
            "ci": {"state": "green", "head": self.release["sha"]},
            "policy_digest": contract.identity(publication),
        }
        self.engine.save(self.root, doc)
        self.closed = {}
        self.writes = []
        self.lose_reply = False
        parent = self

        class Transport:
            def __init__(self, *args, **kwargs):
                pass

            def scope(self):
                return {"scope": "separate original helper"}

            def request(self, method, path, payload):
                if method == "GET":
                    return {"observed": bool(parent.closed), **parent.closed}, {}
                parent.assertEqual(method, "PROBE_CLOSE")
                parent.writes.append(payload)
                parent.closed.update(
                    sha=parent.release["sha"],
                    ref=parent.engine.config["base_branch"],
                    state="closed",
                    pr=parent.policy["probe"],
                )
                if parent.lose_reply:
                    raise RemoteError("Accepted close ACK lost", unknown_outcome=True)
                return copy.deepcopy(parent.closed), {}

        self.patch = patch.object(target_probe_client, "ScriptTransport", Transport)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def prepare(self):
        return target_probe_client.Actions.prepare(
            self.engine, self.root, self.policy, self.s.f.identity, self.key, clock=lambda: 200
        )

    def test_durable_close_and_repeat_retain_one_original_action(self):
        before = copy.deepcopy(self.engine.load(self.root))
        action = self.prepare()
        result = action.perform()
        self.assertEqual(result["state"], "closed")
        self.assertEqual(self.prepare().perform(), result)
        self.assertEqual(self.engine.load(self.root), before)
        self.assertEqual(len(self.writes), 1)
        witness = [
            e for e in self.s.journal.events(self.root) if e["kind"] == "epic_target_probe_prepared"
        ]
        self.assertEqual(len(witness), 1)
        value = self.s.writer.checkpoints.get()[1]
        self.s.f.f.registry.validate_checkpoint(self.s.journal, value, control_key=self.key)

    def test_missing_or_noop_durability_cannot_dispatch_and_positive_retry_keeps_core(self):
        action = self.prepare()
        core = copy.deepcopy(action.prepared["core"])
        for hook in (None, lambda operation: None):
            self.s.journal.before_effect = hook
            with self.assertRaises(PolicyError):
                self.prepare().perform()
            self.assertEqual(self.writes, [])
        self.s.journal.before_effect = self.s.writer.save
        retried = self.prepare()
        self.assertFalse(retried.observation_only)
        self.assertEqual(retried.prepared["core"], core)
        retried.perform()
        self.assertEqual(len(self.writes), 1)

    def accepted_publication(self, engine, root, policy):
        # Isolate receipt replay from the separately tested full final-PR reader.
        doc = engine.load(root)
        self.assertEqual(doc["ci_probe"]["state"], "closed")
        doc["state"] = "ready_for_acceptance"
        return engine.save(root, doc)

    def test_native_sync_recovers_close_done_before_root_state_save_without_another_effect(self):
        self.prepare().perform()
        self.assertEqual(self.engine.load(self.root)["ci_probe"]["state"], "open")
        with (
            patch.object(self.native, "_proof", return_value={}),
            patch(
                "collegium_pipeline.epic_final_pr.publish", side_effect=self.accepted_publication
            ) as publish,
        ):
            value = self.native.synchronize(self.engine)
            repeated = self.native.synchronize(self.engine)
        publish.assert_called_once()
        self.assertEqual(value["state"], "ready_for_acceptance")
        self.assertEqual(value["ci_probe"]["state"], "closed")
        self.assertEqual(repeated, value)
        self.assertEqual(len(self.writes), 1)

    def test_accepted_close_ack_recovery_checkpoints_current_target_hold_never_cached_ready(self):
        import base64
        import sqlite3
        from contextlib import closing

        self.lose_reply = True
        with self.assertRaises(RemoteError):
            self.prepare().perform()
        self.s.refs[self.s.f.policy["final_branch"]] = "d" * 40
        result = target_probe_client.synchronize(self.engine, self.root)
        self.assertEqual(result["state"], "waiting_final_target_refresh")
        self.assertTrue(result["paused"])
        self.assertEqual(result["ci_probe"]["state"], "closed")
        self.assertEqual(result["finalization_hold"]["observed_target"], "d" * 40)
        value = self.s.writer.checkpoints.get()[1]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "snapshot.sqlite3"
            path.write_bytes(base64.b64decode(value["journal"]))
            with closing(sqlite3.connect(path)) as db:
                stored = json.loads(
                    db.execute(
                        "SELECT document FROM epics WHERE run_id=?", (self.root,)
                    ).fetchone()[0]
                )
            self.assertEqual(stored["state"], "waiting_final_target_refresh")
            self.assertEqual(stored["ci_probe"]["state"], "closed")
        self.assertEqual(len(self.writes), 1)

    def test_close_replay_preserves_a_later_cancelled_root(self):
        self.prepare().perform()
        doc = self.engine.load(self.root)
        doc.update(paused=True, state="cancelled")
        self.engine.save(self.root, doc)
        value = target_probe_client.synchronize(self.engine, self.root)
        self.assertEqual(value["state"], "cancelled")
        self.assertTrue(value["paused"])
        self.assertEqual(value["ci_probe"]["state"], "closed")
        self.assertEqual(len(self.writes), 1)

    def test_external_closed_probe_cannot_invent_a_pipeline_close_receipt(self):
        action = self.prepare()
        self.closed.update(
            sha=self.release["sha"],
            ref=self.engine.config["base_branch"],
            state="closed",
            pr=self.policy["probe"],
        )
        with self.assertRaisesRegex(PolicyError, "no potentially started"):
            action.perform()
        self.assertEqual(self.writes, [])
        self.assertFalse(
            any(
                e["kind"] == "broker_done" and e["data"]["key"] == action.descriptor()["key"]
                for e in self.s.journal.events(self.root)
            )
        )

    def test_stop_after_durable_save_blocks_a_prepared_close_before_rpc(self):
        action = self.prepare()

        def stop_after_save(operation):
            self.s.writer.save(operation)
            doc = self.engine.load(self.root)
            doc.update(paused=True, state="cancelled")
            self.engine.save(self.root, doc)

        self.s.journal.before_effect = stop_after_save
        with self.assertRaisesRegex(PolicyError, "eligibility changed"):
            action.perform()
        self.assertTrue(self.s.journal.effect_not_started(action.descriptor()))
        self.assertEqual(self.writes, [])
        with self.assertRaisesRegex(PolicyError, "active finalization"):
            self.prepare()

    def test_only_verified_pinned_refusal_allows_same_close_intent_retry(self):
        from types import SimpleNamespace

        from collegium_pipeline.native_broker import MARKER, encode_request

        action = self.prepare()
        tr = action.transport
        tr.binding = {"automation_id": "aut_" + "e" * 32}
        tr.path = "/api/automations/" + tr.binding["automation_id"]
        files = {"entry.py": "reviewed exact close helper"}
        tr.approved_files_digest = contract.identity(files)
        code = {"current": {"files": files}}
        native, response, rpc_calls = {}, {}, []
        original = tr.request
        refusing = True

        def rpc(method, path, payload):
            if method == "GET" or not refusing:
                return original(method, path, payload)
            request = {"method": method, "path": path, "payload": payload}
            key = contract.identity(request)
            rpc_calls.append(key)
            self.s.journal.record(self.root, "broker_rpc_intent", {"key": key})
            self.s.journal.record(
                self.root,
                "broker_rpc_started",
                {"key": key, "remote_run": "run_refused", "mutation": True},
            )
            native.update(
                id="run_refused",
                automation_id=tr.binding["automation_id"],
                status="succeeded",
                output_cut=False,
                code_ref="v1",
                item={
                    "event": {
                        "data": encode_request(
                            request,
                            compress=action.transport_config.get("broker_compress_requests", False),
                        )
                    }
                },
            )
            response.update(
                request_digest=key,
                status=400,
                body={"code": "broker_pre_effect_refused", "effect_not_started": True},
            )
            raise RemoteError("Pinned typed helper pre-effect refusal", status=400)

        def helper(method, path):
            self.assertEqual(method, "GET")
            if "/runs/" in path:
                return {**native, "output_tail": MARKER + json.dumps(response)}, {}
            return code, {}

        tr.request, tr.http = rpc, SimpleNamespace(request=helper)
        with patch.object(target_probe_client, "ScriptTransport", return_value=tr):
            with self.assertRaises(RemoteError):
                action.perform()
            code["current"]["files"] = {"entry.py": "wrong historical code"}
            self.assertTrue(self.prepare().observation_only)
            self.assertFalse(self.s.journal.effect_not_started(action.descriptor()))
            code["current"]["files"] = files
            retry = self.prepare()
            self.assertFalse(retry.observation_only)
            self.assertEqual(retry.prepared["core"], action.prepared["core"])
            renewed = {
                "method": retry.METHOD,
                "path": retry.path,
                "payload": retry.payload("write"),
            }
            self.assertNotEqual(contract.identity(renewed), rpc_calls[0])
            self.assertGreater(
                retry.write_authority["body"]["issued_at"],
                action.write_authority["body"]["issued_at"],
            )
            self.assertTrue(self.s.journal.effect_not_started(action.descriptor()))
            refusing = False
            self.assertEqual(retry.perform()["state"], "closed")
        self.assertEqual(len(rpc_calls), 1)
        self.assertEqual(len(self.writes), 1)

    def test_signed_cold_restore_observes_lost_close_ack_without_another_effect(self):
        self.lose_reply = True
        action = self.prepare()
        with self.assertRaises(RemoteError):
            action.perform()
        checkpoint = self.s.writer.checkpoints.get()
        self.assertTrue(self.prepare().observation_only)
        http = self.s.f.http
        http.run.update(status="failed")
        http.run["attempts"][0]["status"] = "failed"
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            result = restore_checkpoint(
                self.engine.config,
                state,
                self.s.writer.checkpoints,
                http,
                Mock(),
                checkpoint_data=checkpoint,
                profiles=self.s.f.f.registry,
            )
            self.assertEqual(result["external_mutations"], 0)
            repeated = restore_checkpoint(
                self.engine.config,
                state,
                self.s.writer.checkpoints,
                http,
                Mock(),
                checkpoint_data=checkpoint,
                profiles=self.s.f.f.registry,
            )
            self.assertTrue(repeated["already_imported"])
            restored = Journal(state / "journal.sqlite3")
            try:
                recovered = target_probe_client.Actions(
                    self.engine.config, restored, http, self.root, self.key
                )
                self.assertEqual(recovered.perform(), self.closed)
                witnesses = [
                    e
                    for e in restored.events(self.root)
                    if e["kind"] == "epic_target_probe_prepared"
                ]
                self.assertEqual(len(witnesses), 1)
                snapshot = json.loads(
                    restored.connection.execute(
                        "SELECT document FROM epics WHERE run_id=?", (self.root,)
                    ).fetchone()[0]
                )
                self.assertEqual(
                    snapshot["epic_publication"], self.engine.load(self.root)["epic_publication"]
                )
            finally:
                restored.close()
        self.assertEqual(len(self.writes), 1)

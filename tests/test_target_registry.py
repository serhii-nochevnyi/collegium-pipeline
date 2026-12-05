"""Trusted sidecar joins original target revision, combined-only resume and close."""

import contextlib
import copy
import io
import json
import unittest
from unittest.mock import Mock, patch

import test_target_probe_client
import test_target_state
import test_template_catalog

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import target_client, target_revision
from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_cloud import dispatch
from collegium_pipeline.operator import event_for
from collegium_pipeline.target_registry import Registry


def registry_for(f, engine, root):
    doc = engine.load(root)
    return Registry(
        {
            "schema_version": "epic-target-registry/v1",
            "entries": [
                {
                    "policy": f.policy,
                    "binding": f.binding,
                    "probe_policy": {
                        "schema_version": "epic-target-probe-policy/v1",
                        "target_policy_digest": contract.identity(f.policy),
                        "probe": doc["ci_probe"]["pr"],
                        "creation_digest": contract.identity(doc["ci_probe"]["core"]),
                        "required_checks": [{"name": "quality", "app_slug": "github-actions"}],
                    },
                }
            ],
        }
    )


class TargetRegistryTests(unittest.TestCase):
    def test_preview_actual_target_then_refresh_same_root_without_replaying_children(self):
        s = test_target_state.TargetStateTests()
        s.setUp()
        self.addCleanup(s.doCleanups)
        s.probe()
        engine, root, f = s.engine, s.root, s.f
        registry = registry_for(f, engine, root)
        before = copy.deepcopy(engine.load(root))
        s.refs[engine.config["base_branch"]] = before["integration_head"]
        s.refs[f.policy["final_branch"]] = "c" * 40
        preview = registry.preview(engine, root)
        event = preview["event"]
        self.assertEqual(event["target_head"], "c" * 40)
        self.assertNotEqual(event["hold_digest"], contract.identity(before["finalization_hold"]))
        f.http.run["item"]["event"]["data"] = event
        physical, writes = {}, []

        def request(method, path, payload):
            if method == "GET":
                return {"observed": bool(physical), **physical}, {}
            core = target_revision.verified(payload["proof"], f.policy, f.rpc.key)["body"]["core"]
            writes.append(core)
            physical.update(
                sha=target_revision.commit_identity(core, f.policy, f.rpc.key, tree="5" * 40),
                ref=f.policy["integration_branch"],
                receipt=target_revision.receipt(core, f.policy, f.rpc.key, tree="5" * 40),
                already_observed=True,
                observed_target=core["target_head"],
                target_current=True,
            )
            s.refs[engine.config["base_branch"]] = physical["sha"]
            return physical, {}

        transport = Mock()
        transport.request.side_effect = request
        with patch.object(target_client, "ScriptTransport", return_value=transport):
            result = registry.refresh(engine, root, event)
            repeated = registry.refresh(engine, root, event)
        self.assertEqual(result["state"], "waiting_integration_revalidation")
        self.assertFalse(result["paused"])
        self.assertEqual(repeated, result)
        self.assertEqual(result["base"], event["target_head"])
        self.assertEqual(result["integration_head"], physical["sha"])
        for field in ("epic_publication", "nodes", "tokens", "integration_attempt"):
            self.assertEqual(result[field], before[field])
        self.assertEqual(len(writes), 1)
        self.assertEqual(config_digest(engine.config), f.policy["config_digest"])
        with self.assertRaisesRegex(PolicyError, "without an existing"):
            registry.preview(engine, root)

    def test_stale_preview_updates_hold_without_intent_and_cold_restores_for_a_fresh_preview(self):
        import tempfile
        from pathlib import Path

        from collegium_pipeline.recovery import restore_checkpoint

        s = test_target_state.TargetStateTests()
        s.setUp()
        self.addCleanup(s.doCleanups)
        s.probe()
        engine, root, f = s.engine, s.root, s.f
        registry = registry_for(f, engine, root)
        s.refs[engine.config["base_branch"]] = engine.load(root)["integration_head"]
        preview = registry.preview(engine, root)
        event = preview["event"]
        f.http.run["item"]["event"]["data"] = event
        s.refs[f.policy["final_branch"]] = "c" * 40
        with patch.object(
            target_client.Actions,
            "prepare",
            side_effect=AssertionError("No target intent may start"),
        ):
            held = registry.refresh(engine, root, event)
        self.assertEqual(held["state"], "waiting_final_target_refresh")
        self.assertEqual(held["finalization_hold"]["observed_target"], "c" * 40)
        self.assertFalse(any(e["kind"] == "epic_target_prepared" for e in s.journal.events(root)))
        checkpoint = s.writer.checkpoints.get()
        f.f.registry.validate_checkpoint(
            s.journal, checkpoint[1], origin_event=event, control_key=f.rpc.key
        )
        f.http.run["status"] = "failed"
        f.http.run["attempts"][0]["status"] = "failed"
        with tempfile.TemporaryDirectory() as folder:
            result = restore_checkpoint(
                engine.config,
                Path(folder),
                s.writer.checkpoints,
                f.http,
                Mock(),
                checkpoint_data=checkpoint,
                profiles=f.f.registry,
            )
            self.assertEqual(result["external_mutations"], 0)
        fresh = registry.preview(engine, root)
        self.assertNotEqual(fresh["event"]["hold_digest"], event["hold_digest"])
        self.assertEqual(fresh["event"]["target_head"], "c" * 40)

    def test_adopted_native_probe_uses_its_separate_close_capability(self):
        c = test_target_probe_client.TargetProbeClientTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        c.engine.target_registry = registry_for(c.s.f, c.engine, c.root)
        c.native.transport = Mock()
        c.native.transport.request.side_effect = AssertionError("Cannot reuse old namespace writer")
        with patch("collegium_pipeline.epic_final_pr.publish", side_effect=c.accepted_publication):
            result = c.native.probe(c.engine, close=True)
        self.assertEqual(result["state"], "closed")
        self.assertEqual(c.engine.load(c.root)["state"], "ready_for_acceptance")
        self.assertEqual(len(c.writes), 1)
        c.native.transport.request.assert_not_called()

    def test_operator_only_forwards_exact_preview_for_same_template_root(self):
        root = "12345678-1234-4234-8234-123456789012"
        preview = event_for("preview-final-target", "epic", root=root, profile="epic-template")
        event = {
            **preview,
            "operation": "refresh-final-target",
            "hold_digest": "a" * 64,
            "source_head": "b" * 40,
            "target_head": "c" * 40,
        }
        accepted = event_for(
            "refresh-final-target",
            "epic",
            root=root,
            profile="epic-template",
            payload={"status": "succeeded", "result": {"event": event}},
        )
        self.assertEqual(accepted, event)
        with self.assertRaises(PolicyError):
            event_for(
                "refresh-final-target",
                "epic",
                root=root,
                profile="epic-template",
                payload={**event, "binding": {"automation_id": "another"}},
            )
        with self.assertRaises(PolicyError):
            event_for(
                "refresh-final-target",
                "epic",
                root="another",
                profile="epic-template",
                payload=event,
            )

    def test_cloud_refresh_uses_exact_admitted_engine_and_drives_once(self):
        f = test_template_catalog.TemplateCatalogTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        first = f.call("prepare")
        root = first["run_id"]
        event = {
            "action": "epic",
            "operation": "refresh-final-target",
            "profile": "epic-template",
            "run_id": root,
            "hold_digest": "a" * 64,
            "source_head": "b" * 40,
            "target_head": "c" * 40,
        }
        f.f.gateway.event = event
        registry = Mock()
        registry.refresh.side_effect = lambda engine, run, supplied: {
            "run_id": run,
            **engine.load(run),
        }
        control = Mock()
        control.exchange.return_value = None
        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch("collegium_pipeline.control_plane.channel", return_value=control),
            patch(
                "collegium_pipeline.epic_drive.drive",
                side_effect=lambda engine, run, **kw: {"run_id": run, **engine.load(run)},
            ) as drive,
        ):
            code = dispatch(
                event,
                f.state,
                f.parent,
                f.env,
                f.f.gateway,
                f.hooks,
                profiles=f.profiles,
                template_catalog=f.catalog,
                target_registry=registry,
                state_config_path=f.state / "control.json",
            )
        self.assertEqual(code, 0)
        self.assertEqual(drive.call_count, 1)
        control.scope.assert_called_once()
        control.exchange.assert_called_once()
        self.assertIs(drive.call_args.kwargs["control"], control)
        engine = drive.call_args.args[0]
        self.assertIs(engine.target_registry, registry)
        self.assertEqual(engine.config, f.template.profile(root, execution=True))
        registry.refresh.assert_called_once_with(engine, root, event)
        self.assertEqual(f.f.posts, [])

    def test_cloud_refresh_missing_control_refuses_before_target_witness_or_git(self):
        f = test_template_catalog.TemplateCatalogTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        first = f.call("prepare")
        root = first["run_id"]
        event = {
            "action": "epic",
            "operation": "refresh-final-target",
            "profile": "epic-template",
            "run_id": root,
            "hold_digest": "a" * 64,
            "source_head": "b" * 40,
            "target_head": "c" * 40,
        }
        f.f.gateway.event = event
        registry = Mock()
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(PolicyError, "installed control binding"):
                dispatch(
                    event,
                    f.state,
                    f.parent,
                    f.env,
                    f.f.gateway,
                    f.hooks,
                    profiles=f.profiles,
                    template_catalog=f.catalog,
                    target_registry=registry,
                    state_config_path=f.state / "missing-control.json",
                )
        registry.refresh.assert_not_called()
        self.assertEqual(f.f.posts, [])

    def test_pinned_late_refusal_holds_for_new_policy_without_replacing_original_intent(self):
        from types import SimpleNamespace

        from collegium_pipeline.native_broker import MARKER, encode_request
        from collegium_pipeline.transport import RemoteError

        s = test_target_state.TargetStateTests()
        s.setUp()
        self.addCleanup(s.doCleanups)
        s.probe()
        engine, root, f = s.engine, s.root, s.f
        registry = registry_for(f, engine, root)
        before = copy.deepcopy(engine.load(root))
        s.refs[engine.config["base_branch"]] = before["integration_head"]
        event = registry.preview(engine, root)["event"]
        f.http.run["item"]["event"]["data"] = event
        files = {"entry.py": "reviewed target helper"}
        tr = Mock()
        tr.binding, tr.path = f.binding, "/api/automations/" + f.binding["automation_id"]
        tr.approved_files_digest = contract.identity(files)
        response, native, calls = {}, {}, []

        def request(method, path, payload):
            if method == "GET":
                return {"observed": False}, {}
            wire = {"method": method, "path": path, "payload": payload}
            key = contract.identity(wire)
            calls.append(key)
            s.journal.record(root, "broker_rpc_intent", {"key": key})
            s.journal.record(
                root,
                "broker_rpc_started",
                {"key": key, "remote_run": "run_refused", "mutation": True},
            )
            native.update(
                id="run_refused",
                automation_id=f.binding["automation_id"],
                status="succeeded",
                output_cut=False,
                code_ref="v1",
                item={
                    "event": {
                        "data": encode_request(
                            wire, compress=engine.config.get("broker_compress_requests", False)
                        )
                    }
                },
            )
            response.update(
                request_digest=key,
                status=400,
                body={"code": "broker_pre_effect_refused", "effect_not_started": True},
            )
            s.refs[f.policy["final_branch"]] = "c" * 40
            raise RemoteError("Proven target drift refusal before effect", status=400)

        def helper(method, path):
            self.assertEqual(method, "GET")
            if "/runs/" in path:
                return {**native, "output_tail": MARKER + json.dumps(response)}, {}
            return {"current": {"files": files}}, {}

        tr.request.side_effect = request
        tr.http = SimpleNamespace(request=helper)
        with patch.object(target_client, "ScriptTransport", return_value=tr):
            held = registry.refresh(engine, root, event)
            checkpoint = s.writer.checkpoints.get()
            f.f.registry.validate_checkpoint(
                s.journal, checkpoint[1], origin_event=event, control_key=f.rpc.key
            )
        self.assertEqual(held["state"], "waiting_final_target_refresh")
        self.assertEqual(held["finalization_hold"]["required_action"], "review_new_target_policy")
        self.assertEqual(held["finalization_hold"]["observed_target"], "c" * 40)
        self.assertEqual(s.refs[engine.config["base_branch"]], before["integration_head"])
        self.assertNotIn("target_revision", held)
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            sum(e["kind"] == "epic_target_prepared" for e in s.journal.events(root)), 1
        )

    def test_control_drain_before_refresh_records_stop_without_target_write(self):
        from collegium_pipeline.recovery import Checkpoints
        from collegium_pipeline.store import Journal

        f = test_template_catalog.TemplateCatalogTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        root = f.call("prepare")["run_id"]
        event = {
            "action": "epic",
            "operation": "refresh-final-target",
            "profile": "epic-template",
            "run_id": root,
            "hold_digest": "a" * 64,
            "source_head": "b" * 40,
            "target_head": "c" * 40,
        }
        f.f.gateway.event = event
        registry, control = Mock(), Mock()
        control.exchange.return_value = "drain"
        control.binding = {
            "owner": f.f.gateway.identity["automation_id"],
            "automation_id": "aut_control",
            "files_digest": "d" * 64,
        }
        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch("collegium_pipeline.control_plane.channel", return_value=control),
            patch(
                "collegium_pipeline.epic_drive.drive",
                side_effect=lambda engine, run, **kw: {"run_id": run, **engine.load(run)},
            ),
        ):
            code = dispatch(
                event,
                f.state,
                f.parent,
                f.env,
                f.f.gateway,
                f.hooks,
                profiles=f.profiles,
                template_catalog=f.catalog,
                target_registry=registry,
                state_config_path=f.state / "control.json",
            )
        self.assertEqual(code, 0)
        registry.refresh.assert_not_called()
        expected = f.template.profile(root, execution=True)
        store = Checkpoints(expected, f.f.gateway, f.env["PIPELINE_CONTROL_KEY"])
        checkpoint = store.get()
        with contextlib.closing(Journal(f.state / "journal.sqlite3")) as journal:
            f.profiles.validate_checkpoint(
                journal,
                checkpoint[1],
                origin_event=event,
                control_key=f.env["PIPELINE_CONTROL_KEY"],
            )
            doc = json.loads(
                journal.connection.execute(
                    "SELECT document FROM epics WHERE run_id=?", (root,)
                ).fetchone()[0]
            )
            self.assertEqual(doc["state"], "drained")
            self.assertFalse(any(e["kind"] == "epic_target_prepared" for e in journal.events(root)))
        self.assertEqual(f.f.posts, [])

    def test_prepared_unknown_target_stop_checkpoint_keeps_the_original_intent_unresolved(self):
        from collegium_pipeline.broker import broker_unstarted

        s = test_target_state.TargetStateTests()
        s.setUp()
        self.addCleanup(s.doCleanups)
        s.probe()
        action = s.f.prepare()
        descriptor = action.descriptor()
        identity = contract.identity(
            {
                "run": s.root,
                "key": descriptor["key"],
                "operation": descriptor["operation"],
                "payload": descriptor["payload"],
            }
        )
        s.journal.record(
            s.root,
            "broker_intent",
            {"key": descriptor["key"], "identity": identity, "operation": descriptor["operation"]},
        )
        s.journal.checkpoint(descriptor)  # Durable potentially-started effect, no claim of absence.
        event = s.f.http.run["item"]["event"]["data"]
        s.journal.record(
            s.root,
            "epic_target_control_stop",
            {
                "event": event,
                "identity": s.f.identity,
                "mode": "cancel",
                "control": {
                    "owner": s.f.policy["owner"],
                    "automation_id": "aut_control",
                    "files_digest": "d" * 64,
                },
            },
        )
        s.journal.record(s.root, "manual_shutdown", {"mode": "cancel", "scope_root": s.root})
        doc = s.engine.load(s.root)
        doc.update(
            paused=True, state="cancelling", shutdown={"mode": "cancel", "external_pending": True}
        )
        s.engine.save(s.root, doc)
        s.journal.checkpoint({"kind": "tick", "run_id": s.root})
        checkpoint = s.writer.checkpoints.get()
        s.f.f.registry.validate_checkpoint(
            s.journal, checkpoint[1], origin_event=event, control_key=s.f.rpc.key
        )
        self.assertFalse(s.journal.effect_not_started(descriptor))
        self.assertFalse(broker_unstarted(s.journal, s.root, descriptor["key"], identity))
        self.assertFalse(
            any(
                e["kind"] == "broker_done" and e["data"]["key"] == descriptor["key"]
                for e in s.journal.events(s.root)
            )
        )
        self.assertEqual(s.engine.load(s.root)["state"], "cancelling")

    def test_cloud_rejects_root_without_literal_capability_before_control_publication(self):
        f = test_template_catalog.TemplateCatalogTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        root = f.call("prepare")["run_id"]
        s = test_target_state.TargetStateTests()
        s.setUp()
        self.addCleanup(s.doCleanups)
        s.probe()
        registry = registry_for(s.f, s.engine, s.root)
        self.assertNotEqual(root, s.root)
        event = {
            "action": "epic",
            "operation": "refresh-final-target",
            "profile": "epic-template",
            "run_id": root,
            "hold_digest": "a" * 64,
            "source_head": "b" * 40,
            "target_head": "c" * 40,
        }
        f.f.gateway.event = event
        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch("collegium_pipeline.control_plane.channel") as channel,
        ):
            with self.assertRaisesRegex(PolicyError, "No separately installed"):
                dispatch(
                    event,
                    f.state,
                    f.parent,
                    f.env,
                    f.f.gateway,
                    f.hooks,
                    profiles=f.profiles,
                    template_catalog=f.catalog,
                    target_registry=registry,
                    state_config_path=f.state / "control.json",
                )
        channel.assert_not_called()
        self.assertEqual(f.f.posts, [])

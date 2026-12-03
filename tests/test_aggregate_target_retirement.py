"""Versioned signed target/probe dispatch is read-only before original receipt validation."""

import copy
import json
import unittest
from unittest.mock import patch

import test_target_client
import test_target_probe_client
import test_target_repo_probe_client
import test_target_repo_witness

from collegium_pipeline import (
    aggregate_targets,
    target_probe_client,
    target_repo_client,
    target_repo_probe_client,
)
from collegium_pipeline.domain import PolicyError
from scripts.aggregate import broker_http
from scripts.aggregate.ledger import Denied


class TargetRetirementTests(unittest.TestCase):
    def fixture(self, kind):
        if kind == "literal":
            f = test_target_client.TargetClientTests()
            f.setUp()
            self.addCleanup(f.doCleanups)
            return f.prepare(), f.identity
        if kind == "repository":
            f = test_target_repo_witness.RepositoryWitnessTests()
            f.setUp()
            self.addCleanup(f.doCleanups)
            f.f.journal.record(f.f.root, "epic_target_prepared", f.proof)
            return target_repo_client.Actions(
                f.f.engine.config,
                f.f.journal,
                f.f.http,
                f.f.root,
                f.f.rpc.key,
                observation_only=False,
            ), f.f.identity
        if kind == "probe":
            f = test_target_probe_client.TargetProbeClientTests()
            f.setUp()
            self.addCleanup(f.doCleanups)
            f.prepare()
            f.patch.stop()
            return target_probe_client.Actions(
                f.engine.config,
                f.engine.journal,
                f.engine.http,
                f.root,
                f.key,
                observation_only=False,
            ), f.s.f.identity
        f = test_target_repo_probe_client.RepositoryProbeClientTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.prepare()
        f.transport_patch.stop()
        return target_repo_probe_client.Actions(
            f.engine.config,
            f.engine.journal,
            f.engine.http,
            f.root,
            f.key,
            observation_only=False,
        ), f.w.f.identity

    def test_four_original_witnesses_select_readonly_receipt_validation_without_new_authority(self):
        for kind in ("literal", "repository", "probe", "repository_probe"):
            with self.subTest(kind=kind):
                action, native = self.fixture(kind)
                config, journal, operation = action.config, action.journal, action.descriptor()
                wire, _ = aggregate_targets.request(
                    config, journal, operation, action, native=native, prepare=True
                )
                before = copy.deepcopy(journal.events(action.root))
                proof = {"key": operation["key"], "not_started": True, "evidence": {}}
                with patch(
                    "collegium_pipeline.integration_refusals.reconcile_requests", return_value=proof
                ) as read:
                    self.assertEqual(
                        broker_http.target_refusal(
                            config, journal, action.http, operation, action.key, None
                        ),
                        proof,
                    )
                    transport, actual_journal, actual_operation, requests = read.call_args.args
                    self.assertIs(actual_journal, journal)
                    self.assertEqual(actual_operation, operation)
                    self.assertEqual(requests, [wire])
                    self.assertEqual(transport.config, action.transport_config)
                    self.assertEqual(
                        read.call_args.kwargs,
                        {
                            "config": action.transport_config,
                            "observation_only": True,
                        },
                    )
                    read.reset_mock()
                    changed = {**operation, "key": operation["key"] + ":different"}
                    with self.assertRaises(PolicyError):
                        broker_http.target_refusal(
                            config, journal, action.http, changed, action.key, None
                        )
                    read.assert_not_called()
                    read.return_value = None
                    with self.assertRaisesRegex(Denied, "requires_authenticated_refusal"):
                        broker_http.target_refusal(
                            config, journal, action.http, operation, action.key, None
                        )
                self.assertEqual(journal.events(action.root), before)


class CombinedTargetRetirementTests(unittest.TestCase):
    def test_signed_repository_target_refusal_settles_without_a_second_effect(self):
        import epic_target_repo_entry as entry
        import test_aggregate_targets as target_fx

        from collegium_pipeline.domain import AdmissionHeld
        from collegium_pipeline.transport import RemoteError
        from scripts.aggregate import consumption, writes

        harness = target_fx.AggregateTargetGitTests()
        self.addCleanup(harness.doCleanups)
        captured = {}
        prepare = target_repo_client.Actions.prepare

        class Prepared(Exception):
            pass

        def stop_after_prepare(engine, *args, **kwargs):
            captured.update(engine=engine, action=prepare(engine, *args, **kwargs))
            raise Prepared

        # Reuse the actual SDK/localGit setup through original signed preparation;
        # stop before that success test's interruption/retry assertions.
        with patch.object(target_repo_client.Actions, "prepare", side_effect=stop_after_prepare):
            with self.assertRaises(Prepared):
                harness.test_target_and_probe_recover_original_effects_through_green_final_pr()
        engine, action = captured["engine"], captured["action"]
        journal, root = engine.journal, action.root
        context = journal.aggregate_native_controller
        flow = context.flow
        handle = entry.handle

        def refused(policy, request, *args, **kwargs):
            if request["method"] != "TARGET_REPO_REVISION":
                return handle(policy, request, *args, **kwargs)
            # Native metadata/signature checks still execute; owner loss is the
            # explicit fixture condition immediately before the real effect gate.
            with patch.object(
                entry.target_repo_authority, "authorize", side_effect=ValueError("owner lost")
            ):
                try:
                    return handle(policy, request, *args, **kwargs)
                except entry.native.PreEffectRefused:
                    return 400, {"code": "broker_pre_effect_refused", "effect_not_started": True}

        with patch.object(entry, "handle", side_effect=refused):
            for _ in range(32):
                try:
                    action.perform()
                except AdmissionHeld:
                    continue
                except RemoteError:
                    break
                else:
                    self.fail("The target must report its pinned pre-effect refusal")
            else:
                self.fail("Target admission did not finish")
        operation = action.descriptor()
        original = writes.identity(root, operation)
        submit = writes.documents(flow, root)["write-submit:" + original]
        events, effects = copy.deepcopy(journal.events(root)), len(engine.http.effects)
        journal.aggregate_native_controller = None
        result = broker_http.target_refusal(
            engine.config, journal, engine.http, operation, engine.control_key, engine.artifacts
        )
        self.assertTrue(result["not_started"])
        self.assertEqual(journal.events(root), events)
        self.assertEqual(len(engine.http.effects), effects)
        journal.aggregate_native_controller = context
        for _ in range(16):
            result = writes.flush(flow, root)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready", result)
        self.assertEqual(
            writes.retirement(journal.connection, root, original)["descriptor"], operation
        )
        with self.assertRaisesRegex(Denied, "permanently_retired"):
            context.prepare_broker(operation, target_actions=action)
        with self.assertRaisesRegex(Denied, "permanently_retired"):
            consumption.consume(
                flow.client, root, submit["request_digest"], operation, action.transport
            )
        before = journal.events(root)
        self.assertEqual(writes.flush(flow, root)["state"], "ready")
        self.assertEqual(journal.events(root), before)
        self.assertEqual(len(engine.http.effects), effects)
        phase = writes.documents(flow, root)["write-settle:" + original]
        _, observed = consumption._observed(flow.client, root, phase["request_digest"])
        self.assertEqual(
            observed["request"]["command"]["arguments"],
            {
                "action": writes.origin.budget_action(flow.client.policy["epoch"], root, original),
                "outcome": "absent",
            },
        )
        self.assertEqual(json.loads(observed["receipt"])["body"]["result"]["status"], "prepared")

"""Original pinned native refusal releases one write; uncertain errors stay held."""

import copy
import json
import unittest
from unittest.mock import patch

import test_aggregate_broker_write as base

from collegium_pipeline.domain import AdmissionHeld
from collegium_pipeline.native_broker import MARKER
from collegium_pipeline.transport import RemoteError
from scripts.aggregate import broker_http, consumption, settlements, state_file, writes
from scripts.aggregate.ledger import Denied


class PublicationRetirementTests(unittest.TestCase):
    fixture = base.AggregateBrokerWriteTests.fixture
    permit = base.AggregateBrokerWriteTests.permit
    setup_flow = base.AggregateBrokerWriteTests.setup_flow
    setup_broker = base.AggregateBrokerWriteTests.setup_broker
    action = base.AggregateBrokerWriteTests.action

    def scenario(self, *, typed=True):
        f, journal, root, flow, posts, native, broker, context = self.setup_broker()
        context.key, context.artifacts = "fixture-control-key", f.source_folder / "state/artifacts"
        original = f.http.request.side_effect

        def request(method, path, payload=None, **kwargs):
            if method == "GET" and path == broker.github.http.path + "/code?version=1":
                return copy.deepcopy(native.code), {}
            value, headers = original(method, path, payload, **kwargs)
            if method == "GET" and path.startswith(broker.github.http.path + "/runs/"):
                remote = path.rsplit("/", 1)[1]
                wire = native.requests[remote]
                if wire["method"] != "GET":
                    result = json.loads(value["output_tail"][len(MARKER) :])
                    result.update(
                        status=400,
                        body={"code": "broker_pre_effect_refused", "effect_not_started": True}
                        if typed
                        else {"code": "broker_scope_refused"},
                    )
                    value["output_tail"] = MARKER + json.dumps(result)
                    native.visible = False
            return value, headers

        f.http.request.side_effect = request
        for _ in range(16):
            try:
                self.action(broker, root, native)
            except AdmissionHeld:
                continue
            except RemoteError:
                break
            else:
                self.fail("The original write must report refusal")
        operation = [
            e["data"]["operation"]
            for e in journal.events(root)
            if e["kind"] == "effect_attempt" and e["data"]["operation"].get("kind") == "broker"
        ][-1]
        return f, journal, root, flow, posts, native, broker, context, operation

    def test_refused_publication_is_readonly_recovered_retired_once_and_closed(self):
        f, journal, root, flow, posts, native, broker, context, operation = self.scenario()
        before = copy.deepcopy(journal.events(root))
        submissions, effects = len(posts), native.mutations
        # This reader does not need the mutable Controller or fresh admission.
        journal.aggregate_native_controller = None
        for _ in range(2):
            result = broker_http.publication_refusal(
                context.config, journal, f.http, operation, context.key, context.artifacts
            )
            self.assertTrue(result["not_started"])
        self.assertEqual(journal.events(root), before)
        self.assertEqual((len(posts), native.mutations), (submissions, effects))
        journal.aggregate_native_controller = context
        original = writes.identity(root, operation)
        submit = writes.documents(flow, root)["write-submit:" + original]
        for _ in range(16):
            result = writes.flush(flow, root)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready", result)
        retirement = writes.retirement(journal.connection, root, original)
        self.assertEqual(retirement["descriptor"], operation)
        source = {
            **{k: flow.client.writer[k] for k in ("project_id", "automation_id")},
            "approved_digest": context.source_pin["approved_digest"],
            "write_abandonment_guard": {
                "schema_version": "aggregate-write-retirement/v1",
                "approved_digest": context.source_pin["approved_digest"],
            },
        }
        before = [
            e["sequence"]
            for e in journal.events(root)
            if e["kind"] == "aggregate_write_settlement_ready"
        ][-1]
        proof = settlements.checked(
            journal.connection,
            flow._command(
                "settle_write",
                action=writes.origin.budget_action(flow.client.policy["epoch"], root, original),
                outcome="absent",
            ),
            root,
            before,
            source,
            f.http,
        )
        self.assertEqual(proof["kind"], "source_write_permanent_absence")
        before = journal.events(root)
        self.assertEqual(writes.flush(flow, root)["state"], "ready")
        self.assertEqual(journal.events(root), before)
        with self.assertRaisesRegex(Denied, "permanently_retired"):
            context.prepare_broker(operation)
        with self.assertRaisesRegex(Denied, "permanently_retired"):
            consumption.consume(
                flow.client, root, submit["request_digest"], operation, broker.github.http
            )
        for _ in range(16):
            result = flow.finish_root(root, close=True)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready", result)
        _, parts = state_file._frame(f.blob)
        snapshot = json.loads(parts["checkpoint"])["body"]["snapshot"]
        action = writes.origin.budget_action(flow.client.policy["epoch"], root, original)
        self.assertEqual(
            next(row[3] for row in snapshot["authority_effects"] if row[2] == action), 4
        )
        self.assertEqual(next(row[2] for row in snapshot["authority_roots"] if row[0] == root), 1)
        self.assertEqual(native.mutations, 1)

    def test_ordinary_error_cannot_retire_or_release_the_original_write(self):
        _, journal, root, flow, posts, native, _, _, operation = self.scenario(typed=False)
        original = writes.identity(root, operation)
        before = len(posts)
        result = writes.flush(flow, root)
        self.assertEqual(result["state"], "held")
        self.assertEqual(result["reason"], "write_retirement_requires_authenticated_refusal")
        self.assertIsNone(writes.retirement(journal.connection, root, original))
        self.assertEqual(len(posts), before)
        self.assertEqual(native.mutations, 1)


class ChildPublicationRetirementTests(unittest.TestCase):
    def test_refused_child_retires_without_a_second_helper_write(self):
        import test_aggregate_namespace_child as child_fx
        import test_namespace_client as native_fx

        f = child_fx.NamespaceChildTests()
        self.addCleanup(f.doCleanups)
        f.scenario()
        handler = native_fx.broker.handle

        def refused(policy, request, *args, **kwargs):
            if request["method"] == "NS_ACTION":
                return 400, {"code": "broker_pre_effect_refused", "effect_not_started": True}
            return handler(policy, request, *args, **kwargs)

        with patch.object(native_fx.broker, "handle", side_effect=refused):
            with self.assertRaises(RemoteError):
                f.finish(lambda: f.broker.branch(f.child, f.git.seed))
        journal, root, flow = f.case.journal, f.child, f.context.flow
        operation = [
            e["data"]["operation"]
            for e in journal.events(root)
            if e["kind"] == "effect_attempt" and e["data"]["operation"].get("kind") == "broker"
        ][-1]
        original = writes.identity(root, operation)
        events, effects = copy.deepcopy(journal.events(root)), len(f.case.f.gateway.effects)
        journal.aggregate_native_controller = None
        result = broker_http.publication_refusal(
            f.engine.config,
            journal,
            f.case.f.gateway,
            operation,
            f.case.f.store.key,
            f.engine.artifacts,
        )
        self.assertTrue(result["not_started"])
        self.assertEqual(journal.events(root), events)
        journal.aggregate_native_controller = f.context
        for _ in range(16):
            result = writes.flush(flow, root)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready", result)
        self.assertEqual(
            writes.retirement(journal.connection, root, original)["descriptor"], operation
        )
        with self.assertRaisesRegex(Denied, "permanently_retired"):
            f.context.prepare_broker(operation, namespace_authority=f.authority)
        self.assertEqual(len(f.case.f.gateway.effects), effects)
        self.assertIsNone(f.client.ref(f.branch))


class FinalPublicationRetirementTests(unittest.TestCase):
    def test_refused_final_pr_retires_its_original_signed_publication(self):
        import test_aggregate_final_publication as final_fx
        import test_namespace_client as native_fx

        from collegium_pipeline.config import config_digest
        from collegium_pipeline.domain import Task
        from collegium_pipeline.epic_final_pr import publish
        from collegium_pipeline.epic_profile import publication_policy
        from collegium_pipeline.native_broker import NativeGithubApp

        f = final_fx.FinalPublicationTests()
        self.addCleanup(f.doCleanups)
        f.scenario(bootstrap=True, write_slots=6, write_capacity=16, final_publication=True)
        root, journal = f.case.root, f.case.journal
        f.settle(root)
        f.engine.github_factory = lambda run: NativeGithubApp(
            f.engine.config, f.case.f.gateway, journal, run
        )
        f.engine.http = f.case.f.gateway
        f.engine.native_identity = f.case.f.gateway.identity
        f.engine.control_key = f.case.f.store.key
        f.engine.native_actions = f.integration
        node, child, driver, child_doc = f.publish_child(0)
        merged = f.finish(lambda: f.integration.merge(node["key"]))
        f.settle(root)
        f.integration.synchronize(f.engine)
        proof = f.engine.merged(child, child_doc, merged["sha"])
        self.assertIsNotNone(proof)
        doc = f.engine.load(root)
        doc["nodes"][node["key"]].update(state="merged", merged=proof)
        doc["integration_head"] = merged["sha"]
        revision = {
            "head": merged["sha"],
            "base": f.git.seed,
            "config_digest": config_digest(f.engine.config),
            "acceptance_digest": Task(**json.loads(journal.get(root)["task"])).acceptance_digest,
        }
        # Synthetic independent quality is a fixture prerequisite, not native acceptance.
        for stage in ("validation", "review"):
            doc[stage] = {
                "verdict": "pass",
                "revision": revision,
                "session_id": "ses_combined_" + stage,
            }
        f.engine.save(root, doc)
        f.finish(lambda: f.integration.probe(f.engine))
        f.settle(root)
        policy = publication_policy(
            f.engine.config,
            root,
            f.engine.load(root),
            journal=journal,
            control_key=f.case.f.store.key,
        )
        execute = native_fx.broker.native.execute

        def refused(scope, request, **kwargs):
            if request["method"] == "POST" and request["path"].endswith("/pulls"):
                native_fx.broker.native.check_scope(scope, request)
                return 400, {"code": "broker_pre_effect_refused", "effect_not_started": True}
            return execute(scope, request, **kwargs)

        with patch.object(native_fx.broker.native, "execute", side_effect=refused):
            with self.assertRaises(RemoteError):
                f.finish(lambda: publish(f.engine, root, policy))
        operation = [
            e["data"]["operation"]
            for e in journal.events(root)
            if e["kind"] == "effect_attempt" and e["data"]["operation"].get("operation") == "pr"
        ][-1]
        events, effects = copy.deepcopy(journal.events(root)), len(f.case.f.gateway.effects)
        journal.aggregate_native_controller = None
        result = broker_http.publication_refusal(
            f.engine.config,
            journal,
            f.case.f.gateway,
            operation,
            f.case.f.store.key,
            f.engine.artifacts,
        )
        self.assertTrue(result["not_started"])
        self.assertEqual(journal.events(root), events)
        journal.aggregate_native_controller = f.context
        original = writes.identity(root, operation)
        for _ in range(16):
            result = writes.flush(f.context.flow, root)
            if result["state"] == "ready":
                break
        self.assertEqual(result["state"], "ready", result)
        self.assertEqual(
            writes.retirement(journal.connection, root, original)["descriptor"], operation
        )
        with self.assertRaisesRegex(Denied, "permanently_retired"):
            writes.guard(journal, root, original)
        self.assertEqual(len(f.case.f.gateway.effects), effects)
        # The graph-owned CI probe already targets main; only a new final PR is absent.
        self.assertEqual(len(f.prs), 2)  # Existing child and CI probe.
        self.assertFalse(
            any(pr["head"]["ref"] == operation["payload"]["head"] for pr in f.prs.values())
        )

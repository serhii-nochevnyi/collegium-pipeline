"""Real graph cache handlers/checkpoints with scoped native source; no Git/LLM calls."""

import copy
import json
import unittest
from unittest.mock import patch

import test_epic_templates as templates
import test_namespace_client as legacy
from test_aggregate_accounting import policy
from test_aggregate_bindings import binding

from collegium_pipeline.namespace_client import pending
from collegium_pipeline.recovery import Checkpoints, WriteAhead
from collegium_pipeline.transport import RemoteError
from scripts.aggregate import bindings, controller, origin
from scripts.aggregate.ledger import Denied


class NamespaceCacheTests(unittest.TestCase):
    def setUp(self):
        setup, gateway_class = templates.EpicTemplateTests.setUp, legacy.Gateway

        def parent_setup(value):
            setup(value)
            p = policy()
            project, repository = value.parent["project_id"], value.parent["repository_id"]
            p["ceilings"]["project:" + project] = copy.deepcopy(p["ceilings"]["project:A"])
            p["ceilings"]["repository:" + str(repository)] = copy.deepcopy(
                p["ceilings"]["repository:R"]
            )
            p["ceilings"]["epic:*"] = copy.deepcopy(p["ceilings"]["epic:E"])
            authority = binding(p)
            authority["authority"]["automation_id"] = getattr(
                self, "authority_automation", "aut_" + "a" * 32
            )
            value.parent["aggregate_admission"] = {
                "schema_version": "aggregate-source/v1",
                "authority_project": authority["authority"]["project_id"],
                "policy": p,
                "budgets": {
                    "epic": {
                        "tokens": {"work": 60, "validation": 20, "review": 20},
                        "maximum": {"work": 20, "validation": 20, "review": 20},
                    }
                },
            }
            if getattr(self, "delivery_budget", False):
                value.parent["aggregate_admission"]["budgets"]["delivery"] = copy.deepcopy(
                    value.parent["aggregate_admission"]["budgets"]["epic"]
                )
            value.parent["epic"]["integration_token_reserve"] = 100
            self.authority = authority

        def gateway(config, directory, store):
            value = gateway_class(config, directory, store)
            value.origin, value.headers = (
                origin.DEV,
                getattr(self, "http_headers", {"X-Api-Key": "fixture-source-only"}),
            )
            value.identity.update(
                getattr(
                    self,
                    "native_identity",
                    {"run_id": "run_" + "c" * 32, "attempt_id": "att_" + "d" * 32},
                )
            )
            row = {
                "id": value.identity["automation_id"],
                "project_id": config["project_id"],
                "status": "paused",
                "triggers": [],
                "limits": {},
                "target": {"kind": "script"},
                "running_run_id": value.identity["run_id"],
            }
            code = {
                "current": {"version": 1, "files": {"controller.py": "service graph cache source"}}
            }
            original = value.request
            owner = "/api/automations/" + value.identity["automation_id"]

            def request(method, path, payload=None):
                if path == owner:
                    return row, {}
                if path == owner + "/code":
                    return code, {}
                if path == owner + "/runs/" + value.identity["run_id"]:
                    run, headers = original(method, path, payload)
                    return {**run, "code_ref": "v1"}, headers
                return original(method, path, payload)

            value.request = request
            self.source_row, self.source_code = row, code
            return value

        self.f = legacy.NamespaceClientTests()
        self.addCleanup(self.f.doCleanups)
        with (
            patch.object(templates.EpicTemplateTests, "setUp", parent_setup),
            patch.object(legacy, "Gateway", side_effect=gateway),
        ):
            self.f.setUp()
        f = self.f
        self.journal, self.root, self.cache = f.f.f.journal, f.root, f.contexts
        write = WriteAhead(
            f.engine.config,
            self.journal,
            f.engine.artifacts.directory,
            Checkpoints(f.engine.config, f.gateway, f.store.key),
            f.gateway.identity,
            profiles=f.registry,
        )
        self.journal.before_effect = write.save
        env = {
            bindings.VARIABLE: json.dumps(self.authority),
            controller.SOURCE_VARIABLE: json.dumps(
                {
                    "schema_version": "aggregate-source-pin/v1",
                    "project_id": f.engine.config["project_id"],
                    "automation_id": f.gateway.identity["automation_id"],
                    "approved_digest": origin.binding_digest(self.source_row, self.source_code),
                    "policy_digest": self.authority["policy_digest"],
                }
            ),
        }
        self.context = controller.configure(
            f.engine.config,
            self.journal,
            env,
            f.gateway,
            f.gateway.identity,
            control_key=f.store.key,
            artifacts=f.engine.artifacts,
        )

    def test_two_role_cache_repeats_without_paid_or_repository_writes(self):
        first = self.cache.prepare()
        self.assertTrue(all(v["complete"] for v in first))
        self.assertEqual(len(self.f.gateway.effects), 4)
        self.assertEqual(self.cache.prepare(), first)
        self.assertEqual(len(self.f.gateway.effects), 4)
        self.assertEqual(pending(self.journal), [])
        events = self.journal.events(self.root)
        self.assertEqual(sum(e["kind"] == "aggregate_context_http_authorized" for e in events), 4)
        self.assertFalse(
            any(
                e["kind"]
                in {"aggregate_permit_consumed", "broker_done", "dispatch_intent", "launched"}
                for e in events
            )
        )
        root = json.loads(
            self.journal.connection.execute(
                "SELECT document FROM aggregate_admission_roots WHERE root=?", (self.root,)
            ).fetchone()[0]
        )
        self.assertIn("epic:" + self.root, root["reservation"]["domains"])

    def test_lost_accepted_part_is_observed_without_duplicate_upload(self):
        self.f.gateway.lose = True
        with self.assertRaises(RemoteError):
            self.cache.prepare_role("child")
        self.assertIsNone(self.journal.aggregate_context_scope)
        self.assertEqual(len(self.f.gateway.effects), 1)
        self.assertTrue(all(v["complete"] for v in self.cache.prepare()))
        self.assertEqual(len(self.f.gateway.effects), 4)
        self.assertEqual(pending(self.journal), [])

    def test_wrong_part_and_unscoped_request_cannot_reach_helper(self):
        operation = self.cache.descriptor("child", 0)
        proof = self.cache.proof(
            "child", "context-part", {"index": 0, "data": "eA=="}, purpose="context-write"
        )
        with self.assertRaisesRegex(Denied, "typed_scope"):
            self.cache.transport("child").request(
                "NS_CONTEXT",
                "/repos/" + self.cache.config["repository"] + "/epic-context",
                proof,
                idempotent_context=True,
            )
        with self.context.context_scope(self.cache, operation):
            self.journal.checkpoint(operation)
            with self.assertRaisesRegex(Denied, "signed_body_differ"):
                self.cache.transport("child").request(
                    "NS_CONTEXT",
                    "/repos/" + self.cache.config["repository"] + "/epic-context",
                    proof,
                    idempotent_context=True,
                )
        self.assertEqual(self.f.gateway.effects, [])
        with self.assertRaisesRegex(Denied, "exact_publication_authority"):
            self.context.prepare_broker({"kind": "broker"})

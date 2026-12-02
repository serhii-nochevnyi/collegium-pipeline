"""One helper ceiling derives exact policies from two original admitted roots."""

import copy
import hashlib
import unittest

import test_epic_templates
import test_target_authority

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import target_repo, target_repo_authority, target_revision
from collegium_pipeline.epic_integration import Actions
from collegium_pipeline.epic_templates import VALIDATION_ROOT, Template
from collegium_pipeline.native_broker import encode_request


class RepositoryTargetTests(unittest.TestCase):
    def setUp(self):
        self.f = test_epic_templates.EpicTemplateTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.key = "separate-test-control-key"
        self.legacy = self.f.template
        self.ceiling = target_repo.policy_for_config(self.legacy.profile(VALIDATION_ROOT))
        definition = copy.deepcopy(self.f.definition)
        definition["execution"]["target_policy"] = {
            "schema_version": "epic-target-grant/v1",
            "mode": "disjoint_once",
            "max_advances": 1,
            "ceiling_digest": contract.identity(self.ceiling),
            "helper_binding": {"automation_id": "aut_" + "9" * 32, "approved_digest": "9" * 64},
        }
        self.f.template = Template(self.f.parent, definition)

    def admitted(self, suffix, number):
        engine, result = self.f.admit(suffix)
        root = result["run_id"]
        doc = engine.load(root)
        base = self.f.f.base
        bootstrap = {
            "kind": "ensure",
            "expected_head": None,
            "previous_closed": None,
            "target_head": base,
        }
        doc["epic_publication"]["target_head"] = base
        doc["epic_publication"]["bootstrap"]["action"] = bootstrap
        engine.save(root, doc)
        identity = {
            "automation_id": self.ceiling["namespace"]["owner"],
            "run_id": "run_" + "a" * 32,
            "attempt_id": "att_" + "b" * 32,
        }
        action = Actions(
            engine.config,
            engine.journal,
            engine.http,
            root,
            self.key,
            identity,
            artifacts=engine.artifacts,
        )
        core = action.core(
            {"kind": "probe", "operation": "ensure", "head": base, "target_head": base}
        )
        probe = {
            "core": core,
            "pr": {"number": number, "node_id": "PR_" + str(number)},
            "sha": base,
            "ref": engine.config["base_branch"],
            "state": "open",
        }
        key = "integration:" + core["action_id"]
        fingerprint = contract.identity(
            {"run": root, "key": key, "operation": "epic_integration", "payload": core}
        )
        engine.journal.record(root, "epic_integration_prepared", {"core": core})
        engine.journal.record(
            root,
            "broker_intent",
            {"key": key, "identity": fingerprint, "operation": "epic_integration"},
        )
        engine.journal.record(
            root,
            "broker_done",
            {
                "key": key,
                "identity": fingerprint,
                "result": {k: v for k, v in probe.items() if k != "core"},
            },
        )
        doc["ci_probe"] = probe
        engine.save(root, doc)
        proof = target_repo.create(engine, root, self.ceiling, self.key)
        return engine, root, proof

    def test_two_roots_share_helper_without_literal_root_configuration(self):
        old = self.legacy.profile(VALIDATION_ROOT)
        first, root_a, proof_a = self.admitted("-repo-target-a", 101)
        second, root_b, proof_b = self.admitted("-repo-target-b", 102)
        policies = []
        for engine, root, proof in ((first, root_a, proof_a), (second, root_b, proof_b)):
            target, probe = target_repo.literal_policies(proof, self.ceiling, self.key)
            self.assertEqual(target["root_id"], root)
            self.assertEqual(target["integration_branch"], "collegium-integration/" + root)
            self.assertEqual(
                target["children"], {k: n["run_id"] for k, n in engine.load(root)["nodes"].items()}
            )
            self.assertEqual(probe["target_policy_digest"], contract.identity(target))
            self.assertEqual(
                proof["body"]["grant"]["helper_binding"]["automation_id"], "aut_" + "9" * 32
            )
            policies.append(target)
        self.assertNotEqual(policies[0]["root_id"], policies[1]["root_id"])
        self.assertNotEqual(policies[0]["children"], policies[1]["children"])
        self.assertEqual(self.legacy.profile(VALIDATION_ROOT), old)
        self.assertEqual(self.f.f.http.created, 0)
        self.assertNotIn("target_policy", old["epic_execution"])

    def test_probe_substitution_is_rejected_even_with_an_authentic_outer_signature(self):
        _, _, first = self.admitted("-repo-target-a", 101)
        _, _, second = self.admitted("-repo-target-b", 102)
        body = copy.deepcopy(second["body"])
        body["probe"] = first["body"]["probe"]
        with self.assertRaisesRegex(ValueError, "another original root"):
            target_repo.literal_policies(contract.signed(body, self.key), self.ceiling, self.key)
        unsigned = copy.deepcopy(second)
        unsigned["body"]["probe"]["pr"]["number"] = 101
        with self.assertRaisesRegex(ValueError, "authenticated admission"):
            target_repo.literal_policies(unsigned, self.ceiling, self.key)

    def test_grant_cannot_expand_count_or_borrow_an_original_role(self):
        _, _, proof = self.admitted("-repo-target", 101)
        grant = proof["body"]["grant"]
        for count in (2, True):
            with self.subTest(count=count), self.assertRaises(ValueError):
                target_repo.grant_checked({**grant, "max_advances": count}, self.ceiling)
        with self.assertRaisesRegex(ValueError, "borrow an original role"):
            target_repo.grant_checked(
                {**grant, "helper_binding": self.ceiling["original_roles"]["native_broker"]},
                self.ceiling,
            )

    def owner_case(self, purpose="write"):
        engine, root, cap = self.admitted("-repo-native-owner", 101)
        policy, _ = target_repo.literal_policies(cap, self.ceiling, self.key)
        core = {
            "schema_version": target_revision.DOMAIN,
            "policy_digest": contract.identity(policy),
            "expected_head": "3" * 40,
            "target_head": "f" * 40,
            "hold_digest": "d" * 64,
            "child_receipts_digest": contract.identity([]),
            "settlement_digest": contract.identity({}),
            "sequence": 1,
            "previous": None,
            "intent_timestamp": 1000,
        }
        http = test_target_authority.OwnerHttp(policy, core)
        identity = {
            "automation_id": policy["owner"],
            "run_id": http.run["id"],
            "attempt_id": http.run["attempts"][0]["id"],
        }
        inner = {
            "proof": target_revision.request(
                core,
                policy,
                self.key,
                purpose=purpose,
                native_identity=identity,
                issued_at=1000,
                expires_at=1900,
            ),
            "children": [],
            "settlement": {},
        }
        event = {
            "action": "epic",
            "operation": "start",
            "profile": "epic-template",
            "graph": engine.load(root)["graph"],
        }
        http.run["item"]["event"]["data"] = copy.deepcopy(event)
        wire = target_repo_authority.request(cap, inner, "target", event, self.ceiling, self.key)
        return wire, policy, http

    def test_large_admitted_graph_uses_compact_wire_and_provider_event_verification(self):
        text = "".join(hashlib.sha256(str(n).encode()).hexdigest() for n in range(5300))
        self.f.fixture.graph["epic"]["requirements"] = text
        wire, policy, http = self.owner_case()
        self.assertGreater(len(contract.encoded(http.run["item"]["event"]["data"])), 330_000)
        self.assertLess(len(contract.encoded(wire)), 20_000)
        encoded = encode_request(
            {
                "method": "TARGET_REPO_REVISION",
                "path": "/repos/owner/repo/epic-target-repo",
                "payload": wire,
            },
            compress=True,
        )
        self.assertLess(len(contract.encoded({"data": encoded})), 250_000)
        self.assertEqual(
            target_repo_authority.owner_checked(wire, self.ceiling, self.key, http), policy
        )
        self.assertNotIn("graph", wire["capability"]["body"]["context"])
        self.assertNotIn("event", wire["authorization"]["body"])

    def test_actual_ordinary_start_is_checked_without_pseudo_refresh_or_write_bypass(self):
        wire, policy, http = self.owner_case()
        self.assertEqual(
            target_repo_authority.owner_checked(wire, self.ceiling, self.key, http), policy
        )
        self.assertEqual(http.run["item"]["event"]["data"]["operation"], "start")
        # This owner-only fixture intentionally lacks settlement. The effect
        # adapter's full authorize barrier must still reject it before Git.
        with self.assertRaisesRegex(ValueError, "settled original graph"):
            target_repo_authority.authorize(wire, self.ceiling, self.key, http)
        http.owner["running_run_id"] = "run_" + "0" * 32
        with self.assertRaisesRegex(ValueError, "current exclusive owner"):
            target_repo_authority.owner_checked(wire, self.ceiling, self.key, http)

    def test_original_observer_survives_owner_end_but_changed_actual_event_does_not(self):
        wire, policy, http = self.owner_case("observe")
        http.owner["running_run_id"] = None
        http.run["status"] = "succeeded"
        http.run["attempts"][0]["status"] = "succeeded"
        self.assertEqual(
            target_repo_authority.owner_checked(wire, self.ceiling, self.key, http), policy
        )
        http.run["item"]["event"]["data"]["operation"] = "cancel"
        with self.assertRaisesRegex(ValueError, "actual person-started operation"):
            target_repo_authority.owner_checked(wire, self.ceiling, self.key, http)


if __name__ == "__main__":
    unittest.main()

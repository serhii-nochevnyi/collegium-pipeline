import base64
import copy
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import epic_namespace as namespace


class NamespaceContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "contexts"
        self.policy = {
            "schema_version": "epic-namespace-policy/v1",
            "role": "child",
            "server": "https://agentic-platform.infrateam-dev.xyz",
            "project_id": "prj_" + "1" * 32,
            "owner": "aut_" + "2" * 32,
            "repository": "owner/repo",
            "repository_id": 1,
            "integration_namespace": namespace.NAMESPACE,
            "final_branch": "main",
            "allowed_paths": ["src/", "tests/"],
            "required_checks": [{"name": "quality", "app_slug": "github-actions"}],
        }
        self.key = "context-test-key"
        self.caller = {
            "automation_id": self.policy["owner"],
            "run_id": "run_one",
            "attempt_id": "att_one",
        }
        self.cache = namespace.ContextCache(self.path, self.policy)
        self.authorize = Mock()

    def test_v2_capabilities_are_explicit_and_do_not_reuse_v1_ceiling(self):
        v1 = copy.deepcopy(self.policy)
        v2 = {
            **v1,
            "schema_version": "epic-namespace-policy/v2",
            "child_pr": {"draft": True, "mode_changes": True},
        }
        self.assertEqual(namespace.policy_checked(v2), v2)
        self.assertNotEqual(namespace.ceiling_digest(v1), namespace.ceiling_digest(v2))
        self.assertEqual(
            namespace.ceiling_digest(v2), namespace.ceiling_digest({**v2, "role": "integration"})
        )
        for capability in (None, {}, {"draft": True, "mode_changes": 1}):
            with self.assertRaises(ValueError):
                namespace.policy_checked({**v2, "child_pr": capability})
        with self.assertRaises(ValueError):
            namespace.policy_checked({**v1, "child_pr": v2["child_pr"]})

    def context(self, root=None, *, tickets=3, large=False):
        root = root or str(uuid4())

        def task(key, requirements="small accepted change"):
            return {
                "source": "text",
                "source_id": root + ":" + key,
                "repository": "owner/repo",
                "title": key,
                "requirements": requirements,
            }

        rng = random.Random(37)
        graph = {
            "schema_version": "epic/v1",
            "version": 1,
            "strategy": "integration_branch",
            "epic": task("epic"),
            "tickets": [
                {
                    "key": str(n),
                    "task": task(
                        str(n),
                        base64.b64encode(rng.randbytes(6000)).decode()
                        if large
                        else "small accepted change",
                    ),
                    "depends_on": ["0", "1"] if n == 2 else [],
                    "paths": [],
                    "resources": None,
                }
                for n in range(tickets)
            ],
        }
        graph = contract.normalized_graph(graph, self.policy["allowed_paths"])
        return {
            "schema_version": "epic-context/v1",
            "origin": {
                "schema_version": "epic-origin/v1",
                "template_digest": "a" * 64,
                "root_id": root,
            },
            "config_digest": contract.identity(root),
            "graph_digest": contract.identity(graph),
            "ceiling_digest": namespace.ceiling_digest(self.policy),
            "target_head": "b" * 40,
            "intake": {"source": "snapshot"},
            "graph": graph,
            "children": {str(n): str(uuid4()) for n in range(tickets)},
        }

    def request(self, ref, op, payload=None, *, policy=None, purpose=None):
        return namespace.signed_request(
            policy or self.policy,
            ref,
            op,
            payload,
            self.caller,
            self.key,
            purpose=purpose or ("observe" if op == "context-observe" else "context-write"),
            issued_at=100,
            expires_at=200,
        )

    def send(self, proof, *, now=110):
        value = self.cache.handle(proof, self.key, self.authorize, now=lambda: now)
        return namespace.checked_receipt(value, proof["body"], self.key)

    def upload(self, value):
        ref, parts = namespace.packed_context(value, self.policy)
        for n, data in enumerate(parts):
            self.assertFalse(
                self.send(self.request(ref, "context-part", {"index": n, "data": data}))
            )
        self.assertTrue(self.send(self.request(ref, "context-finish")))
        return ref

    def test_two_roots_survive_cache_restart_without_replacing_the_first_context(self):
        first, second = self.context(), self.context()
        ref1, ref2 = self.upload(first), self.upload(second)
        self.assertNotEqual(ref1["context_digest"], ref2["context_digest"])
        recovered = namespace.ContextCache(self.path, self.policy)
        self.assertEqual(recovered.load(ref1), first)
        _, sealed_parts = namespace.packed_context(first, self.policy)
        changed_part = bytearray(base64.b64decode(sealed_parts[0]))
        changed_part[0] ^= 1
        with self.assertRaisesRegex(ValueError, "Sealed context part"):
            self.send(
                self.request(
                    ref1,
                    "context-part",
                    {"index": 0, "data": base64.b64encode(changed_part).decode()},
                )
            )
        self.assertEqual(recovered.load(ref2), second)
        before = {p: p.stat().st_mtime_ns for p in self.path.rglob("*") if p.is_file()}
        self.assertTrue(self.send(self.request(ref1, "context-finish")))
        self.assertTrue(self.send(self.request(ref2, "context-observe"), now=1000))
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in before})
        changed = self.context(first["origin"]["root_id"])
        changed_ref, _ = namespace.packed_context(changed, self.policy)
        with self.assertRaisesRegex(ValueError, "cannot replace"):
            self.send(self.request(changed_ref, "context-observe"))
        self.assertEqual(recovered.load(ref1), first)

    def test_hundred_ticket_graph_uses_bounded_parts_and_resumes_exact_original_bytes(self):
        value = self.context(tickets=100, large=True)
        self.assertLess(len(json.dumps(value["graph"]).encode()), 1_000_000)
        ref, parts = namespace.packed_context(value, self.policy)
        self.assertGreater(len(parts), 2)
        for n in range(2):
            proof = self.request(ref, "context-part", {"index": n, "data": parts[n]})
            self.assertLess(len(json.dumps({"data": proof}).encode()), 225_000)
            self.assertFalse(self.send(proof))
        self.assertFalse(self.send(self.request(ref, "context-observe")))
        self.cache = namespace.ContextCache(self.path, self.policy)
        for n, data in enumerate(parts):
            proof = self.request(ref, "context-part", {"index": n, "data": data})
            self.assertLess(len(json.dumps({"data": proof}).encode()), 225_000)
            self.assertFalse(self.send(proof))
        self.assertTrue(self.send(self.request(ref, "context-finish")))
        self.assertEqual(self.cache.load(ref), value)
        self.assertLess(
            sum(p.stat().st_size for p in self.path.rglob("*") if p.is_file()),
            namespace.STATE_LIMIT,
        )
        self.assertFalse(list(self.path.rglob("part-*")))

    def test_role_purpose_and_current_write_authority_cannot_be_borrowed_from_readback(self):
        value = self.context()
        ref, parts = namespace.packed_context(value, self.policy)
        self.assertFalse(self.send(self.request(ref, "context-observe"), now=1000))
        self.assertFalse(self.path.exists())
        as_child = copy.deepcopy(value)
        as_child["children"]["0"] = as_child["origin"]["root_id"]
        with self.assertRaisesRegex(ValueError, "epic root"):
            namespace.packed_context(as_child, self.policy)
        self.authorize.assert_not_called()
        part = {"index": 0, "data": parts[0]}
        with self.assertRaisesRegex(ValueError, "purpose"):
            self.send(self.request(ref, "context-part", part, purpose="observe"))
        other_role = {**self.policy, "role": "integration"}
        self.assertEqual(
            namespace.ceiling_digest(other_role), namespace.ceiling_digest(self.policy)
        )
        with self.assertRaisesRegex(ValueError, "role"):
            self.send(self.request(ref, "context-part", part, policy=other_role))
        with self.assertRaisesRegex(ValueError, "expired"):
            self.send(self.request(ref, "context-part", part), now=1000)
        self.assertFalse(self.path.exists())
        valid = self.request(ref, "context-part", part)
        wrong = copy.deepcopy(valid)
        wrong["body"]["ref"]["origin"]["root_id"] = str(uuid4())
        with self.assertRaisesRegex(ValueError, "authentication"):
            self.send(wrong)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()

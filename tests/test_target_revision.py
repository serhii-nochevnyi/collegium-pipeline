"""Target revision uses actual accepted child merges and an isolated Git remote."""

import contextlib
import copy
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_epic_integration_broker as fixtures

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import epic_target_broker as broker

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import target_revision as target


class TargetRevisionTests(unittest.TestCase):
    def setUp(self):
        f = self.fixture = fixtures.IntegrationBrokerTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.branch = "collegium-integration/" + f.epic
        f.policy["integration_branch"] = f.scope["base_branch"] = f.branch
        bootstrap = f.ensure()
        head = f.apply(bootstrap)["sha"]
        self.children = []
        merges = {}
        for key in ("catalogue", "guide", "smoke"):
            child = f.child(key, head)
            dependencies = merges if key == "smoke" else {}
            head = f.apply(f.merge(key, head, dependencies))["sha"]
            merges[key] = head
            self.children.append({"key": key, "commit": head, "head": child})
        self.head = head
        self.policy = {
            "schema_version": "epic-target-policy/v1",
            "server": "https://agentic-platform.infrateam-dev.xyz",
            "project_id": "prj_" + "a" * 32,
            "owner": f.owner,
            "repository": f.policy["repository"],
            "repository_id": 123,
            "root_id": f.epic,
            "integration_branch": f.branch,
            "final_branch": "main",
            "origin_digest": "a" * 64,
            "config_digest": f.config_digest,
            "graph_digest": contract.identity(f.graph),
            "bootstrap_digest": contract.identity(bootstrap),
            "admission_target": f.seed,
            "children": f.children,
            "allowed_paths": ["tests/" + c["key"] + ".py" for c in self.children],
            "original_helpers": ["aut_" + c * 32 for c in ("b", "c", "d")],
            "original_helper_pins": {"aut_" + c * 32: "a" * 64 for c in ("b", "c", "d")},
        }
        self.target = self.advance_target()
        self.core = {
            "schema_version": target.DOMAIN,
            "policy_digest": contract.identity(self.policy),
            "expected_head": self.head,
            "target_head": self.target,
            "hold_digest": "d" * 64,
            "child_receipts_digest": contract.identity(self.children),
            "sequence": 1,
            "previous": None,
            "intent_timestamp": int(time.time()),
            "settlement_digest": "e" * 64,
        }
        self.authorize = Mock()
        self.now = int(time.time())

    def advance_target(self, path="docs/target.md", contents="New default target\n"):
        f = self.fixture
        f.git("fetch", "origin")
        f.git("checkout", "-B", "target-update", "origin/main")
        p = f.work / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(contents)
        f.git("add", ".")
        f.git("commit", "-m", "Update final target")
        f.git("push", "origin", "HEAD:refs/heads/main")
        return f.git("rev-parse", "HEAD")

    def proof(self, purpose="write"):
        return target.request(
            self.core,
            self.policy,
            self.fixture.key,
            purpose=purpose,
            native_identity={
                "automation_id": self.fixture.owner,
                "run_id": "run_" + "b" * 32,
                "attempt_id": "att_" + "c" * 32,
            },
            issued_at=self.now,
            expires_at=self.now + 600,
        )

    def apply(self, purpose="write", read=None):
        f = self.fixture
        return broker.apply(
            self.proof(purpose),
            self.policy,
            f.key,
            read or f.read,
            children=self.children,
            authorize=self.authorize,
            now=lambda: self.now,
            remote=str(f.remote),
        )

    def refs(self):
        return self.fixture.git("ls-remote", "--heads", "origin")

    def test_exact_target_merge_preserves_all_children_and_replays_without_another_commit(self):
        f = self.fixture
        before = self.refs()
        self.assertIsNone(self.apply("observe"))
        self.assertEqual(self.refs(), before)
        result = self.apply()
        self.assertTrue(result["target_current"])
        self.assertFalse(result["already_observed"])
        f.git("fetch", "origin")
        self.assertEqual(
            f.git("show", "-s", "--format=%P", result["sha"]).split(), [self.head, self.target]
        )
        self.assertEqual(f.git("ls-remote", "origin", "refs/heads/main").split()[0], self.target)
        for child in self.children:
            self.assertEqual(f.git("merge-base", "--is-ancestor", child["head"], result["sha"]), "")
        after = self.refs()
        replay = self.apply("observe")
        self.assertEqual(replay["sha"], result["sha"])
        self.assertEqual(replay["receipt"], result["receipt"])
        self.assertTrue(replay["already_observed"])
        self.assertEqual(self.refs(), after)
        self.advance_target(contents="A later target\n")
        later = self.apply("observe")
        self.assertEqual(later["receipt"], result["receipt"])
        self.assertFalse(later["target_current"])

    def test_conflicting_target_and_foreign_writer_never_change_a_ref(self):
        self.core["target_head"] = self.advance_target("tests/catalogue.py", "CONFLICT = True\n")
        before = self.refs()
        with self.assertRaises((ValueError, subprocess.CalledProcessError)):
            self.apply()
        self.assertEqual(self.refs(), before)
        self.authorize.side_effect = ValueError("An original writer has not settled")
        with self.assertRaisesRegex(ValueError, "writer"):
            self.apply()
        self.assertEqual(self.refs(), before)

    def test_complete_signed_child_history_and_matching_provider_refs_are_required(self):
        before = self.refs()
        original = copy.deepcopy(self.children)
        self.children[0]["commit"] = self.head
        self.core["child_receipts_digest"] = contract.identity(self.children)
        with self.assertRaisesRegex(ValueError, "child merge"):
            self.apply()
        self.children = original
        self.core["child_receipts_digest"] = contract.identity(self.children)

        def split(path):
            value = self.fixture.read(path)
            if path.endswith("/git/ref/heads/" + self.fixture.branch):
                value["object"]["sha"] = self.fixture.seed
            return value

        with self.assertRaises(broker.TargetOutcomeUnknown):
            self.apply(read=split)
        self.assertEqual(self.refs(), before)

    def test_request_cannot_change_policy_owner_or_expand_operation(self):
        proof = self.proof()
        self.assertEqual(target.verified(proof, self.policy, self.fixture.key), proof)
        for field, value in (("purpose", "merge-main"), ("action_id", "0" * 64)):
            changed = copy.deepcopy(proof["body"])
            changed[field] = value
            with self.assertRaises(ValueError):
                target.verified(
                    contract.signed(changed, self.fixture.key), self.policy, self.fixture.key
                )
        changed = copy.deepcopy(proof["body"])
        changed["native_identity"]["automation_id"] = "aut_" + "d" * 32
        with self.assertRaisesRegex(ValueError, "another controller"):
            target.verified(
                contract.signed(changed, self.fixture.key), self.policy, self.fixture.key
            )
        changed_policy = {**self.policy, "final_branch": "other"}
        with self.assertRaises(ValueError):
            target.verified(proof, changed_policy, self.fixture.key)
        # A copied receipt marker cannot authorize a different effect or tree.
        receipt = target.receipt(self.core, self.policy, self.fixture.key, tree="1" * 40)
        self.assertEqual(json.loads(json.dumps(receipt)), receipt)

    def test_expiry_during_last_provider_read_is_fenced_before_push(self):
        before = self.refs()
        reads = 0
        proof = self.proof()

        def slow(path):
            nonlocal reads
            value = self.fixture.read(path)
            if path.endswith("/git/ref/heads/" + self.fixture.branch):
                reads += 1
                if reads == 2:
                    self.now = proof["body"]["expires_at"] + 1
            return value

        with self.assertRaisesRegex(ValueError, "expired"):
            broker.apply(
                proof,
                self.policy,
                self.fixture.key,
                slow,
                children=self.children,
                authorize=self.authorize,
                now=lambda: self.now,
                remote=str(self.fixture.remote),
            )
        self.assertEqual(self.refs(), before)

    def test_renewed_authority_keeps_one_deterministic_commit_identity(self):
        candidates = []
        repository = broker.integration.repository

        @contextlib.contextmanager
        def capture(*args):
            with repository(*args) as git:

                def intercepted(*argv, **kwargs):
                    if argv[0] == "push":
                        candidates.append(argv[-1].split(":", 1)[0])
                        raise subprocess.TimeoutExpired("git push", 120)
                    return git(*argv, **kwargs)

                yield intercepted

        original_action = self.proof()["body"]["action_id"]
        before = self.refs()
        with patch.object(broker.integration, "repository", capture):
            for _ in range(2):
                with self.assertRaises(broker.TargetOutcomeUnknown):
                    self.apply()
                self.now += 601
        self.assertEqual(len(candidates), 2)
        self.assertEqual(candidates[0], candidates[1])
        self.assertEqual(original_action, self.proof()["body"]["action_id"])
        self.assertEqual(before, self.refs())

    def test_provider_failure_after_real_push_is_unknown_and_observes_original_effect(self):
        reads = 0

        def unavailable(path):
            nonlocal reads
            if path.endswith("/git/ref/heads/" + self.fixture.branch):
                reads += 1
                if reads == 3:
                    raise ValueError("Provider evidence unavailable after push")
            return self.fixture.read(path)

        with self.assertRaises(broker.TargetOutcomeUnknown):
            self.apply(read=unavailable)
        after = self.refs()
        result = self.apply("observe")
        self.assertTrue(result["already_observed"])
        self.assertEqual(after, self.refs())

    def test_receipt_copied_to_different_git_object_is_not_the_original_effect(self):
        result = self.apply()
        f = self.fixture
        f.git("fetch", "origin")
        tree = f.git("show", "-s", "--format=%T", result["sha"])
        message = f.git("show", "-s", "--format=%B", result["sha"])
        copied = subprocess.check_output(
            ["git", "commit-tree", tree, "-p", self.head, "-p", self.target],
            input=message + "\n",
            cwd=f.work,
            text=True,
        ).strip()
        self.assertNotEqual(copied, result["sha"])
        # A foreign fixture actor rewrites only this local bare fixture ref.
        f.git("push", "--force", "origin", copied + ":refs/heads/" + f.branch)
        before = self.refs()
        with self.assertRaisesRegex(broker.TargetOutcomeUnknown, "copied"):
            self.apply("observe")
        self.assertEqual(before, self.refs())

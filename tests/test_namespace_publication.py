"""Child publication uses actual Git commits plus a deterministic provider API."""

import copy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlparse

import test_namespace_actions
import test_namespace_client

from collegium_pipeline.broker import PRBroker
from collegium_pipeline.delivery import Delivery
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.namespace_publication import Authority
from collegium_pipeline.native_broker import NativeGithubApp
from collegium_pipeline.recovery import Checkpoints, WriteAhead, restore_checkpoint
from collegium_pipeline.transport import RemoteError


class NamespacePublicationTests(unittest.TestCase):
    def setUp(self):
        self.f = test_namespace_actions.NamespaceActionTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.engine, self.gateway, self.git = self.f.engine, self.f.gateway, self.f.git
        self.f.actions.prepare_context()
        self.f.actions.ensure(self.engine)
        self.root = self.f.root
        self.child = next(iter(self.engine.load(self.root)["nodes"].values()))["run_id"]
        self.branch = "collegium/" + self.child
        self.prs, self.posts = {}, []
        original_read = self.git.read

        def read(path):
            plain = urlparse(path).path
            if plain.startswith("/repos/owner/repo/git/trees/"):
                tree = plain.rsplit("/", 1)[1]
                out = subprocess.check_output(
                    ["git", "--git-dir", str(self.git.remote), "ls-tree", "-r", "-t", tree],
                    text=True,
                )
                rows = []
                for line in out.splitlines():
                    mode_type_sha, filename = line.split("\t", 1)
                    mode, kind, sha = mode_type_sha.split()
                    rows.append({"path": filename, "mode": mode, "type": kind, "sha": sha})
                return {"tree": rows, "truncated": False}
            if plain == "/repos/owner/repo/pulls":
                return list(self.prs.values())
            if plain.startswith("/repos/owner/repo/pulls/"):
                return self.prs[int(plain.rsplit("/", 1)[1])]
            try:
                return original_read(plain)
            except IndexError:
                if "/git/ref/heads/" in plain:
                    return None
                raise

        self.git.read = read

        def provider(method, path, payload=None):
            if method == "GET":
                value = read(path)
                return (404, {}) if value is None else (200, value)
            self.posts.append((method, path, copy.deepcopy(payload)))
            if method == "POST" and path.endswith("/git/refs"):
                self.git.git("push", "origin", payload["sha"] + ":" + payload["ref"])
                return 201, {"created": True}
            if method == "POST" and path.endswith("/pulls"):
                number = len(self.prs) + 1
                value = {
                    "number": number,
                    "node_id": "PR_" + str(number),
                    "html_url": "https://example.test/pr/" + str(number),
                    "state": "open",
                    **payload,
                    "head": {
                        "ref": payload["head"],
                        "sha": read("/repos/owner/repo/git/ref/heads/" + payload["head"])["object"][
                            "sha"
                        ],
                        "repo": {"id": 123},
                    },
                    "base": {
                        "ref": payload["base"],
                        "sha": read("/repos/owner/repo/git/ref/heads/" + payload["base"])["object"][
                            "sha"
                        ],
                        "repo": {"id": 123},
                    },
                }
                self.prs[number] = value
                return 201, value
            raise AssertionError((method, path))

        provider_patch = patch.object(
            test_namespace_client.broker.native, "http_request", side_effect=provider
        )
        provider_patch.start()
        self.addCleanup(provider_patch.stop)
        original_run = subprocess.run

        def local_clone(args, *rest, **kwargs):
            args = [str(x) for x in args]
            if (
                args[:3] == ["git", "clone", "--no-checkout"]
                and "https://github.com/owner/repo.git" in args
            ):
                args = [
                    str(self.git.remote) if a == "https://github.com/owner/repo.git" else a
                    for a in args
                ]
            return original_run(args, *rest, **kwargs)

        git_patch = patch.object(subprocess, "run", side_effect=local_clone)
        git_patch.start()
        self.addCleanup(git_patch.stop)
        self.authority = Authority(
            self.engine.config,
            self.engine.journal,
            self.gateway,
            self.engine.artifacts,
            self.child,
            self.f.f.store.key,
            self.gateway.identity,
        )
        self.client = NativeGithubApp(
            self.engine.config,
            self.gateway,
            self.engine.journal,
            self.child,
            namespace_authority=self.authority,
        )
        self.driver = Delivery(
            self.engine.config,
            self.engine.journal,
            self.client,
            self.gateway,
            self.engine.artifacts.directory,
        )
        self.client.model_base(None, self.git.seed)
        self.doc = {
            "state": "branching",
            "cycle": 0,
            "base": self.git.seed,
            "head": self.git.seed,
            "branch": self.branch,
        }
        self.driver._save(self.child, self.doc)
        self.broker = PRBroker(self.engine.config, self.engine.journal, self.client)
        self.checkpoints = Checkpoints(self.engine.config, self.gateway, self.f.f.store.key)
        self.engine.journal.before_effect = WriteAhead(
            self.engine.config,
            self.engine.journal,
            self.engine.artifacts.directory,
            self.checkpoints,
            self.gateway.identity,
            profiles=self.f.f.registry,
        ).save

    def candidate(self, *, lose=False):
        self.assertEqual(self.broker.branch(self.child, self.git.seed), self.branch)
        self.gateway.lose = lose
        path = self.engine.load(self.root)["graph"]["tickets"][0]["paths"][0]
        return self.broker.commit(self.child, self.branch, self.git.seed, {path: "value = 1\n"}, 0)

    def restore(self):
        downloaded = self.checkpoints.get()
        self.gateway.status = "failed"
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {}, clear=True):
            return restore_checkpoint(
                self.engine.config,
                Path(folder),
                self.checkpoints,
                self.gateway,
                Mock(),
                checkpoint_data=downloaded,
                profiles=self.f.f.registry,
            )

    def test_child_commit_and_pr_checkpoint_restore_never_replay_accepted_effects(self):
        with self.assertRaises(RemoteError):
            self.candidate(lose=True)
        before = list(self.gateway.effects)
        receipt = self.restore()
        head = receipt["broker"]["head"]
        self.assertEqual(self.gateway.effects, before)
        # Continue from the same authoritative local journal for the next boundary.
        self.gateway.status = "running"
        self.assertEqual(self.candidate(), head)
        self.doc.update(head=head, state="opening_pr")
        self.driver._save(self.child, self.doc)
        self.gateway.lose = True
        with self.assertRaises(RemoteError):
            self.broker.open_pr(self.child, self.branch, head, self.git.seed, "Child candidate")
        before = list(self.gateway.effects)
        receipt = self.restore()
        self.assertEqual(receipt["broker"]["number"], 1)
        self.assertEqual(len(self.prs), 1)
        self.assertEqual(self.gateway.effects, before)
        prepared = [
            e
            for e in self.engine.journal.events(self.child)
            if e["kind"] == "namespace_publication_prepared"
        ]
        self.assertEqual(len(prepared), 3)
        self.assertEqual(
            self.git.git("ls-remote", "origin", "refs/heads/main").split()[0], self.git.seed
        )

    def test_slow_child_pr_freezes_current_target_without_changing_model_base(self):
        head = self.candidate()
        self.doc.update(head=head, state="opening_pr")
        self.driver._save(self.child, self.doc)
        # The provider fixture accepts a sibling integration while A's model
        # revision remains on the seed. Full integration quality is tested elsewhere.
        sibling = self.git.work / "tests/sibling.py"
        sibling.parent.mkdir(exist_ok=True)
        sibling.write_text("value = 2\n")
        self.git.git("add", ".")
        self.git.git("commit", "-m", "accepted sibling integration fixture")
        target = self.git.git("rev-parse", "HEAD")
        self.git.git("push", "origin", target + ":refs/heads/" + self.engine.config["base_branch"])
        parent = self.engine.load(self.root)
        parent["native_head"] = target
        self.engine.save(self.root, parent)
        pr = self.broker.open_pr(self.child, self.branch, head, self.git.seed, "Slow child")
        self.assertEqual(self.prs[pr["number"]]["base"]["sha"], target)
        self.assertEqual(self.driver._load(self.child)["base"], self.git.seed)
        publication = next(
            e["data"]
            for e in self.engine.journal.events(self.child)
            if e["kind"] == "namespace_pr_target"
        )["body"]
        self.assertEqual(publication["source_base"], self.git.seed)
        self.assertEqual(publication["target_base"], target)
        intent = next(
            e
            for e in reversed(self.engine.journal.events(self.child))
            if e["kind"] == "broker_intent" and e["data"]["key"] == "pr"
        )
        prepared = next(
            e["data"]
            for e in reversed(self.engine.journal.events(self.child))
            if e["kind"] == "namespace_publication_prepared"
            and e["data"]["intent_sequence"] == intent["sequence"]
        )
        proof = self.engine.artifacts.get(prepared["artifact_digest"])["proof"]
        self.assertEqual(
            proof["body"]["payload"]["revision"],
            {
                "head": head,
                "source_base": self.git.seed,
                "base": target,
            },
        )

    def test_failed_checkpoint_cannot_dispatch_the_prepared_child_write(self):
        from collegium_pipeline.store import CheckpointError

        self.engine.journal.before_effect = Mock(
            side_effect=RuntimeError("fixture checkpoint unavailable")
        )
        with self.assertRaises(CheckpointError):
            self.broker.branch(self.child, self.git.seed)
        with self.assertRaises(PolicyError):
            self.client.mutate("branch", {"ref": "refs/heads/" + self.branch, "sha": self.git.seed})
        self.assertEqual(self.posts, [])

    def test_pending_publication_checks_its_witness_before_normal_provider_ack(self):
        with self.assertRaises(RemoteError):
            self.candidate(lose=True)
        before = list(self.gateway.effects)
        with patch.object(
            self.authority, "witness", side_effect=PolicyError("missing original witness")
        ):
            with self.assertRaisesRegex(PolicyError, "missing original witness"):
                self.candidate()
        self.assertFalse(
            any(
                e["kind"] == "broker_done" and e["data"]["key"] == "commit:0"
                for e in self.engine.journal.events(self.child)
            )
        )
        self.assertEqual(self.gateway.effects, before)
        head = self.candidate()
        self.assertEqual(len(head), 40)
        self.assertEqual(self.gateway.effects, before)

    def test_child_pre_effect_receipt_allows_a_fresh_authorized_retry(self):
        handler = test_namespace_client.broker.handle.side_effect
        aid = self.engine.config["epic_delivery"]["native_broker"]["automation_id"]

        def lose_cache(policy, request, *args, **kwargs):
            if request["method"] == "NS_ACTION" and policy["role"] == "child":
                import shutil

                shutil.rmtree(self.gateway.directory / aid / "contexts")
            return handler(policy, request, *args, **kwargs)

        test_namespace_client.broker.handle.side_effect = lose_cache
        try:
            with self.assertRaises(RemoteError):
                self.broker.branch(self.child, self.git.seed)
        finally:
            test_namespace_client.broker.handle.side_effect = handler
        descriptor, _, _ = self.authority.prepared
        receipt = self.client.observe_action(descriptor)
        self.assertTrue(receipt["not_started"])
        self.assertFalse(receipt["evidence"]["historical_code_migration"])
        self.assertEqual(self.posts, [])
        self.gateway.identity = {
            **self.gateway.identity,
            "run_id": "run_resume",
            "attempt_id": "att_resume",
        }
        self.gateway.status = "running"
        self.gateway.event = {
            "action": "epic",
            "operation": "resume",
            "profile": "epic-template",
            "run_id": self.root,
        }
        self.client.namespace_authority = Authority(
            self.engine.config,
            self.engine.journal,
            self.gateway,
            self.engine.artifacts,
            self.child,
            self.f.f.store.key,
            self.gateway.identity,
        )
        self.client.namespace_authority.contexts.prepare_role("child")
        self.engine.journal.before_effect = WriteAhead(
            self.engine.config,
            self.engine.journal,
            self.engine.artifacts.directory,
            self.checkpoints,
            self.gateway.identity,
            profiles=self.f.f.registry,
        ).save
        self.assertEqual(self.broker.branch(self.child, self.git.seed), self.branch)
        before = list(self.gateway.effects)
        self.assertEqual(self.broker.branch(self.child, self.git.seed), self.branch)
        self.assertEqual(self.gateway.effects, before)
        self.assertEqual(len(self.posts), 1)

    def test_proven_unstarted_child_cannot_claim_an_externally_created_branch(self):
        handler = test_namespace_client.broker.handle.side_effect

        def occupy_before_write(policy, request, *args, **kwargs):
            if request["method"] == "NS_ACTION" and policy["role"] == "child":
                self.git.git("push", "origin", self.git.seed + ":refs/heads/" + self.branch)
            return handler(policy, request, *args, **kwargs)

        test_namespace_client.broker.handle.side_effect = occupy_before_write
        try:
            with self.assertRaises(RemoteError):
                self.broker.branch(self.child, self.git.seed)
        finally:
            test_namespace_client.broker.handle.side_effect = handler
        with self.assertRaisesRegex(PolicyError, "unstarted child intent"):
            self.broker.branch(self.child, self.git.seed)
        self.assertTrue(
            any(
                e["kind"] == "broker_not_started" and e["data"]["key"] == "branch"
                for e in self.engine.journal.events(self.child)
            )
        )
        self.assertFalse(
            any(
                e["kind"] == "broker_done" and e["data"]["key"] == "branch"
                for e in self.engine.journal.events(self.child)
            )
        )
        self.assertEqual(self.posts, [])

    def test_matching_external_pr_without_an_intent_cannot_be_adopted(self):
        head = self.candidate()
        self.doc.update(head=head, state="opening_pr")
        self.driver._save(self.child, self.doc)
        self.prs[1] = {
            "number": 1,
            "node_id": "PR_external",
            "html_url": "https://example.test/pr/1",
            "state": "open",
            "draft": False,
            "body": "<!-- collegium-run:" + self.child + " -->",
            "head": {"ref": self.branch, "sha": head, "repo": {"id": 123}},
            "base": {
                "ref": self.engine.config["base_branch"],
                "sha": self.git.seed,
                "repo": {"id": 123},
            },
        }
        before = list(self.gateway.effects)
        with self.assertRaisesRegex(PolicyError, "absent or unstarted child intent"):
            self.broker.open_pr(self.child, self.branch, head, self.git.seed, "External PR")
        self.assertEqual(self.gateway.effects, before)
        self.assertFalse(
            any(
                e["kind"] in {"broker_intent", "broker_done"} and e["data"]["key"] == "pr"
                for e in self.engine.journal.events(self.child)
            )
        )

    def test_child_mutation_requires_explicit_authority_and_checkpoint(self):
        keyless = NativeGithubApp(self.engine.config, self.gateway, self.engine.journal, self.child)
        self.assertEqual(keyless.ref("main"), self.git.seed)
        with self.assertRaises(PolicyError):
            keyless.mutate("branch", {"ref": "refs/heads/" + self.branch, "sha": self.git.seed})
        with self.assertRaises(PolicyError):
            self.client.mutate("branch", {"ref": "refs/heads/" + self.branch, "sha": self.git.seed})
        self.assertEqual(self.posts, [])


if __name__ == "__main__":
    unittest.main()

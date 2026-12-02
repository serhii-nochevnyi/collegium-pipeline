"""Generic integration uses actual Git history, accepted graphs and current quality."""

import copy
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import epic_integration_broker as broker

from collegium_pipeline import epic_integration_contract as contract


class IntegrationBrokerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.remote = self.root / "remote.git"
        self.work = self.root / "work"
        self.state = self.root / "state"
        self.state.mkdir()
        self.work.mkdir()
        self.git("init", "--bare", "--initial-branch=main", str(self.remote))
        self.git("init", "--initial-branch=main")
        self.git("config", "user.name", "Service")
        self.git("config", "user.email", "service@example.test")
        (self.work / "README.md").write_text("Fixture repository\n")
        self.git("add", ".")
        self.git("commit", "-m", "seed")
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "origin", "main")
        self.seed = self.git("rev-parse", "HEAD")
        self.branch = "collegium-integration/" + str(uuid4())
        self.owner = "aut_" + "a" * 32
        self.policy = {
            "schema_version": "epic-integration-policy/v1",
            "owner": self.owner,
            "repository": "owner/repo",
            "repository_id": 123,
            "integration_branch": self.branch,
            "final_branch": "main",
            "allowed_paths": ["tests/", "docs/"],
            "required_checks": [{"name": "quality", "app_slug": "github-actions"}],
        }
        self.scope = {
            "repository": "owner/repo",
            "base_branch": self.branch,
            "allowed_paths": ["tests/", "docs/"],
        }
        self.graph = {
            "schema_version": "epic/v1",
            "version": 1,
            "strategy": "integration_branch",
            "epic": self.task("root"),
            "tickets": [
                {
                    "key": key,
                    "task": self.task(key),
                    "depends_on": deps,
                    "paths": ["tests/" + key + ".py"],
                    "resources": [],
                }
                for key, deps in [
                    ("catalogue", []),
                    ("guide", []),
                    ("smoke", ["catalogue", "guide"]),
                ]
            ],
        }
        self.children = {r["key"]: str(uuid4()) for r in self.graph["tickets"]}
        self.epic = str(uuid4())
        self.config_digest = "c" * 64
        self.prs = {}
        self.heads = {}
        self.key = "service-control-key"

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self.work, stderr=subprocess.PIPE, text=True
        ).strip()

    def task(self, name):
        return {
            "source": "text",
            "source_id": name,
            "repository": "owner/repo",
            "title": name,
            "requirements": "Implement the admitted service task.",
        }

    def body(self, action):
        body = {
            "schema_version": "epic-integration-action/v1",
            "owner": self.owner,
            "epic_id": self.epic,
            "graph": self.graph,
            "children": self.children,
            "graph_digest": contract.identity(self.graph),
            "config_digest": self.config_digest,
            "policy_digest": contract.identity(self.policy),
            "action": action,
            "issued_at": int(time.time()),
            "expires_at": int(time.time()) + 3600,
        }
        body["action_id"] = contract.identity(
            {
                k: body[k]
                for k in ("epic_id", "graph_digest", "config_digest", "policy_digest", "action")
            }
        )
        return body

    def read(self, path):
        prefix = "/repos/owner/repo"
        if path == prefix:
            return {"id": 123}
        if path.startswith(prefix + "/git/ref/heads/"):
            branch = path.split("/git/ref/heads/", 1)[1]
            head = self.git("ls-remote", "origin", "refs/heads/" + branch).split()[0]
            return {"ref": "refs/heads/" + branch, "object": {"sha": head, "type": "commit"}}
        if path.startswith(prefix + "/git/commits/"):
            head = path.rsplit("/", 1)[1]

            def bare(fmt):
                return subprocess.check_output(
                    ["git", "--git-dir", str(self.remote), "show", "-s", "--format=" + fmt, head],
                    text=True,
                )

            return {
                "sha": head,
                "parents": [{"sha": x} for x in bare("%P").split()],
                "tree": {"sha": bare("%T").strip()},
                "message": bare("%B").rstrip("\n"),
            }
        for number, pr in self.prs.items():
            if path == prefix + "/pulls/" + str(number):
                return pr
            if path == prefix + "/pulls/" + str(number) + "/files?per_page=100":
                return [{"filename": "tests/" + pr["key"] + ".py", "status": "added"}]
        if "/check-runs?" in path:
            head = path.split("/commits/")[1].split("/")[0]
            return {
                "total_count": 1,
                "check_runs": [
                    {
                        "id": 1,
                        "name": "quality",
                        "head_sha": head,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"id": 1, "slug": "github-actions"},
                    }
                ],
            }
        if "/statuses?" in path:
            return []
        raise AssertionError(path)

    def apply(self, body):
        contract.policy_checked(self.policy, self.scope)
        verified = contract.verified(contract.signed(body, self.key), self.policy, self.key)
        commit = broker.prepare_lease(verified, self.state)
        from unittest.mock import patch

        with patch.object(
            broker.native, "http_request", side_effect=lambda method, path: (200, self.read(path))
        ):
            return broker.apply(
                verified,
                self.policy,
                self.key,
                self.read,
                remote=str(self.remote),
                before_effect=commit,
                reconcile=commit.reconcile,
            )

    def ensure(self):
        return self.body(
            {
                "kind": "ensure",
                "expected_head": None,
                "target_head": self.seed,
                "previous_closed": None,
            }
        )

    def child(self, key, base=None):
        base = base or self.seed
        self.git("fetch", "origin")
        self.git("checkout", "-B", "collegium/" + self.children[key], base)
        p = self.work / "tests" / (key + ".py")
        p.parent.mkdir(exist_ok=True)
        p.write_text("VALUE = " + repr(key) + "\n")
        self.git("add", ".")
        self.git("commit", "-m", key)
        head = self.git("rev-parse", "HEAD")
        self.git("push", "origin", "HEAD:refs/heads/collegium/" + self.children[key])
        self.heads[key] = head
        number = list(self.children).index(key) + 1
        self.prs[number] = {
            "key": key,
            "node_id": "PR_" + key,
            "state": "open",
            "draft": False,
            "merged": False,
            "changed_files": 1,
            "body": "<!-- collegium-run:" + self.children[key] + " -->\n\nservice",
            "head": {"repo": {"id": 123}, "sha": head, "ref": "collegium/" + self.children[key]},
            "base": {"repo": {"id": 123}, "ref": self.branch, "sha": base},
        }
        return head

    def merge(self, key, base, dependencies=None):
        number = list(self.children).index(key) + 1
        pr = self.prs[number]
        revision = {
            "head": self.heads[key],
            "base": base,
            "config_digest": self.config_digest,
            "acceptance_digest": contract.identity(self.task(key)),
        }
        quality = {
            stage: {"revision": revision, "verdict": "pass", "session_id": "ses_" + stage}
            for stage in ("validation", "review")
        }
        return self.body(
            {
                "kind": "merge",
                "expected_head": base,
                "target_head": self.seed,
                "child_key": key,
                "head": self.heads[key],
                "pr": {"number": number, "node_id": pr["node_id"]},
                "quality": quality,
                "dependencies": dependencies or {},
            }
        )

    def native_body(self, action):
        if self.policy["schema_version"] != "epic-integration-policy/v2":
            self.policy.update(
                schema_version="epic-integration-policy/v2",
                server="https://agentic-platform.infrateam-dev.xyz",
                project_id="prj_" + "a" * 32,
                child_refresh=True,
                ci_probe=True,
            )
            self.native_bootstrap = self.ensure()["action"]
        body = self.body(action)
        body.update(
            schema_version="epic-integration-action/v2",
            purpose="write",
            bootstrap=self.native_bootstrap,
            native_identity={
                "automation_id": self.owner,
                "run_id": "run_fixture",
                "attempt_id": "att_fixture",
            },
        )
        body["action_id"] = contract.identity(
            {
                k: body[k]
                for k in (
                    "epic_id",
                    "graph_digest",
                    "config_digest",
                    "policy_digest",
                    "action",
                    "bootstrap",
                )
            }
        )
        return body

    def test_existing_seed_adoption_cannot_patch_a_split_without_its_own_cas(self):
        from unittest.mock import Mock, patch

        self.apply(self.native_body(self.ensure()["action"]))
        body = self.native_body(self.ensure()["action"])

        def split(path):
            value = self.read(path)
            if path == "/repos/owner/repo/git/ref/heads/" + self.branch:
                value["object"]["sha"] = "e" * 40
            return value

        before = Mock()
        with patch.object(broker.native, "http_request") as http:
            with self.assertRaisesRegex(broker.native.RefPublicationUnresolved, "Existing seed"):
                broker.apply(
                    body,
                    self.policy,
                    self.key,
                    split,
                    remote=str(self.remote),
                    before_effect=before,
                )
        before.assert_not_called()
        http.assert_not_called()

    def test_native_observation_of_a_split_provider_ref_never_patches_or_acknowledges(self):
        from unittest.mock import patch

        self.apply(self.native_body(self.ensure()["action"]))
        self.child("catalogue")
        body = self.native_body(self.merge("catalogue", self.seed)["action"])
        accepted = self.apply(body)

        def stale(path):
            value = self.read(path)
            if path == "/repos/owner/repo/git/ref/heads/" + self.branch:
                value["object"]["sha"] = self.seed
            return value

        with patch.object(broker.native, "http_request") as http:
            observed = broker.apply(
                body, self.policy, self.key, stale, remote=str(self.remote), observation_only=True
            )
        self.assertIsNone(observed)
        http.assert_not_called()
        self.assertEqual(
            self.git("ls-remote", "origin", "refs/heads/" + self.branch).split()[0], accepted["sha"]
        )

    def test_native_sibling_refresh_preserves_candidate_and_replays_its_existing_commit(self):
        self.apply(self.native_body(self.ensure()["action"]))
        self.child("catalogue")
        old = self.child("guide")
        a = self.apply(self.native_body(self.merge("catalogue", self.seed)["action"]))["sha"]
        old_action = self.merge("guide", self.seed)["action"]
        refresh = {k: v for k, v in old_action.items() if k != "expected_head"}
        refresh.update(kind="refresh", old_base=self.seed, integration_head=a)
        self.assertEqual(self.prs[2]["base"]["sha"], self.seed)
        proof = self.native_body(refresh)
        refreshed = self.apply(proof)
        self.heads["guide"] = refreshed["sha"]
        self.prs[2]["head"]["sha"] = refreshed["sha"]
        b = self.apply(self.native_body(self.merge("guide", a)["action"]))["sha"]
        self.child("smoke", b)
        c = self.apply(
            self.native_body(self.merge("smoke", b, {"catalogue": a, "guide": b})["action"])
        )["sha"]
        repeat = self.apply(proof)
        self.assertEqual(repeat["sha"], refreshed["sha"])
        self.assertTrue(repeat["already_observed"])
        self.git("fetch", "origin")
        self.assertEqual(self.git("show", "-s", "--format=%P", refreshed["sha"]).split(), [old, a])
        self.assertEqual(self.git("show", c + ":tests/guide.py"), "VALUE = 'guide'")
        self.assertEqual(self.git("show", c + ":tests/smoke.py"), "VALUE = 'smoke'")
        self.assertEqual(
            self.read("/repos/owner/repo/git/ref/heads/main")["object"]["sha"], self.seed
        )

    def test_refresh_refusal_before_write_does_not_weaken_the_live_ref_guard(self):
        from unittest.mock import Mock

        self.apply(self.native_body(self.ensure()["action"]))
        self.child("catalogue")
        old = self.child("guide")
        integrated = self.apply(self.native_body(self.merge("catalogue", self.seed)["action"]))[
            "sha"
        ]
        action = {
            k: v
            for k, v in self.merge("guide", self.seed)["action"].items()
            if k != "expected_head"
        }
        action.update(kind="refresh", old_base=self.seed, integration_head=integrated)
        body = self.native_body(action)
        before = Mock()

        def moved(path):
            value = self.read(path)
            if path == "/repos/owner/repo/git/ref/heads/" + self.branch:
                value["object"]["sha"] = self.seed
            return value

        with self.assertRaisesRegex(broker.native.PreEffectRefused, "integration ref"):
            broker.apply(
                body, self.policy, self.key, moved, remote=str(self.remote), before_effect=before
            )
        before.assert_not_called()
        self.assertEqual(
            self.git(
                "ls-remote", "origin", "refs/heads/collegium/" + self.children["guide"]
            ).split()[0],
            old,
        )

    def test_seed_observation_without_ownership_holds_without_a_new_push_or_lease(self):
        import os
        from unittest.mock import patch

        proof_body = self.native_body(self.ensure()["action"])
        self.apply(proof_body)
        proof_body["purpose"] = "observe"
        executor = self.root / "executor"
        executor.mkdir()
        (executor / "integration_scope.json").write_text(json.dumps(self.policy))
        state = self.root / "executor-state"
        original = broker.repository
        original_run = subprocess.run
        prior_cwd = Path.cwd()
        try:
            os.chdir(executor)
            with (
                patch.dict(
                    os.environ,
                    {"ARANARIUM_STATE_DIR": str(state), "PIPELINE_CONTROL_KEY": self.key},
                ),
                patch.object(
                    broker,
                    "repository",
                    side_effect=lambda policy, body, remote=None: original(
                        policy, body, str(self.remote)
                    ),
                ),
                patch.object(broker, "parent_checked") as parent,
                patch.object(
                    broker.native,
                    "http_request",
                    side_effect=lambda method, path: (200, self.read(path)),
                ),
                patch.object(broker.subprocess, "run", wraps=original_run) as commands,
            ):
                status, result = broker.execute(
                    self.scope,
                    {
                        "method": "GET",
                        "path": "/repos/owner/repo/epic-integration/observe",
                        "payload": contract.signed(proof_body, self.key),
                    },
                )
                self.assertEqual(status, 200)
                self.assertFalse(result["observed"])
                parent.assert_not_called()
                self.assertFalse(
                    any(call.args[0][:2] == ["git", "push"] for call in commands.call_args_list)
                )
                self.assertFalse((state / "epic-integration/lease.json").exists())
                with self.assertRaisesRegex(ValueError, "cannot be promoted"):
                    broker.execute(
                        self.scope,
                        {
                            "method": "EPIC_ACTION",
                            "path": "/repos/owner/repo/epic-integration",
                            "payload": contract.signed(proof_body, self.key),
                        },
                    )
        finally:
            os.chdir(prior_cwd)

    def test_seed_merge_and_unknown_push_readback_preserve_exact_history_without_duplicates(self):
        ensure = self.ensure()
        first = self.apply(ensure)
        self.assertEqual(self.apply(ensure)["sha"], self.seed)
        self.assertFalse(first["already_observed"])
        child = self.child("catalogue")
        action = self.merge("catalogue", self.seed)
        accepted = self.apply(action)
        repeated = self.apply(action)
        self.assertFalse(accepted["already_observed"])
        self.assertTrue(repeated["already_observed"])
        self.assertEqual(accepted["sha"], repeated["sha"])
        self.git("fetch", "origin")
        parents = self.git("show", "-s", "--format=%P", accepted["sha"]).split()
        self.assertEqual(parents, [self.seed, child])
        self.assertEqual(
            self.read("/repos/owner/repo/git/ref/heads/main")["object"]["sha"], self.seed
        )

    def test_parallel_sibling_must_refresh_and_dependent_requires_actual_accepted_ancestors(self):
        self.apply(self.ensure())
        self.child("catalogue")
        self.child("guide")
        a = self.apply(self.merge("catalogue", self.seed))["sha"]
        with self.assertRaisesRegex(ValueError, "refreshed"):
            self.apply(self.merge("guide", a))
        self.git("fetch", "origin")
        self.git("checkout", "collegium/" + self.children["guide"])
        self.git("merge", "--no-edit", a)
        self.heads["guide"] = self.git("rev-parse", "HEAD")
        self.prs[2]["head"]["sha"] = self.heads["guide"]
        self.git("push", "origin", "HEAD:refs/heads/collegium/" + self.children["guide"])
        b = self.apply(self.merge("guide", a))["sha"]
        self.child("smoke", b)
        with self.assertRaisesRegex(ValueError, "dependencies"):
            self.apply(self.merge("smoke", b))
        c = self.apply(self.merge("smoke", b, {"catalogue": a, "guide": b}))["sha"]
        self.git("fetch", "origin")
        self.assertEqual(self.git("show", c + ":tests/catalogue.py"), "VALUE = 'catalogue'")
        self.assertEqual(self.git("show", c + ":tests/guide.py"), "VALUE = 'guide'")
        self.assertEqual(self.git("show", c + ":tests/smoke.py"), "VALUE = 'smoke'")

    def test_retarget_stale_quality_and_scope_never_push(self):
        self.apply(self.ensure())
        self.child("catalogue")
        action = self.merge("catalogue", self.seed)
        self.prs[1]["base"]["ref"] = "main"
        with self.assertRaisesRegex(ValueError, "accepted integration revision"):
            self.apply(action)
        self.prs[1]["base"]["ref"] = self.branch
        action["action"]["quality"]["review"]["revision"] = {
            **action["action"]["quality"]["review"]["revision"],
            "head": self.seed,
        }
        action = self.body(action["action"])
        with self.assertRaisesRegex(ValueError, "stale"):
            self.apply(action)
        self.assertEqual(
            self.git("ls-remote", "origin", "refs/heads/" + self.branch).split()[0], self.seed
        )
        proof = contract.signed(action, self.key)
        tampered = copy.deepcopy(proof)
        tampered["body"]["graph"]["tickets"][0]["paths"] = [".github/"]
        with self.assertRaisesRegex(ValueError, "authentication"):
            contract.verified(tampered, self.policy, self.key)

    def test_refusals_do_not_claim_lease_and_active_seed_is_frozen(self):
        initial = self.ensure()
        expired = copy.deepcopy(initial)
        expired.update(issued_at=1, expires_at=100)
        with self.assertRaisesRegex(ValueError, "Expired"):
            self.apply(expired)
        self.assertFalse((self.state / "lease.json").exists())
        stale = self.body({**initial["action"], "target_head": "a" * 40})
        with self.assertRaisesRegex(ValueError, "current final target"):
            self.apply(stale)
        self.assertFalse((self.state / "lease.json").exists())
        self.apply(initial)
        before = (self.state / "lease.json").read_bytes()
        refreshed = self.body({**initial["action"], "expected_head": self.seed})
        with self.assertRaisesRegex(ValueError, "active epic cannot refresh"):
            self.apply(refreshed)
        self.assertEqual((self.state / "lease.json").read_bytes(), before)

    def test_seed_readback_after_final_branch_advance_preserves_frozen_target(self):
        initial = self.ensure()
        self.apply(initial)
        self.git("checkout", "main")
        (self.work / "README.md").write_text("New final target\n")
        self.git("add", ".")
        self.git("commit", "-m", "advance final")
        self.git("push", "origin", "main")
        observed = self.apply(initial)
        self.assertTrue(observed["already_observed"])
        self.assertEqual(observed["sha"], self.seed)
        redirected = {**self.policy, "integration_branch": "collegium-integration/" + str(uuid4())}
        with self.assertRaisesRegex(ValueError, "another installed policy"):
            contract.verified(contract.signed(initial, self.key), redirected, self.key)

    def test_unknown_action_observation_cannot_create_a_new_merge(self):
        self.apply(self.ensure())
        self.child("catalogue")
        action = self.merge("catalogue", self.seed)
        commit = broker.prepare_lease(action, self.state)
        observed = broker.apply(
            action,
            self.policy,
            self.key,
            self.read,
            remote=str(self.remote),
            before_effect=commit,
            reconcile=True,
            observation_only=True,
        )
        self.assertIsNone(observed)
        self.assertEqual(
            self.git("ls-remote", "origin", "refs/heads/" + self.branch).split()[0], self.seed
        )
        applied = self.apply(action)
        observed = broker.apply(
            action,
            self.policy,
            self.key,
            self.read,
            remote=str(self.remote),
            reconcile=True,
            observation_only=True,
        )
        self.assertEqual(observed["sha"], applied["sha"])

    def test_adoption_checks_expiry_at_lease_commit_after_slow_provider_reads(self):
        self.apply(self.ensure())
        old = json.loads((self.state / "lease.json").read_text())
        self.epic = str(uuid4())
        body = self.ensure()
        body["action"]["previous_closed"] = {**old, "state": "cancelled"}
        body = self.body(body["action"])
        clock = [body["expires_at"] - 1]
        commit = broker.prepare_lease(body, self.state, now=lambda: clock[0])
        clock[0] += 2
        with self.assertRaisesRegex(ValueError, "Expired"):
            broker.apply(
                body,
                self.policy,
                self.key,
                self.read,
                remote=str(self.remote),
                before_effect=commit,
                now=lambda: clock[0],
            )
        self.assertEqual(json.loads((self.state / "lease.json").read_text()), old)

    def test_closed_owner_transfer_fences_old_proofs(self):
        first = self.ensure()
        self.apply(first)
        old = json.loads((self.state / "lease.json").read_text())
        self.epic = str(uuid4())
        next_body = self.ensure()
        with self.assertRaisesRegex(ValueError, "another accepted epic"):
            self.apply(next_body)
        next_body["action"]["previous_closed"] = {**old, "state": "cancelled"}
        next_body = self.body(next_body["action"])
        self.apply(next_body)
        with self.assertRaisesRegex(ValueError, "another accepted epic"):
            self.apply(first)

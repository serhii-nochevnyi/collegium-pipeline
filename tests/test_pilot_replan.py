import copy
import json
import tempfile
import unittest
from pathlib import Path

from collegium_pipeline.capacity import Capacity
from collegium_pipeline.config import config_digest
from collegium_pipeline.delivery import Delivery
from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.pilot_replan import replan
from collegium_pipeline.store import Journal


class PilotReplanTests(unittest.TestCase):
    def test_owner_replan_preserves_head_pr_usage_and_is_idempotent(self):
        previous = {
            "repository": "pdffiller/qa-pdffiller-tests",
            "project_id": "p",
            "repository_id": 9,
            "base_branch": "epic",
            "allowed_paths": ["original.mjs"],
            "max_worker_jobs": 14,
            "native_broker": {"automation_id": "aut_b", "approved_digest": "old"},
        }
        config = {
            **previous,
            "allowed_paths": ["original.mjs", "tsconfig.json"],
            "max_worker_jobs": 20,
            "native_broker": {"automation_id": "aut_b", "approved_digest": "new"},
        }
        old = Task("jira", "797629", config["repository"], "PDF-16316", "Original scope")
        new = Task(
            "jira", "797629", config["repository"], old.title, "Original scope and CI amendment"
        )

        class Github:
            def scope(self):
                return {}

            def ref(self, branch):
                return "a" * 40 if branch == "epic" else "b" * 40

            def read(self, path):
                return {
                    "state": "open",
                    "draft": True,
                    "merged": False,
                    "node_id": "PR_1",
                    "head": {"sha": "b" * 40, "ref": self.branch},
                    "base": {"sha": "a" * 40, "repo": {"id": 9}},
                }

        with tempfile.TemporaryDirectory() as name:
            j = Journal(Path(name) / "state.sqlite3")
            try:
                root = j.admit(old, config_digest(previous))
                g = Github()
                g.branch = "collegium/" + root
                d = Delivery(config, j, g, None, Path(name) / "artifacts", clock=lambda: 100)
                original = {
                    "state": "failed",
                    "cycle": 2,
                    "head": "b" * 40,
                    "base": "a" * 40,
                    "branch": g.branch,
                    "started_at": 1,
                    "tokens": 1234,
                    "job_keys": ["old"],
                    "used_jobs": ["old"],
                    "pr": {"number": 1, "node_id": "PR_1"},
                    "plan": {"previous": True},
                    "candidate": {"previous": True},
                }
                d._save(root, original)
                capacity = Capacity(j, previous)
                capacity.register(root)
                capacity.release(root)
                policy = {
                    "task_digest": new.acceptance_digest,
                    "jira_issue_id": "797629",
                    "allowed_paths": config["allowed_paths"],
                    "replan": {
                        "previous_config_digest": config_digest(previous),
                        "previous_task_digest": old.acceptance_digest,
                        "previous_head": original["head"],
                        "reason": "CI TS5055",
                    },
                }
                wrong = copy.deepcopy(config)
                wrong["base_branch"] = "main"
                bad = Delivery(wrong, j, g, None, Path(name) / "artifacts")
                with self.assertRaises(PolicyError):
                    replan(bad, root, new, previous, policy, {"run_id": "run_replan"})
                self.assertEqual(json.loads(j.get(root)["task"])["requirements"], old.requirements)
                replan(d, root, new, previous, policy, {"run_id": "run_replan"})
                value = d._load(root)
                self.assertEqual(value["state"], "planning")
                self.assertEqual(value["cycle"], 3)
                for key in ["head", "base", "pr", "tokens", "job_keys", "used_jobs", "started_at"]:
                    self.assertEqual(value[key], original[key])
                self.assertIsNone(value["plan"])
                self.assertIsNone(value["candidate"])
                self.assertEqual(j.get(root)["config_digest"], config_digest(config))
                replan(d, root, new, previous, policy, {"run_id": "run_repeat"})
                self.assertEqual(d._load(root), value)
                self.assertEqual(
                    sum(e["kind"] == "manual_profile_replan" for e in j.events(root)), 1
                )
                capacity = Capacity(j, config)
                capacity.register(root)
                self.assertEqual(capacity.get(root)["paths"], config["allowed_paths"])
                from collegium_pipeline.recovery import recovery_profiles, resolve_recovery_profile

                registry = recovery_profiles(config, previous)
                self.assertEqual(
                    resolve_recovery_profile(config, config_digest(previous), registry), previous
                )
                self.assertEqual(
                    resolve_recovery_profile(config, config_digest(config), registry), config
                )

            finally:
                j.close()

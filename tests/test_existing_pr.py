import copy
import json
import tempfile
import unittest
from pathlib import Path

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.existing_pr import observe
from collegium_pipeline.store import Journal


class ExistingPrTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "journal.sqlite3"
        self.journal = Journal(self.path)
        self.config = json.loads(Path("config/dev/qa-pilot-ci/mcp-pilot.json").read_text())
        self.binding = {
            "mode": "observe_external_merge",
            "writes_allowed": False,
            "repository": self.config["repository"],
            "jira_issue_id": "797630",
            "number": 1607,
            "head": "a" * 40,
            "branch": "sdk",
            "base_branch": "epic",
            "implementation_base": "b" * 40,
            "merge_parent": "c" * 40,
            "merge_commit": "d" * 40,
            "allowed_paths": ["package.json"],
            "required_checks": ["build", "pdf-review"],
            "dependencies": [{"number": 1604, "head": "e" * 40, "merge_commit": "c" * 40}],
        }
        self.policy = {"existing_prs": {"PDF-16317": self.binding}}
        repo = {"id": self.config["repository_id"]}
        self.pr = {
            "state": "closed",
            "merged": True,
            "merged_at": "2026-12-01T07:35:03Z",
            "head": {"repo": repo, "sha": "a" * 40, "ref": "sdk"},
            "base": {"repo": repo, "sha": "c" * 40, "ref": "epic"},
            "html_url": "https://github.com/x/y/pull/1607",
        }
        self.rows = {
            1607: self.pr,
            1604: {
                "state": "closed",
                "merged": True,
                "merged_at": "date",
                "head": {"sha": "e" * 40},
            },
        }
        self.trees = {"a": "new", "b": "old", "c": "old", "d": "new"}
        owner = self

        class Reader:
            def pr_evidence(self, number):
                pr = owner.rows[number]
                head = pr["head"]["sha"]
                return (
                    copy.deepcopy(pr),
                    [
                        {
                            "id": number,
                            "name": "build",
                            "head_sha": head,
                            "status": "completed",
                            "conclusion": "success",
                            "app": {"id": 1},
                        }
                    ],
                    [{"id": number, "context": "pdf-review", "sha": head, "state": "success"}],
                )

            def read(self, path):
                if path == "/pulls/1607":
                    return copy.deepcopy(owner.pr)
                if path == "/git/ref/heads/epic":
                    return {"object": {"sha": "d" * 40}}
                sha = path.split("/")[-1].split("?")[0]
                if "/git/commits/" in path:
                    return {
                        "tree": {"sha": sha},
                        "parents": [
                            {
                                "sha": ("c" if sha == "d" * 40 else "f" if sha == "a" * 40 else "b")
                                * 40
                            }
                        ],
                    }
                if "/git/trees/" in path:
                    return {
                        "truncated": False,
                        "tree": [
                            {
                                "path": "package.json",
                                "sha": owner.trees[sha[0]],
                                "mode": "100644",
                                "type": "blob",
                            }
                        ],
                    }
                raise AssertionError(path)

        self.reader = Reader()

    def tearDown(self):
        self.journal.close()
        self.tmp.cleanup()

    def call(self, adopt=True):
        return observe(
            self.config, self.journal, lambda _: self.reader, self.policy, "PDF-16317", adopt=adopt
        )

    def test_import_and_status_survive_reopen_without_duplicate_work(self):
        result = self.call()
        self.assertEqual(result["state"], "externally_merged_pr_observed")
        self.assertEqual(result["ci"]["state"], "green")
        self.assertFalse(result["merged"])
        self.assertEqual(result["workers_started"], 0)
        self.journal.close()
        self.journal = Journal(self.path)
        self.assertEqual(result["run_id"], self.call(False)["run_id"])
        self.assertEqual(result["run_id"], self.call()["run_id"])
        self.assertEqual(
            self.journal.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1
        )
        self.assertEqual(
            len(
                [
                    e
                    for e in self.journal.events(result["run_id"])
                    if e["kind"] == "existing_pr_binding"
                ]
            ),
            1,
        )

    def test_rejects_changed_merge_or_open_pr(self):
        self.pr["state"] = "open"
        with self.assertRaises(PolicyError):
            self.call()

    def test_rejects_unadopted_status_and_changed_paths(self):
        with self.assertRaises(PolicyError):
            self.call(False)
        self.binding["allowed_paths"] = ["other.json"]
        with self.assertRaises(PolicyError):
            self.call()

    def test_rejects_merged_tree_different_from_original_implementation(self):
        self.trees["d"] = "different"
        with self.assertRaises(PolicyError):
            self.call()

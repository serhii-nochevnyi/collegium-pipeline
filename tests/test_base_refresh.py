import copy
import tempfile
import unittest
from hashlib import sha1
from pathlib import Path
from unittest.mock import Mock, patch

from collegium_pipeline.base_refresh import REASON, refresh
from collegium_pipeline.config import config_digest
from collegium_pipeline.credentials import DEV_SERVER
from collegium_pipeline.delivery import Delivery
from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.operator import event_for
from collegium_pipeline.store import Journal


class BaseRefreshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.journal = Journal(Path(self.tmp.name) / "journal.sqlite3")
        self.addCleanup(self.journal.close)
        self.config = {
            "server": DEV_SERVER,
            "repository": "owner/repo",
            "base_branch": "main",
            "allowed_paths": ["src/"],
            "max_delivery_seconds": 3600,
            "execution_enabled": True,
            "broker_enabled": True,
        }
        self.root = self.journal.admit(
            Task("text", "original", "owner/repo", "Original", "Keep candidate"),
            config_digest(self.config),
        )
        self.old, self.head, self.new = "a" * 40, "c" * 40, "b" * 40
        self.request = {"old_base": self.old, "head": self.head, "new_base": self.new}
        self.github = Mock()
        self.github.ref.side_effect = lambda name: self.new if name == "main" else self.head
        self.files = {
            self.old: {"src/a.py": "old", "docs/readme": "old"},
            self.head: {"src/a.py": "new", "docs/readme": "old"},
            self.new: {"src/a.py": "old", "docs/readme": "main"},
        }

        def read(path):
            if path.startswith("/pulls?"):
                return []
            head = path.split("/")[-1].split("?")[0]
            if "/commits/" in path:
                return {
                    "tree": {"sha": head},
                    "parents": [] if head == self.old else [{"sha": self.old}],
                }
            return {
                "tree": [
                    {
                        "path": p,
                        "sha": sha1(
                            b"blob " + str(len(t.encode())).encode() + b"\x00" + t.encode(),
                            usedforsecurity=False,
                        ).hexdigest(),
                        "mode": "100644",
                        "type": "blob",
                    }
                    for p, t in self.files[head].items()
                ]
            }

        self.github.read.side_effect = read
        self.driver = Delivery(
            self.config,
            self.journal,
            self.github,
            Mock(),
            Path(self.tmp.name) / "artifacts",
            clock=lambda: 100,
        )
        self.driver._save(
            self.root,
            {
                "state": "blocked",
                "reason": REASON,
                "base": self.old,
                "head": self.head,
                "branch": "collegium/" + self.root,
                "pr": None,
                "cycle": 0,
                "started_at": 100,
                "candidate": {"payload": {"changes": {"src/a.py": "new"}}},
                "validation": {"old": True},
                "review": {"old": True},
            },
        )

    def test_explicit_refresh_preserves_root_candidate_and_commit_and_is_idempotent(self):
        original = self.journal.get(self.root)
        candidate = copy.deepcopy(self.driver._load(self.root)["candidate"])
        receipt = refresh(self.driver, self.root, self.request, {"run_id": "manual"})
        doc = self.driver._load(self.root)
        self.assertEqual(self.journal.get(self.root), original)
        self.assertEqual(doc["candidate"], candidate)
        self.assertEqual(
            (doc["base"], doc["head"], doc["state"], doc["cycle"]),
            (self.new, self.head, "validating", 1),
        )
        self.assertIsNone(doc["validation"])
        self.assertIsNone(doc["review"])
        self.assertEqual(
            refresh(self.driver, self.root, self.request, {"run_id": "repeat"}), receipt
        )
        self.assertEqual(
            len([e for e in self.journal.events(self.root) if e["kind"] == "manual_base_refresh"]),
            1,
        )
        self.github.write.assert_not_called()
        self.driver.workers.http.request.assert_not_called()
        self.assertEqual(
            event_for("refresh-base", "ticket", root=self.root, payload=self.request),
            {"action": "ticket", "operation": "refresh-base", "run_id": self.root, **self.request},
        )

    def test_overlapping_main_change_refuses_without_mutating_the_candidate(self):
        before = self.driver._load(self.root)
        self.files[self.new]["src/a.py"] = "conflicting main"
        with self.assertRaisesRegex(PolicyError, "overlap"):
            refresh(self.driver, self.root, self.request, {"run_id": "manual"})
        self.assertEqual(self.driver._load(self.root), before)
        self.github.write.assert_not_called()

    def test_refreshed_fixer_publication_retains_original_branch_creation_identity(self):
        refresh(self.driver, self.root, self.request, {"run_id": "manual"})
        doc = self.driver._load(self.root)
        doc["state"] = "publishing"
        self.driver._save(self.root, doc)
        self.driver.broker = Mock()
        self.driver.broker.commit.return_value = "d" * 40
        result = self.driver._step(self.root)
        self.assertEqual(result["state"], "validating")
        self.driver.broker.branch.assert_called_once_with(self.root, self.old)
        self.driver.broker.commit.assert_called_once_with(
            self.root,
            doc["branch"],
            self.head,
            {"src/a.py": "new"},
            1,
        )

    def test_incorporated_candidate_and_persisted_pr_receipt_refuse(self):
        read = self.github.read.side_effect
        self.github.read.side_effect = lambda p: (
            {"tree": {"sha": self.new}, "parents": [{"sha": self.head}]}
            if p == "/git/commits/" + self.new
            else read(p)
        )
        with self.assertRaisesRegex(PolicyError, "incorporates"):
            refresh(self.driver, self.root, self.request, {"run_id": "manual"})
        self.github.read.side_effect = read
        self.journal.record(self.root, "broker_done", {"key": "pr"})
        with self.assertRaisesRegex(PolicyError, "published PR"):
            refresh(self.driver, self.root, self.request, {"run_id": "manual"})

    def test_proven_never_started_worker_is_settled_without_dispatch(self):
        child = self.journal.admit(
            Task("text", self.root + ":old-job", "owner/repo", "Old", "Pending"),
            config_digest(self.config),
            purpose="delivery_worker",
        )
        self.journal.connection.execute(
            "UPDATE runs SET pending_intent='known' WHERE id=?", (child,)
        )
        operation = {"kind": "session_create", "run_id": child, "intent": "known"}
        self.journal.record(child, "effect_attempt", {"operation": operation})
        self.journal.record(child, "effect_not_started", {"operation": operation})
        receipt = refresh(self.driver, self.root, self.request, {"run_id": "manual"})
        self.assertEqual(receipt["superseded_unstarted_jobs"], [child])
        self.assertIsNone(self.journal.get(child)["pending_intent"])
        self.assertEqual(self.journal.get(child)["state"], "failed")
        self.driver.workers.http.request.assert_not_called()

    def test_published_bytes_drift_refuses_and_unknown_launch_is_not_cleared(self):
        self.files[self.head]["src/a.py"] = "unadmitted"
        with self.assertRaisesRegex(PolicyError, "bytes"):
            refresh(self.driver, self.root, self.request, {"run_id": "manual"})
        self.files[self.head]["src/a.py"] = "new"
        child = self.journal.admit(
            Task("text", self.root + ":old-job", "owner/repo", "Old", "Pending"),
            config_digest(self.config),
        )
        self.journal.connection.execute(
            "UPDATE runs SET pending_intent='unknown' WHERE id=?", (child,)
        )
        with self.assertRaisesRegex(PolicyError, "worker launches"):
            refresh(self.driver, self.root, self.request, {"run_id": "manual"})
        self.assertEqual(self.journal.get(child)["pending_intent"], "unknown")

    def test_native_dispatch_requires_person_and_does_not_drive_or_create_workers(self):
        from test_manual_operator import ManualOperatorTests

        fixture = ManualOperatorTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.config["server"] = DEV_SERVER
        root = fixture.call("prepare", task=fixture.task)["run_id"]
        fixture.fixture.http.request.return_value = ({"status": "paused"}, None)
        with (
            patch("collegium_pipeline.decision_handoff.person_run") as person,
            patch("collegium_pipeline.recovery.reconcile_existing"),
            patch("collegium_pipeline.native_broker.NativeGithubApp"),
            patch("collegium_pipeline.base_refresh.refresh") as operation,
            patch("collegium_pipeline.manual_delivery.drive") as drive,
        ):
            fixture.call("refresh-base", run_id=root, **self.request)
            person.assert_called_once()
            self.assertEqual(operation.call_args.args[1:3], (root, self.request))
            drive.assert_not_called()

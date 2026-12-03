"""PR mode descriptors and packaged scope agree without remote operations."""

import json
import runpy
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from collegium_pipeline.broker import PRBroker
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.native_broker import broker_scope, mutation_request


class PrModeContractTests(unittest.TestCase):
    def test_native_descriptor_freezes_pr_number_branch_and_head(self):
        root = "12345678-1234-1234-1234-123456789abc"
        github = Mock()
        github.read.return_value = {
            "node_id": "PR_owned",
            "state": "open",
            "draft": False,
            "head": {"sha": "a" * 40},
        }
        broker = PRBroker(
            {"broker_transport": "collegium_script", "repair_pr_mode": "draft"}, None, github
        )
        with patch.object(broker, "action", return_value={"draft": False}) as action:
            broker.draft(root, 12, "PR_owned", draft=False, cycle=2)
        args = action.call_args.args
        self.assertEqual(args[:3], (root, "draft:2:False", "ready"))
        self.assertEqual(
            args[3],
            {
                "pullRequestId": "PR_owned",
                "number": 12,
                "branchName": "collegium/" + root,
                "expectedHeadOid": "a" * 40,
            },
        )
        self.assertEqual(args[4](), {"draft": False})
        request = mutation_request("owner/repo", "ready", args[3])
        self.assertEqual(request["method"], "PR_MODE")
        self.assertEqual(request["path"], "/repos/owner/repo/pull-mode")
        self.assertIs(request["payload"]["draft"], False)

    def test_keep_ready_does_not_authorize_mode_changes(self):
        github = Mock()
        broker = PRBroker(
            {"broker_transport": "collegium_script", "repair_pr_mode": "keep_ready"},
            None,
            github,
        )
        with self.assertRaisesRegex(PolicyError, "pinned draft repair policy"):
            broker.draft("root", 12, "PR_owned", draft=True, cycle=1)
        github.read.assert_not_called()

    def test_provisioned_scope_carries_only_explicit_mode_opt_in(self):
        root = Path(__file__).resolve().parents[1]
        manifest = runpy.run_path(str(root / "scripts/provision_native_broker.py"))["manifest"]
        config = {
            "repository": "owner/repo",
            "repository_id": 1,
            "base_branch": "main",
            "allowed_paths": ["tests/"],
            "project_id": "prj_service",
            "github_connection_id": "app",
            "repair_pr_mode": "draft",
            "pr_draft": True,
        }
        scope = json.loads(manifest(config)["code"]["files"]["broker_scope.json"])
        self.assertEqual(scope, broker_scope(config))
        self.assertIs(scope["pr_mode_changes"], True)
        self.assertIs(scope["pr_draft"], True)
        config["repair_pr_mode"] = "keep_ready"
        self.assertNotIn("pr_mode_changes", broker_scope(config))

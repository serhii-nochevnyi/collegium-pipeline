"""Actual Git target helper with server-shaped native owner/session evidence."""

import copy
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import test_target_revision

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import epic_target_entry as entry

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import target_authority as authority
from collegium_pipeline import target_package
from collegium_pipeline.native_broker import binding_digest


def old_helper(project, helper):
    row = {
        "id": helper,
        "project_id": project,
        "status": "paused",
        "triggers": [],
        "target": {"kind": "script", "command": "reviewed-original-helper"},
        "running_run_id": None,
    }
    code = {"current": {"files": {"original.py": "Reviewed original helper " + helper}}}
    return row, code


class OwnerHttp:
    def __init__(self, policy, core):
        self.policy, self.core, self.calls = policy, core, []
        self.owner = {
            "id": policy["owner"],
            "project_id": policy["project_id"],
            "status": "paused",
            "running_run_id": "run_" + "b" * 32,
        }
        self.run = {
            "id": "run_" + "b" * 32,
            "automation_id": policy["owner"],
            "status": "running",
            "started_by": {"kind": "person", "id": "usr_" + "f" * 32},
            "attempts": [{"id": "att_" + "c" * 32, "n": 1, "status": "running"}],
            "item": {
                "source": "manual",
                "event": {"type": "lap.automation.manual", "data": authority.event(core, policy)},
            },
        }
        self.helper = {
            "id": "run_" + "e" * 32,
            "automation_id": policy["original_helpers"][0],
            "status": "succeeded",
            "ended_at": 1000,
        }
        self.old = {h: old_helper(policy["project_id"], h) for h in policy["original_helpers"]}

    def request(self, method, path, payload=None):
        assert method == "GET" and payload is None
        self.calls.append(path)
        prefix = "/api/automations/" + self.policy["owner"]
        if path == prefix:
            return copy.deepcopy(self.owner), {}
        if path == prefix + "/runs/" + self.run["id"]:
            return copy.deepcopy(self.run), {}
        for helper, (row, code) in self.old.items():
            if path == "/api/automations/" + helper:
                return copy.deepcopy(row), {}
            if path == "/api/automations/" + helper + "/code":
                return copy.deepcopy(code), {}
        if (
            path
            == "/api/automations/" + self.helper["automation_id"] + "/runs/" + self.helper["id"]
        ):
            return copy.deepcopy(self.helper), {}
        sid, tid, agent = "ses_" + "1" * 32, "run_" + "2" * 32, "agent_" + "3" * 32
        if path == "/session/" + sid:
            return {"id": sid, "agent_id": agent, "project_id": self.policy["project_id"]}, {}
        if path == "/session/" + sid + "/turns/" + tid:
            return {"id": tid, "session_id": sid, "status": "completed", "finished_at": 1}, {}
        if path == "/v1/sessions/" + sid:
            return {"status": "idle", "turn_id": tid}, {}
        raise AssertionError(path)


class TargetAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.f = test_target_revision.TargetRevisionTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        f = self.f
        self.policy = f.policy
        self.policy["original_helper_pins"] = {
            h: binding_digest(*old_helper(self.policy["project_id"], h))
            for h in self.policy["original_helpers"]
        }
        f.core["policy_digest"] = contract.identity(self.policy)
        hold = {
            "schema_version": "epic-finalization-hold/v1",
            "code": "final_target_changed",
            "expected_target": self.policy["admission_target"],
            "observed_target": f.target,
            "source_head": f.head,
            "required_action": "review_target_revision",
        }
        self.settlement = {
            "schema_version": "epic-target-settlement/v1",
            **{
                k: self.policy[k]
                for k in (
                    "root_id",
                    "graph_digest",
                    "config_digest",
                    "origin_digest",
                    "bootstrap_digest",
                )
            },
            "source_head": f.head,
            "target_head": self.policy["admission_target"],
            "state": "waiting_final_target_refresh",
            "paused": True,
            "hold": hold,
            "children": self.policy["children"],
            "active_jobs": [],
            "pending_effects": [],
            "final_pr": None,
            "sessions": [
                {
                    "session_id": "ses_" + "1" * 32,
                    "turn_id": "run_" + "2" * 32,
                    "agent_id": "agent_" + "3" * 32,
                }
            ],
            "helper_runs": [
                {"run_id": "run_" + "e" * 32, "automation_id": self.policy["original_helpers"][0]}
            ],
            "helpers_idle": self.policy["original_helpers"],
        }
        f.core.update(
            hold_digest=contract.identity(hold),
            settlement_digest=contract.identity(self.settlement),
        )
        self.http = OwnerHttp(self.policy, f.core)
        self.directory = f.fixture.root / "new-target-helper"

    def call(self, purpose="write", read=None):
        prefix = "/repos/" + self.policy["repository"] + "/epic-target"
        return entry.handle(
            self.policy,
            {
                "method": "GET" if purpose == "observe" else "TARGET_REVISION",
                "path": prefix + ("/observe" if purpose == "observe" else ""),
                "payload": {
                    "proof": self.f.proof(purpose),
                    "settlement": self.settlement,
                    "children": self.f.children,
                },
            },
            self.directory,
            self.f.fixture.key,
            self.http,
            read=read or self.f.fixture.read,
            remote=str(self.f.fixture.remote),
            now=lambda: self.f.now,
        )

    def test_exact_native_write_then_terminal_original_owner_observes_without_new_write(self):
        status, empty = self.call("observe")
        self.assertEqual((status, empty), (200, {"observed": False}))
        self.assertFalse(self.directory.exists())
        _, result = self.call()
        after = self.f.refs()
        self.http.run["status"] = "succeeded"
        self.http.run["attempts"][0]["status"] = "succeeded"
        self.http.owner["running_run_id"] = None
        self.http.helper["status"] = (
            "running"  # Current workers are irrelevant to historical readback.
        )
        self.http.calls.clear()
        _, observed = self.call("observe")
        self.assertEqual(result["sha"], observed["sha"])
        self.assertTrue(observed["observed"])
        self.assertEqual(self.f.refs(), after)
        self.assertTrue(
            all(p.startswith("/api/automations/" + self.policy["owner"]) for p in self.http.calls)
        )
        with self.assertRaises(ValueError):
            self.call()

    def test_active_prior_helper_holds_and_same_reserved_intent_can_finish_after_it_settles(self):
        self.http.helper.update(status="running", ended_at=None)
        before = self.f.refs()
        with self.assertRaises(entry.native.PreEffectRefused):
            self.call()
        self.assertEqual(self.f.refs(), before)
        self.http.helper.update(status="succeeded", ended_at=1000)
        _, result = self.call()
        self.assertTrue(result["target_current"])

    def test_owner_lost_during_last_ref_read_fences_the_git_push(self):
        count = 0

        def lose_owner(path):
            nonlocal count
            value = self.f.fixture.read(path)
            if path.endswith("/git/ref/heads/" + self.policy["integration_branch"]):
                count += 1
                if count == 2:
                    self.http.owner["running_run_id"] = None
                    self.http.run["status"] = "cancelled"
                    self.http.run["attempts"][0]["status"] = "cancelled"
            return value

        before = self.f.refs()
        with self.assertRaises(entry.native.PreEffectRefused):
            self.call(read=lose_owner)
        self.assertEqual(self.f.refs(), before)

    def test_current_second_attempt_can_write_but_first_attempt_is_observation_only(self):
        self.http.run["attempts"][0].update(status="failed", reason="executor_lost")
        self.http.run["attempts"].append({"id": "att_" + "d" * 32, "n": 2, "status": "running"})
        before = self.f.refs()
        with self.assertRaises(ValueError):
            self.call()
        self.assertEqual(self.f.refs(), before)
        original = self.f.proof

        def current(purpose="write"):
            body = copy.deepcopy(original(purpose)["body"])
            body["native_identity"]["attempt_id"] = "att_" + "d" * 32
            return contract.signed(body, self.f.fixture.key)

        with patch.object(self.f, "proof", current):
            _, result = self.call()
        self.assertTrue(result["target_current"])
        _, observed = self.call("observe")
        self.assertEqual(result["sha"], observed["sha"])

    def test_exact_packaged_closure_imports_in_isolation_and_has_no_unsigned_write_route(self):
        source = Path(__file__).resolve().parents[1]
        body = target_package.automation(
            source, self.policy, "ghc_platform_app", "target-service-v1"
        )
        self.assertEqual(body["status"], "paused")
        self.assertLess(sum(len(v.encode()) for v in body["code"]["files"].values()), 256000)
        directory = self.f.fixture.root / "packaged"
        for path, text in body["code"]["files"].items():
            p = directory / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        script = """import json,epic_target_entry as e
p=json.load(open('target_scope.json'))
try:e.handle(p,{'method':'POST','path':'/repos/owner/repo/pulls','payload':{}},None,'x',None)
except ValueError:pass
else:raise AssertionError('unsigned write accepted')
"""
        subprocess.run(
            [sys.executable, "-B", "-c", script],
            cwd=directory / "epic-target",
            env={**os.environ, "PYTHONPATH": ""},
            check=True,
            capture_output=True,
            text=True,
        )

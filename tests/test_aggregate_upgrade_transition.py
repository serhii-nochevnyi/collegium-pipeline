"""Local native-shaped code transition; not a live installed acceptance claim."""

import copy
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_aggregate_upgrade as base
from test_aggregate_custody import KEY

from scripts.aggregate import actor, entry, native_execution, sources, state_file
from scripts.aggregate.ledger import Denied, digest


class AuthorityUpgradeTransitionTests(unittest.TestCase):
    fixture = base.AggregateUpgradeTests.fixture
    prepared = base.AggregateUpgradeTests.prepared
    capture = base.AggregateUpgradeTests.capture

    def transition(self):
        f, owner = self.prepared()
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            plan = self.capture(f)
        config = {"project_id": owner["project_id"], "policy": f.policy, "sources": []}
        event = {"action": "aggregate", "operation": "upgrade"}
        writer = dict(f.writer, run_id="run_" + "5" * 32, attempt_id="att_" + "6" * 32)
        path = "/api/automations/" + owner["automation_id"]
        original = f.http.request.side_effect
        row, _ = original("GET", path)
        row.update(running_run_id=writer["run_id"])
        row["target"].update(
            command=native_execution.COMMAND, secrets=["project/PIPELINE_CONTROL_KEY"]
        )
        code = {
            "current": {
                "version": 4,
                "files": {
                    native_execution.SETTINGS: json.dumps(config),
                    native_execution.UPGRADE: json.dumps(plan),
                },
            }
        }
        run = {
            "id": writer["run_id"],
            "automation_id": writer["automation_id"],
            "code_ref": "v4",
            "status": "running",
            "started_by": {"kind": "person", "id": "usr_" + "7" * 32},
            "attempts": [
                {"id": writer["attempt_id"], "status": "running", "n": 1, "state_base_version": 2}
            ],
            "item": {"source": "manual", "event": {"type": "lap.automation.manual", "data": event}},
        }

        def read(method, url):
            self.assertEqual(method, "GET")
            value = (
                row
                if url == path
                else code
                if url == path + "/code"
                else (run if url == path + "/runs/" + run["id"] else None)
            )
            return (copy.deepcopy(value), {}) if value is not None else original(method, url)

        f.http.request.side_effect = read
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (directory / state_file.NAME).write_bytes(f.blob)
        return f, owner, config, writer, event, plan, row, run, directory

    def test_transition_and_committed_repeat_preserve_all_original_obligations(self):
        f, owner, config, writer, event, plan, row, run, directory = self.transition()
        before = state_file.decode(f.blob, f.policy, owner, KEY)
        package = directory.parent / (directory.name + "-code")
        package.mkdir()
        self.addCleanup(shutil.rmtree, package)
        bundled = package / "aggregate"
        shutil.copytree(
            Path(entry.__file__).parent, bundled, ignore=shutil.ignore_patterns("__pycache__")
        )
        (bundled / "settings.json").write_text(json.dumps(config))
        (bundled / "upgrade.json").write_text(json.dumps(plan))
        event_path = package / "event.json"
        event_path.write_text(json.dumps({"data": event}))
        with patch.dict(sys.modules), patch.object(sys, "path", list(sys.path)):
            for name in list(sys.modules):
                if name == "aggregate" or name.startswith("aggregate."):
                    del sys.modules[name]
            result = entry.main(
                bundled,
                {
                    "PIPELINE_CONTROL_KEY": KEY,
                    "ARANARIUM_STATE_DIR": str(directory),
                    "LAP_AUTOMATION_ID": writer["automation_id"],
                    "LAP_RUN_ID": writer["run_id"],
                    "LAP_ATTEMPT_ID": writer["attempt_id"],
                },
                f.http,
                event_path,
            )
        self.assertEqual(result["upgrade"], "captured_predecessor")
        self.assertTrue(result["requires_native_commit"])
        self.assertFalse(result["native_grant"])
        following = state_file.load(directory, f.policy, owner, KEY)
        after = state_file.decode(following, f.policy, owner, KEY)
        self.assertEqual(after["header"]["parent"], state_file.sha(f.blob))
        self.assertEqual(
            digest(json.loads(after["checkpoint"])["body"]["snapshot"]), plan["snapshot_digest"]
        )
        self.assertEqual(after["registry"], before["registry"])
        self.assertEqual(after["responses"], before["responses"])
        # Simulate the native successful commit, then the next manual invocation.
        committed = copy.deepcopy(run)
        committed["status"] = "succeeded"
        committed["attempts"][0].update(status="succeeded", ended_at=12)
        f.run.clear()
        f.run.update(committed)
        f.versions.update(
            current=3,
            versions=[
                {
                    "version": 3,
                    "committed_at": 12,
                    "written_by_attempt": writer["attempt_id"],
                    "is_current": True,
                }
            ],
        )
        writer = dict(writer, run_id="run_" + "8" * 32, attempt_id="att_" + "9" * 32)
        row["running_run_id"] = writer["run_id"]
        run.update(id=writer["run_id"])
        run["attempts"][0].update(id=writer["attempt_id"], state_base_version=3)
        repeated = actor.upgrade_exchange(directory, config, writer, event, f.http, KEY, plan)
        self.assertEqual(repeated["upgrade"], "current_code")
        final = state_file.decode(
            state_file.load(directory, f.policy, owner, KEY), f.policy, owner, KEY
        )
        self.assertEqual(final["registry"], before["registry"])
        self.assertEqual(final["responses"], before["responses"])
        self.assertEqual(
            digest(json.loads(final["checkpoint"])["body"]["snapshot"]), plan["snapshot_digest"]
        )
        self.assertTrue(all(c.args[0] == "GET" for c in f.http.request.call_args_list))

    def test_changed_captured_base_cannot_overwrite_the_state(self):
        f, _, config, writer, event, plan, _, _, directory = self.transition()
        f.versions["versions"][0]["committed_at"] += 1
        with self.assertRaisesRegex(Denied, "authority_upgrade_captured_base_differ"):
            actor.upgrade_exchange(directory, config, writer, event, f.http, KEY, plan)
        self.assertEqual((directory / state_file.NAME).read_bytes(), f.blob)

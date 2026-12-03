import contextlib
import io
import json
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.pilot_cloud import check_task, run


class PilotTests(unittest.TestCase):
    def test_only_exact_enriched_jira_snapshot_is_admitted_and_repeat_retains_root(self):
        from test_epic_cloud import EpicCloudTests

        f = EpicCloudTests()
        f.setUp()
        try:
            root = f.state / "config"
            root.mkdir(parents=True)
            config = json.loads(Path("config/dev/mcp-pilot.json").read_text())
            config["recovery_store"]["owner"] = "aut_test"
            task = Task("jira", "123", config["repository"], "Pilot", "Exact owner context")
            policy = {
                "ticket": "PDF-16315",
                "jira_issue_id": "123",
                "task_digest": task.acceptance_digest,
                "allowed_paths": config["allowed_paths"],
            }
            (root / "settings.json").write_text(json.dumps(config))
            (root / "policy.json").write_text(json.dumps(policy))
            environ = {**f.environ, "ARANARIUM_STATE_DIR": str(f.state)}
            f.http.request.return_value = ({"status": "paused"}, None)
            with (
                patch("collegium_pipeline.pilot_cloud.person_run"),
                patch("collegium_pipeline.pilot_cloud.Checkpoints"),
                patch("collegium_pipeline.pilot_cloud.WriteAhead"),
                patch("collegium_pipeline.pilot_cloud.NativeGithubApp"),
                patch("collegium_pipeline.pilot_cloud.reconcile_existing"),
                patch("collegium_pipeline.manual_delivery.drive") as drive,
            ):
                values = []
                for operation in ("prepare", "start"):
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        run(
                            {"action": "mcp-pilot", "operation": operation, "task": asdict(task)},
                            root,
                            environ,
                            f.hooks,
                            f.http,
                        )
                    values.append(
                        json.loads(out.getvalue().split("COLLEGIUM_MCP_PILOT_RESULT=")[1])
                    )
                self.assertEqual(values[0]["run_id"], values[1]["run_id"])
                drive.assert_called_once()
                self.assertEqual(values[0]["state"], "queued")
                self.assertEqual(values[0]["workers"], [])
                self.assertFalse(values[0]["default_branch_publication_verified"])
                with self.assertRaises(PolicyError):
                    changed = Task(
                        "jira", "123", task.repository, task.title, "Different requirements"
                    )
                    check_task(changed, policy, config)
                self.assertTrue(all(c.args[0] == "GET" for c in f.http.request.call_args_list))
        finally:
            f.tearDown()
            f.doCleanups()

    def test_packaged_pilot_keeps_historical_profiles_and_limits_write_paths(self):
        from test_working_profile import WorkingProfileTests

        f = WorkingProfileTests()
        f.setUp()
        try:
            from collegium_pipeline.pilot_bundle import standalone

            project_bundle = f.root / "separate-project"
            repository = Path(__file__).resolve().parents[1]
            standalone(
                repository, repository / "config/dev", f.root, project_bundle, runtime_cutover=True
            )
            manifest = json.loads((project_bundle / "lap.yaml").read_text())
            pilot = next(
                a
                for a in manifest["automations"]
                if a["name"] == "pipeline-mcp-pilot-controller-v1"
            )
            self.assertEqual(pilot["start"], "paused")
            self.assertEqual(
                pilot["script"]["repositories"] if "repositories" in pilot["script"] else [], []
            )
            settings = json.loads((project_bundle / "mcp-pilot/settings.json").read_text())
            self.assertEqual(settings["repository"], "pdffiller/pdffiller-mcp")
            self.assertEqual(len(settings["allowed_paths"]), 3)
            self.assertFalse(settings["execution_enabled"])
            self.assertFalse(settings["broker_enabled"])
            workers = [a for a in manifest["agents"] if a["name"].startswith("pipeline-mcp-pilot-")]
            self.assertEqual(len(workers), 8)
            self.assertTrue(all(a["repositories"][0]["access"] == "read" for a in workers))
            historical = json.loads((f.root / "controller/working-settings.json").read_text())
            self.assertEqual(historical["repository"], "serhii-nochevnyi/collegium-pipeline")
        finally:
            f.tearDown()
            f.doCleanups()

    def test_qa_bundle_is_separate_and_keeps_npm_on_read_only_workers(self):
        from test_working_profile import WorkingProfileTests

        from collegium_pipeline.pilot_bundle import standalone

        f = WorkingProfileTests()
        f.setUp()
        try:
            repository = Path(__file__).resolve().parents[1]
            output = f.root / "qa"
            standalone(
                repository,
                repository / "config/dev/qa-pilot",
                f.root,
                output,
                namespace="qa",
                runtime_cutover=True,
            )
            manifest = json.loads((output / "lap.yaml").read_text())
            settings = json.loads((output / "mcp-pilot/settings.json").read_text())
            self.assertEqual(settings["repository"], "pdffiller/qa-pdffiller-tests")
            self.assertEqual(len(settings["allowed_paths"]), 6)
            self.assertTrue(settings["pr_draft"])
            self.assertTrue(all(a["start"] == "paused" for a in manifest["automations"]))
            carriers = [a for a in manifest["automations"] if a["name"].startswith("runtime-")]
            self.assertEqual(len(manifest["automations"]), 5 + len(carriers))
            for carrier in carriers:
                for grant in ("secrets", "variables", "repositories", "mcp_servers"):
                    self.assertEqual(carrier["script"][grant], [])
            for a in manifest["agents"]:
                self.assertEqual(a["repositories"][0]["access"], "read")
                self.assertEqual(a["vault_keys"], ["NPM_TOKEN"])
            for a in manifest["automations"]:
                if a["name"] == "pipeline-qa-registry-check-v1":
                    self.assertEqual(a["script"]["repositories"][0]["access"], "read")
                    continue
                self.assertNotIn("NPM_TOKEN", a["script"].get("secrets", []))
        finally:
            f.tearDown()
            f.doCleanups()

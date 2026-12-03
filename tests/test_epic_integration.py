"""Native action orchestration checkpoints semantic intent before App effects."""

import contextlib
import copy
import io
import unittest
from unittest.mock import Mock, patch

import test_epic_profile

from collegium_pipeline.credentials import DEV_SERVER
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_integration import Actions
from collegium_pipeline.epic_profile import settings
from collegium_pipeline.transport import RemoteError


class ActionTransport:
    def __init__(self, case):
        self.case = case
        self.applied = {}
        self.requests = []
        self.fail_reply = False

    def scope(self):
        return {"kind": "github_app"}

    def request(self, method, path, payload=None):
        self.requests.append((method, path, payload))
        if path.endswith("/lease"):
            return {"lease": None}, {}
        body = payload["body"]
        action_id = body["action_id"]
        self.case.assertEqual(body["purpose"], "observe" if method == "GET" else "write")
        if method == "GET":
            value = self.applied.get(action_id)
            return {"observed": value is not None, **(value or {})}, {}
        self.case.assertEqual(method, "EPIC_ACTION")
        self.case.assertTrue(self.case.checkpoints)
        self.case.assertFalse(self.case.fixture.f.journal.connection.in_transaction)
        self.case.assertEqual(self.case.checkpoints[-1]["payload"]["action_id"], action_id)
        from collegium_pipeline.domain import digest

        action = body["action"]
        head = action["target_head"] if action["kind"] == "ensure" else digest(action)[:40]
        ref = self.case.config["base_branch"]
        if action["kind"] == "refresh":
            ref = "collegium/" + body["children"][action["child_key"]]
        result = {"sha": head, "already_observed": True, "ref": ref}
        if action["kind"] == "probe":
            result = {
                "sha": action["head"],
                "ref": ref,
                "state": "closed" if action["operation"] == "close" else "open",
                "pr": {"number": 90, "node_id": "PR_probe"},
            }
        else:
            self.case.fixture.f.shared.refs[ref] = head
        self.applied[action_id] = result
        if self.fail_reply:
            raise RemoteError("Reply lost after native seed", unknown_outcome=True)
        return result, {}


class NativeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_epic_profile.EpicProfileTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        parent = {
            **f.parent,
            "server": DEV_SERVER,
            "broker_transport": "collegium_script",
            "project_id": "prj_" + "a" * 32,
            "recovery_store": {"owner": "aut_" + "b" * 32},
        }
        spec = {
            **f.spec,
            "schema_version": "epic-delivery/v2",
            "child_merges": "signed_integration",
            "integration_broker": {"automation_id": "aut_" + "3" * 32, "approved_digest": "c" * 64},
            "required_check_apps": {"test": "github-actions"},
        }
        self.config = {**settings(parent, spec), "execution_enabled": True, "broker_enabled": True}
        from collegium_pipeline.platform import agent_digest

        for binding in self.config["workers"].values():
            binding["project_id"] = self.config["project_id"]
            agent = f.f.http.agents[binding["agent_id"]]
            agent["project_id"] = self.config["project_id"]
            binding["approved_agent_digest"] = agent_digest(agent)

        def observed(packet, observation):
            f.f.scoped(packet, observation)
            observation["session"]["project_id"] = self.config["project_id"]

        f.f.http.mutate = observed
        f.f.config = self.config
        self.engine = f.f.new_engine()
        self.root = self.engine.admit(f.graph)["run_id"]
        self.identity = {
            "automation_id": parent["recovery_store"]["owner"],
            "run_id": "run_first",
            "attempt_id": "att_first",
        }
        self.checkpoints = []
        f.f.journal.before_effect = lambda operation: self.checkpoints.append(
            copy.deepcopy(operation)
        )
        self.actions = Actions(
            self.config, f.f.journal, f.f.http, self.root, "service-key", self.identity
        )
        self.transport = ActionTransport(self)
        self.actions.transport = self.transport

    def test_ready_waits_for_probe_closure_before_releasing_native_owner(self):
        from collegium_pipeline.epic_drive import drive

        doc = self.engine.load(self.root)
        doc.update(
            state="ready_for_acceptance",
            final_pr={"ci": {"state": "green"}},
            ci_probe={"state": "open"},
        )
        self.engine.save(self.root, doc)
        steps = []

        def settle(run):
            steps.append(run)
            current = self.engine.load(run)
            current["ci_probe"]["state"] = "closed"
            return self.engine.save(run, current)

        mailbox = Mock()
        mailbox.exchange.return_value = None
        with (
            patch.object(self.engine, "step", side_effect=settle),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = drive(
                self.engine,
                self.root,
                native_run="run_final",
                control=mailbox,
                pause=lambda _: None,
            )
        self.assertEqual(steps, [self.root])
        self.assertEqual(result["state"], "ready_for_acceptance")
        self.assertEqual(result["ci_probe"]["state"], "closed")
        self.assertEqual(self.fixture.f.http.created, 0)

    def test_proven_unstarted_retry_gets_current_attempt_write_authority(self):
        journal = self.fixture.f.journal
        original = journal.before_effect
        journal.before_effect = Mock(side_effect=RuntimeError("Checkpoint not committed"))
        from collegium_pipeline.store import CheckpointError

        with self.assertRaisesRegex(CheckpointError, "Checkpoint not committed"):
            self.actions.ensure(self.engine)
        journal.before_effect = original
        self.actions.identity = {**self.identity, "attempt_id": "att_second"}
        self.actions.ensure(self.engine)
        payloads = [p for m, _, p in self.transport.requests if m == "EPIC_ACTION"]
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["body"]["native_identity"]["attempt_id"], "att_second")

    def test_close_recovery_preserves_closed_probe_instead_of_replaying_cached_open_result(self):
        self.actions.ensure(self.engine)
        doc = self.engine.load(self.root)
        doc["nodes"]["A"]["native_merge"] = {"sha": self.fixture.f.base}
        self.engine.save(self.root, doc)
        opened = self.actions.probe(self.engine)
        doc = self.engine.load(self.root)
        doc.update(
            state="ready_for_acceptance",
            final_pr={"pr": {"number": 91, "node_id": "PR_final"}, "ci": {"state": "green"}},
        )
        self.engine.save(self.root, doc)
        core = self.actions.core(
            {
                "kind": "probe",
                "operation": "close",
                "head": self.fixture.f.base,
                "target_head": self.fixture.f.base,
                "pr": opened["pr"],
                "final_pr": doc["final_pr"]["pr"],
            }
        )
        self.actions.perform(core)  # Durable done, interrupted before epic-document update.
        self.assertEqual(self.engine.load(self.root)["ci_probe"]["state"], "open")
        # This fixture exercises close reconciliation, without real final publication.
        # The shared final-publication fixture checks its read-only CI revalidation.
        with (
            patch("collegium_pipeline.epic_integration.Actions", return_value=self.actions),
            patch(
                "collegium_pipeline.epic_final_pr.publish",
                side_effect=lambda engine, root, policy: {"run_id": root, **engine.load(root)},
            ) as publish,
        ):
            result = self.engine.step(self.root)
        publish.assert_called_once()
        self.assertEqual(result["state"], "ready_for_acceptance")
        self.assertEqual(result["ci_probe"]["state"], "closed")
        self.assertEqual(self.actions.probe(self.engine)["state"], "closed")
        self.assertEqual(self.engine.load(self.root)["ci_probe"]["state"], "closed")
        self.assertEqual(self.fixture.f.http.created, 0)
        self.assertEqual(sum(m == "EPIC_ACTION" for m, _, _ in self.transport.requests), 3)

    def test_recovered_close_completes_closing_state_without_another_write(self):
        from collegium_pipeline.domain import digest
        from collegium_pipeline.epic_profile import publication_policy

        self.actions.ensure(self.engine)
        doc = self.engine.load(self.root)
        doc["nodes"]["A"]["native_merge"] = {"sha": self.fixture.f.base}
        self.engine.save(self.root, doc)
        opened = self.actions.probe(self.engine)
        doc = self.engine.load(self.root)
        doc.update(state="closing_integration_probe", integration_head=self.fixture.f.base)
        policy = publication_policy(self.config, self.root, doc)
        doc["final_pr"] = {
            "pr": {"number": 91, "node_id": "PR_final"},
            "head": policy["head"],
            "target_head": policy["target_head"],
            "policy_digest": digest(policy),
            "ci": {"state": "green"},
        }
        self.engine.save(self.root, doc)
        core = self.actions.core(
            {
                "kind": "probe",
                "operation": "close",
                "head": policy["head"],
                "target_head": policy["target_head"],
                "pr": opened["pr"],
                "final_pr": doc["final_pr"]["pr"],
            }
        )
        self.actions.perform(core)  # Lost process before writing the closed epic document.
        writes = sum(m == "EPIC_ACTION" for m, _, _ in self.transport.requests)
        with (
            patch("collegium_pipeline.epic_integration.Actions", return_value=self.actions),
            patch(
                "collegium_pipeline.epic_final_pr.publish",
                side_effect=lambda engine, root, policy: {"run_id": root, **engine.load(root)},
            ) as publish,
        ):
            result = self.engine.step(self.root)
        publish.assert_called_once()
        self.assertEqual(result["state"], "ready_for_acceptance")
        self.assertEqual(result["ci_probe"]["state"], "closed")
        self.assertEqual(sum(m == "EPIC_ACTION" for m, _, _ in self.transport.requests), writes)

    def test_native_seed_is_checkpointed_and_repeat_uses_the_same_action(self):
        before = copy.deepcopy(self.engine.load(self.root))
        self.assertEqual(before["epic_publication"]["bootstrap"]["state"], "pending")
        self.assertEqual(self.fixture.f.http.created, 0)
        first = self.actions.ensure(self.engine)
        again = self.actions.ensure(self.engine)
        self.assertEqual(first, again)
        self.assertEqual(sum(m == "EPIC_ACTION" for m, _, _ in self.transport.requests), 1)
        self.assertEqual(
            self.engine.load(self.root)["epic_publication"]["bootstrap"]["state"], "ready"
        )
        self.assertEqual(self.fixture.f.http.created, 0)
        self.assertNotIn("graph", self.checkpoints[-1]["payload"])
        self.assertEqual(before["nodes"], self.engine.load(self.root)["nodes"])

    def test_lost_reply_is_observed_by_a_later_manual_owner_without_another_write(self):
        self.transport.fail_reply = True
        with self.assertRaises(RemoteError):
            self.actions.ensure(self.engine)
        current = Actions(
            self.config,
            self.fixture.f.journal,
            self.fixture.f.http,
            self.root,
            "service-key",
            {**self.identity, "run_id": "run_resume", "attempt_id": "att_resume"},
        )
        current.transport = self.transport
        synchronized = current.synchronize(self.engine)
        self.assertEqual(synchronized["epic_publication"]["bootstrap"]["state"], "ready")
        self.assertEqual(synchronized["native_head"], self.fixture.f.base)
        result = current.ensure(self.engine)
        self.assertEqual(result["sha"], self.fixture.f.base)
        self.assertEqual(sum(m == "EPIC_ACTION" for m, _, _ in self.transport.requests), 1)
        read = [
            p for m, path, p in self.transport.requests if m == "GET" and path.endswith("/observe")
        ][-1]
        self.assertEqual(read["body"]["native_identity"]["run_id"], "run_resume")
        self.assertEqual(self.fixture.f.http.created, 0)

    def test_unobserved_recovery_never_promotes_itself_to_a_write(self):
        action = self.actions.prepare_bootstrap(self.engine)
        with self.assertRaisesRegex(PolicyError, "observation only"):
            self.actions.perform(self.actions.core(action), observation_only=True)
        self.assertFalse(any(m == "EPIC_ACTION" for m, _, _ in self.transport.requests))
        self.assertEqual(self.fixture.f.http.created, 0)

    def test_refreshed_child_gets_fresh_quality_workers_without_consuming_a_repair(self):
        self.actions.ensure(self.engine)
        drivers = {}
        for name in ("A", "B"):
            child = self.engine.load(self.root)["nodes"][name]["run_id"]
            driver = self.engine.driver(child)
            original = driver.github.read

            def read(path="", original=original):
                value = original(path)
                if path.startswith("/pulls/"):
                    value["base"].update(
                        ref=self.config["base_branch"],
                        sha=self.fixture.f.base,
                    )
                return value

            driver.github.read = read
            self.engine.capacity.activate(child, self.root)
            for _ in range(35):
                state = driver.step(child, epic_owner=self.root, expected_base=self.fixture.f.base)
                if state["state"] == "ready_for_acceptance":
                    break
            self.assertEqual(state["state"], "ready_for_acceptance", state)
            drivers[name] = (child, driver)
        self.actions.merge("A")
        self.actions.synchronize(self.engine)
        base = self.engine.load(self.root)["native_head"]
        child, driver = drivers["B"]
        before = copy.deepcopy(driver._load(child))
        with patch("collegium_pipeline.epic_drive.observation_seconds", return_value=6600):
            refreshed = self.actions.refresh(self.engine, "B", base)
        deadlines = [
            e["data"]
            for e in self.engine.journal.events(child)
            if e["kind"] == "manual_delivery_deadline"
        ]
        self.assertEqual(deadlines[-1]["deadline"], driver.clock() + 6600)
        after = driver._load(child)
        self.assertEqual(after["state"], "validating")
        self.assertEqual(after["head"], refreshed["sha"])
        self.assertEqual(after["base"], base)
        self.assertEqual(after["candidate"], before["candidate"])
        self.assertEqual(after["repairs"], before["repairs"])
        self.assertEqual(after["cycle"], before["cycle"] + 1)
        self.assertIsNone(after["validation"])
        self.assertIsNone(after["review"])
        self.assertFalse(after["ci_green"])
        self.actions.synchronize(self.engine)
        self.actions.synchronize(self.engine)
        self.assertEqual(driver._load(child)["cycle"], after["cycle"])
        count = self.fixture.f.http.created
        driver.step(child, epic_owner=self.root, expected_base=base)
        self.assertEqual(self.fixture.f.http.created, count + 1)
        state = driver.step(child, epic_owner=self.root, expected_base=base)
        self.assertEqual(state["validation"]["revision"]["head"], refreshed["sha"])
        self.assertEqual(state["validation"]["revision"]["base"], base)

        for _ in range(20):
            state = driver.step(child, epic_owner=self.root, expected_base=base)
            if state["state"] == "ready_for_acceptance":
                break
        self.assertEqual(state["state"], "ready_for_acceptance", state)
        self.assertTrue(state["ci_green"])
        self.assertEqual(driver.github.read("/pulls/1")["base"]["sha"], self.fixture.f.base)
        observations = [
            e["data"]
            for e in self.fixture.f.journal.events(child)
            if e["kind"] == "native_pr_base_observed"
        ]
        self.assertTrue(observations)
        self.assertEqual(observations[-1]["sha"], base)

    def test_bundle_opt_in_preserves_legacy_profiles_and_fits_the_complete_code_limit(self):
        import json
        import runpy
        import shutil
        import tempfile
        from pathlib import Path

        from collegium_pipeline.config import load_config
        from collegium_pipeline.profile_bundle import unpack

        root = Path(__file__).resolve().parents[1]
        build = runpy.run_path(str(root / "scripts/build_bundle.py"))["build"]
        with tempfile.TemporaryDirectory() as folder:
            profiles = Path(folder) / "profiles"
            shutil.copytree(root / "config/dev", profiles)
            spec = json.loads((profiles / "epic-delivery.json").read_text())
            spec.update(
                schema_version="epic-delivery/v2",
                child_merges="signed_integration",
                integration_broker={
                    "automation_id": "aut_" + "3" * 32,
                    "approved_digest": "c" * 64,
                },
                required_check_apps={"quality": "github-actions"},
            )
            (profiles / "epic-native.json").write_text(json.dumps(spec))
            output = Path(folder) / "bundle"
            build(
                root / "config/dev/claude-service.json",
                root / "config/dev/integrations.json",
                output,
                profiles_dir=profiles,
                runtime_cutover=True,
            )
            manifest = json.loads((output / "lap.yaml").read_text())
            compiled = load_config(output / "controller/epic-native-settings.json")
            self.assertFalse(compiled["execution_enabled"] or compiled["broker_enabled"])
            self.assertEqual(compiled["epic_delivery"]["child_merges"], "signed_integration")
            profiles = unpack((output / "controller/profiles.b85").read_text())
            for name, text in profiles.items():
                self.assertEqual(text, (output / "controller" / name).read_text())
                source = root / ".github/lap/collegium-pipeline-dev/controller" / name
                if source.exists():
                    self.assertEqual(text, source.read_text())
            for automation in manifest["automations"]:
                self.assertEqual(automation["start"], "paused")
                if "script" in automation:
                    self.assertLessEqual(
                        sum((output / f).stat().st_size for f in automation["script"]["files"]),
                        256000,
                    )
            helper = next(
                a
                for a in manifest["automations"]
                if a["name"].startswith("pipeline-epic-integration-actions-")
            )
            self.assertEqual(helper["script"]["secrets"], ["PIPELINE_CONTROL_KEY"])
            self.assertEqual(
                helper["script"]["repositories"],
                [
                    {
                        "url": "https://github.com/" + compiled["repository"],
                        "connection": compiled["github_connection_id"],
                        "access": "contributor",
                    }
                ],
            )

    def test_new_native_effect_requires_the_current_paused_person_owner(self):
        # Import as the packaged helper does; no platform or repository requests.
        import sys
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        from epic_integration_broker import parent_checked

        action = self.actions.prepare_bootstrap(self.engine)
        body = self.actions._proof(self.actions.core(action))["body"]
        owner = {
            "project_id": self.config["project_id"],
            "status": "paused",
            "running_run_id": "run_first",
        }
        raw_graph = copy.deepcopy(self.fixture.graph)
        raw_graph["tickets"].reverse()
        native = {
            "id": "run_first",
            "automation_id": self.identity["automation_id"],
            "status": "running",
            "started_by": {"kind": "person"},
            "attempts": [{"id": "att_first", "n": 1, "status": "running"}],
            "item": {
                "source": "manual",
                "event": {
                    "type": "lap.automation.manual",
                    "data": {
                        "action": "epic",
                        "operation": "start",
                        "profile": "epic-native",
                        "graph": raw_graph,
                    },
                },
            },
        }
        http = Mock()
        http.request.side_effect = lambda method, path: (native if "/runs/" in path else owner, {})
        parent_checked(body, self.actions.policy, "service-key", http=http)
        native["attempts"][0]["status"] = "executor_lost"
        native["attempts"].append({"id": "att_second", "n": 2, "status": "running"})
        with self.assertRaisesRegex(ValueError, "current person-started"):
            parent_checked(body, self.actions.policy, "service-key", http=http)
        body["native_identity"] = {**self.identity, "attempt_id": "att_second"}
        parent_checked(body, self.actions.policy, "service-key", http=http)
        native["status"] = "succeeded"
        with self.assertRaisesRegex(ValueError, "current person-started"):
            parent_checked(body, self.actions.policy, "service-key", http=http)
        native["status"] = "running"
        owner["running_run_id"] = "run_other"
        with self.assertRaisesRegex(ValueError, "current person-started"):
            parent_checked(body, self.actions.policy, "service-key", http=http)

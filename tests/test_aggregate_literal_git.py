"""Actual Git and signed integration helper; platform/native endpoints are fixtures."""

import copy
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlparse

import test_aggregate_broker_write as grants
import test_aggregate_client_hold as source_fx
import test_epic_integration as literal
import test_epic_integration_broker as git_fx
import test_epic_profile as profile_fx
from test_checkpoint_delta import Rpc

from collegium_pipeline.domain import AdmissionHeld
from collegium_pipeline.epic_profile import integration_policy
from collegium_pipeline.native_broker import MARKER, ScriptTransport, binding_digest
from collegium_pipeline.recovery import Checkpoints, WriteAhead, recovery_profiles
from scripts import epic_integration_broker as helper
from scripts import native_github_broker as native
from scripts.aggregate import bindings, broker_http, broker_observation, controller, origin, writes

ROOT = Path(__file__).resolve().parents[1]


class LiteralGitTests(unittest.TestCase):
    fixture = grants.AggregateBrokerWriteTests.fixture
    permit = grants.AggregateBrokerWriteTests.permit
    setup_flow = grants.AggregateBrokerWriteTests.setup_flow

    def scenario(self):
        native_run = subprocess.run

        def policy():
            value = original_policy()
            value["write_slots"] = 3
            for ceiling in value["ceilings"].values():
                ceiling["writes"] = 8
            value["ceilings"]["epic:*"] = copy.deepcopy(value["ceilings"]["epic:E"])
            return value

        original_policy = source_fx.policy
        with (
            patch.object(source_fx, "policy", side_effect=policy),
            patch.object(
                source_fx,
                "Rpc",
                side_effect=lambda *a, **k: Rpc(*a, **{**k, "project": "prj_" + "e" * 32}),
            ),
        ):
            source, _, _, _, _, flow, _ = self.setup_flow()
        download = subprocess.run

        def process(args, *rest, **kwargs):
            target = native_run if str(args[0]) == "git" else download
            return target(args, *rest, **kwargs)

        self.enterContext(patch.object(subprocess, "run", side_effect=process))
        git = git_fx.IntegrationBrokerTests()
        git.setUp()
        self.addCleanup(git.doCleanups)
        store = Rpc(
            git.root / "control",
            owner=flow.client.native["automation_id"],
            project=flow.client.writer["project_id"],
        )
        source_setup = profile_fx.EpicProfileTests.setUp

        def parent_setup(value):
            source_setup(value)
            value.f.shared.refs["main"] = git.seed
            value.f.shared.refs.pop(value.spec["integration_branch"], None)
            for node in value.graph["tickets"]:
                node["paths"] = ["tests/" + node["key"] + ".py"]

        original_settings = literal.settings
        helper_id = "aut_" + "3" * 32
        resources = {}

        def settings(parent, spec):
            parent["allowed_paths"] = ["tests/"]
            parent["project_id"] = flow.client.writer["project_id"]
            parent["recovery_store"] = copy.deepcopy(store.config["recovery_store"])
            config = original_settings(parent, spec)
            config["github_connection_id"] = "app"
            config["required_checks"] = ["quality"]
            config["epic_delivery"]["required_check_apps"] = {"quality": "github-actions"}
            config["aggregate_admission"] = {
                "schema_version": "aggregate-source/v1",
                "authority_project": flow.client.binding["authority"]["project_id"],
                "policy": flow.client.policy,
                "budgets": {
                    "epic": {
                        "tokens": {"work": 60, "validation": 20, "review": 20},
                        "maximum": {"work": 20, "validation": 20, "review": 20},
                    }
                },
            }
            config["epic"]["integration_token_reserve"] = 100
            policy = integration_policy(config)
            files = {
                "epic_integration_broker.py": (
                    ROOT / "scripts/epic_integration_broker.py"
                ).read_text(),
                "native_github_broker.py": (ROOT / "scripts/native_github_broker.py").read_text(),
                "collegium_pipeline/__init__.py": '"""Pinned native integration support."""\n',
                "collegium_pipeline/epic_integration_contract.py": (
                    ROOT / "src/collegium_pipeline/epic_integration_contract.py"
                ).read_text(),
                "collegium_pipeline/transport.py": (
                    ROOT / "src/collegium_pipeline/transport.py"
                ).read_text(),
                "integration_scope.json": json.dumps(policy, sort_keys=True),
                "broker_scope.json": json.dumps(
                    {k: config[k] for k in ("repository", "base_branch", "allowed_paths")},
                    sort_keys=True,
                ),
            }
            row = {
                "id": helper_id,
                "project_id": config["project_id"],
                "status": "paused",
                "triggers": [],
                "target": {
                    "kind": "script",
                    "command": "python3 epic_integration_broker.py",
                    "secrets": ["project/PIPELINE_CONTROL_KEY"],
                    "variables": [],
                    "mcp_servers": [],
                    "repositories": [
                        {
                            "type": "github_repository",
                            "url": "https://github.com/owner/repo",
                            "connection": "app",
                            "access": "contributor",
                        }
                    ],
                },
            }
            code = {"current": {"version": 1, "files": files}}
            config["epic_delivery"]["integration_broker"] = {
                "automation_id": helper_id,
                "approved_digest": binding_digest(row, code),
            }
            resources.update(policy=policy, row=row, code=code)
            return config

        case = literal.NativeIntegrationTests()
        with (
            patch.object(profile_fx.EpicProfileTests, "setUp", parent_setup),
            patch.object(literal, "settings", side_effect=settings),
        ):
            case.setUp()
        self.addCleanup(case.doCleanups)
        config, journal = case.config, case.fixture.f.journal
        admitted = case.engine.load(case.root)
        git.children = {k: n["run_id"] for k, n in admitted["nodes"].items()}
        git.branch = config["base_branch"]
        identity = copy.deepcopy(flow.client.native)
        row = {
            "id": identity["automation_id"],
            "project_id": config["project_id"],
            "status": "paused",
            "running_run_id": identity["run_id"],
            "target": {"kind": "script"},
            "triggers": [],
            "limits": {},
        }
        code = {
            "current": {
                "version": 1,
                "files": {"controller.py": "literal integration source fixture"},
            }
        }
        run = {
            "id": identity["run_id"],
            "automation_id": identity["automation_id"],
            "status": "running",
            "code_ref": "v1",
            "started_by": {"kind": "person"},
            "attempts": [{"id": identity["attempt_id"], "n": 1, "status": "running"}],
            "item": {
                "source": "manual",
                "event": {
                    "type": "lap.automation.manual",
                    "data": {
                        "action": "epic",
                        "profile": "epic-native",
                        "operation": "start",
                        "graph": case.engine.load(case.root)["graph"],
                    },
                },
            },
        }
        rows, mutations = {}, []
        owner = "/api/automations/" + identity["automation_id"]
        integration = "/api/automations/" + helper_id
        authority = "/api/automations/" + flow.client.binding["authority"]["automation_id"]

        class Gateway:
            origin, headers = source.http.origin, source.http.headers

            def request(self, method, path, payload=None):
                if path.startswith(authority):
                    return (
                        flow.access.request(method, path, payload)
                        if payload is not None
                        else flow.access.request(method, path)
                    )
                if path == owner:
                    return row, {}
                if path == owner + "/code":
                    return code, {}
                if path == owner + "/runs/" + identity["run_id"]:
                    return run, {}
                if path.endswith("/github-connections"):
                    return {"connections": [{"id": "app", "kind": "github_app"}]}, {}
                if path == integration:
                    return resources["row"], {}
                if path.startswith(integration + "/code"):
                    return resources["code"], {}
                if path == integration + "/run":
                    request = native.decode_request(payload["data"])
                    directory = git.root / "helper-code"
                    directory.mkdir(exist_ok=True)
                    for name, text in resources["code"]["current"]["files"].items():
                        target = directory / name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(text)
                    previous_cwd = Path.cwd()
                    repository = helper.repository

                    def provider(method, path, payload=None):
                        prefix = "/repos/owner/repo/pulls"
                        if method == "POST" and path == prefix:
                            number = max(git.prs, default=0) + 1
                            pr = {
                                **payload,
                                "number": number,
                                "node_id": "PR_probe_" + str(number),
                                "state": "open",
                                "merged": False,
                                "head": {
                                    "ref": payload["head"],
                                    "repo": {"id": 123},
                                    "sha": git.read(
                                        "/repos/owner/repo/git/ref/heads/" + payload["head"]
                                    )["object"]["sha"],
                                },
                                "base": {
                                    "ref": payload["base"],
                                    "repo": {"id": 123},
                                    "sha": git.seed,
                                },
                            }
                            git.prs[number] = pr
                            return 201, pr
                        if method != "GET":
                            raise AssertionError("Unexpected provider mutation")
                        if path.startswith(prefix + "?"):
                            query = parse_qs(urlparse(path).query)
                            return 200, [
                                pr
                                for pr in git.prs.values()
                                if pr["head"]["ref"] == query["head"][0].split(":", 1)[-1]
                                and pr["base"]["ref"] == query["base"][0]
                                and (
                                    query.get("state", ["open"])[0] == "all"
                                    or pr["state"] == query["state"][0]
                                )
                            ]
                        try:
                            return 200, git.read(unquote(path))
                        except IndexError:
                            return 404, {}

                    try:
                        os.chdir(directory)
                        with (
                            patch.dict(
                                os.environ,
                                {
                                    "ARANARIUM_STATE_DIR": str(git.state),
                                    "PIPELINE_CONTROL_KEY": store.key,
                                },
                            ),
                            patch.object(helper, "JsonHttp", return_value=self),
                            patch.object(
                                helper,
                                "repository",
                                side_effect=lambda policy, body, remote=None: repository(
                                    policy, body, str(git.remote)
                                ),
                            ),
                            patch.object(helper.native, "http_request", side_effect=provider),
                        ):
                            status, result = helper.execute(
                                json.loads(
                                    resources["code"]["current"]["files"]["broker_scope.json"]
                                ),
                                request,
                            )
                    finally:
                        os.chdir(previous_cwd)
                    rid = "run_literal_" + str(len(rows))
                    rows[rid] = {
                        "id": rid,
                        "automation_id": helper_id,
                        "code_ref": "v1",
                        "status": "succeeded",
                        "output_cut": False,
                        "item": {"event": {"data": payload["data"]}},
                        "output_tail": MARKER
                        + json.dumps(
                            {
                                "request_digest": native.identity(request),
                                "status": status,
                                "body": result,
                            }
                        ),
                    }
                    if request["method"] != "GET":
                        mutations.append(copy.deepcopy(request))
                    return {"run": {"id": rid}}, {}
                if path.startswith(integration + "/runs/"):
                    return rows[path.rsplit("/", 1)[1]], {}
                return store.request(method, path, payload)

        gateway = Gateway()
        self.enterContext(patch.object(broker_http, "JsonHttp", return_value=gateway))
        journal.before_effect = WriteAhead(
            config,
            journal,
            case.engine.artifacts.directory,
            Checkpoints(config, gateway, store.key),
            identity,
            profiles=recovery_profiles(case.fixture.f.fixture.config, config),
        ).save
        context = controller.configure(
            config,
            journal,
            {
                bindings.VARIABLE: json.dumps(flow.client.binding),
                controller.SOURCE_VARIABLE: json.dumps(
                    {
                        "schema_version": "aggregate-source-pin/v1",
                        "project_id": config["project_id"],
                        "automation_id": identity["automation_id"],
                        "approved_digest": origin.binding_digest(row, code),
                        "policy_digest": flow.client.binding["policy_digest"],
                    }
                ),
            },
            gateway,
            identity,
            control_key=store.key,
            artifacts=case.engine.artifacts,
        )
        actions = case.actions
        actions.http, actions.identity, actions.key, actions.artifacts = (
            gateway,
            identity,
            store.key,
            case.engine.artifacts,
        )
        actions.transport = ScriptTransport(
            {**config, "native_broker": config["epic_delivery"]["integration_broker"]},
            gateway,
            journal,
            case.root,
            control_key=True,
        )
        self.authority = source
        self.case, self.git, self.context, self.actions, self.journal, self.mutations = (
            case,
            git,
            context,
            actions,
            journal,
            mutations,
        )

    def test_literal_bootstrap_consumes_one_root_write_and_repeats(self):
        self.scenario()
        for _ in range(32):
            try:
                result = self.actions.ensure(self.case.engine)
                break
            except AdmissionHeld:
                continue
        else:
            self.fail("No admitted literal bootstrap")
        for _ in range(12):
            if writes.flush(self.context.flow, self.case.root)["state"] == "ready":
                break
        else:
            self.fail("No literal settlement ACK")
        self.assertEqual(result["sha"], self.git.seed)
        self.assertEqual(len(self.mutations), 1)
        self.assertEqual(self.actions.ensure(self.case.engine), result)
        self.assertEqual(len(self.mutations), 1)
        self.assertEqual(
            sum(
                e["kind"] == "aggregate_permit_consumed"
                for e in self.journal.events(self.case.root)
            ),
            1,
        )

    def test_literal_original_effect_recovers_without_controller_or_duplicate_write(self):
        self.scenario()
        original = broker_observation.verify
        interrupted = []

        def observe(config, journal, transport, operation, *args, **kwargs):
            if operation["operation"] == "epic_integration" and not interrupted:
                interrupted.append(copy.deepcopy(operation))
                raise RuntimeError("fixture interrupted after original helper response")
            return original(config, journal, transport, operation, *args, **kwargs)

        with patch.object(broker_observation, "verify", side_effect=observe):
            with self.assertRaises(RuntimeError):
                for _ in range(32):
                    try:
                        self.actions.ensure(self.case.engine)
                        self.fail("Expected interruption")
                    except AdmissionHeld:
                        continue
        self.assertEqual(len(self.mutations), 1)
        before = copy.deepcopy(self.journal.events(self.case.root))
        self.journal.aggregate_native_controller = None
        for _ in range(2):
            with patch.dict(os.environ, {}, clear=True):
                from collegium_pipeline.epic_integration import reconcile

                result = reconcile(
                    self.case.config,
                    self.journal,
                    self.actions.http,
                    interrupted[0],
                    control_key=self.actions.key,
                    artifacts=self.case.engine.artifacts,
                )
            self.assertEqual(result, {"ref": self.case.config["base_branch"], "sha": self.git.seed})
        self.assertEqual(self.journal.events(self.case.root), before)
        self.assertEqual(len(self.mutations), 1)
        self.journal.aggregate_native_controller = self.context
        result = self.actions.ensure(self.case.engine)
        self.assertEqual(result["sha"], self.git.seed)
        self.assertEqual(len(self.mutations), 1)
        for _ in range(12):
            if writes.flush(self.context.flow, self.case.root)["state"] == "ready":
                break
        else:
            self.fail("No recovery settlement ACK")
        self.assertEqual(
            sum(
                e["kind"] == "aggregate_permit_consumed"
                for e in self.journal.events(self.case.root)
            ),
            1,
        )

    def test_literal_public_refusal_observation_is_readonly(self):
        self.scenario()
        original = helper.execute

        def refused(scope, request):
            if request["method"] == "EPIC_ACTION":
                return 400, {"code": "broker_pre_effect_refused", "effect_not_started": True}
            return original(scope, request)

        with patch.object(helper, "execute", side_effect=refused):
            for _ in range(32):
                try:
                    self.actions.ensure(self.case.engine)
                except AdmissionHeld:
                    continue
                except Exception:
                    if self.mutations:
                        break
                    raise
                self.fail("Expected fixture helper refusal")
            else:
                self.fail("No helper dispatch")
        operation = [
            e["data"]["operation"]
            for e in self.journal.events(self.case.root)
            if e["kind"] == "effect_attempt"
            and e["data"]["operation"].get("operation") == "epic_integration"
        ][-1]
        before = copy.deepcopy(self.journal.events(self.case.root))
        self.journal.aggregate_native_controller = None
        from collegium_pipeline.epic_integration import reconcile

        for _ in range(2):
            with patch.dict(os.environ, {}, clear=True):
                result = reconcile(
                    self.case.config,
                    self.journal,
                    self.actions.http,
                    operation,
                    control_key=self.actions.key,
                    artifacts=self.case.engine.artifacts,
                )
            self.assertTrue(result["not_started"])
            self.assertEqual(result["key"], operation["key"])
        self.assertEqual(before, self.journal.events(self.case.root))
        self.assertEqual(len(self.mutations), 1)

    def test_literal_child_merge_and_probe_share_the_canonical_root_budget(self):
        self.scenario()

        def finish(call):
            for _ in range(32):
                try:
                    return call()
                except AdmissionHeld:
                    continue
            self.fail("No admitted literal write")

        finish(lambda: self.actions.ensure(self.case.engine))
        head = self.git.child(
            "A"
        )  # Existing reviewed child is this integration-only fixture's precondition.
        doc = self.actions.document()
        node = next(n for n in doc["graph"]["tickets"] if n["key"] == "A")
        from collegium_pipeline.domain import digest

        revision = {
            "head": head,
            "base": self.git.seed,
            "config_digest": digest(self.case.config),
            "acceptance_digest": digest(node["task"]),
        }
        delivery = {
            "state": "ready_for_acceptance",
            "cycle": 0,
            "head": head,
            "base": self.git.seed,
            "ci_green": True,
            "pr": {"number": 1, "node_id": self.git.prs[1]["node_id"]},
            **{
                stage: {
                    "revision": revision,
                    "verdict": "pass",
                    "session_id": "ses_fixture_" + stage,
                }
                for stage in ("validation", "review")
            },
        }
        self.case.engine.driver(self.git.children["A"])._save(self.git.children["A"], delivery)
        merged = finish(lambda: self.actions.merge("A"))
        self.actions.synchronize(self.case.engine)
        probe = finish(lambda: self.actions.probe(self.case.engine))
        self.assertEqual(probe["sha"], merged["sha"])
        self.assertTrue(self.git.prs[probe["pr"]["number"]]["draft"])
        before = len(self.mutations)
        self.assertEqual(self.actions.merge("A"), merged)
        self.assertEqual(self.actions.probe(self.case.engine), probe)
        self.assertEqual(len(self.mutations), before)
        self.assertEqual(len(self.mutations), 3)
        for _ in range(12):
            if writes.flush(self.context.flow, self.case.root)["state"] == "ready":
                break
        else:
            self.fail("No combined literal settlement ACK")
        self.assertEqual(
            sum(
                e["kind"] == "aggregate_permit_consumed"
                for e in self.journal.events(self.case.root)
            ),
            3,
        )
        parents = self.git.git(
            "--git-dir", str(self.git.remote), "show", "-s", "--format=%P", merged["sha"]
        ).split()
        self.assertEqual(parents, [self.git.seed, head])

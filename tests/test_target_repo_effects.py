"""Repository helper identity and typed probe effects preserve provider fences."""

import copy
import unittest

import test_target_probe
import test_target_repo

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import target_repo_authority as authority
from collegium_pipeline import target_repo_probe
from collegium_pipeline.native_broker import binding_digest, encode_request


class HelperIdentityTests(unittest.TestCase):
    def setUp(self):
        self.f = test_target_repo.RepositoryTargetTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        wire, _, parent = self.f.owner_case()
        self.parent = parent
        self.identity = {
            "automation_id": "aut_" + "9" * 32,
            "run_id": "run_" + "7" * 32,
            "attempt_id": "att_" + "8" * 32,
        }
        self.row = {
            "id": self.identity["automation_id"],
            "project_id": self.f.ceiling["namespace"]["project_id"],
            "status": "paused",
            "running_run_id": self.identity["run_id"],
            "target": {"kind": "script", "command": "python target.py"},
            "triggers": [],
        }
        self.code = {"current": {"version": 1, "files": {"target.py": "reviewed helper"}}}
        cap = copy.deepcopy(wire["capability"]["body"])
        cap["grant"]["helper_binding"]["approved_digest"] = binding_digest(self.row, self.code)
        self.wire = authority.request(
            contract.signed(cap, self.f.key),
            wire["request"],
            "target",
            parent.run["item"]["event"]["data"],
            self.f.ceiling,
            self.f.key,
        )
        self.request = {
            "method": "TARGET_REPO_REVISION",
            "path": "/repos/owner/repo/epic-target-repo",
            "payload": self.wire,
        }
        self.run = {
            "id": self.identity["run_id"],
            "automation_id": self.identity["automation_id"],
            "status": "running",
            "code_ref": "v1",
            "attempts": [{"id": self.identity["attempt_id"], "status": "running"}],
            "item": {
                "source": "manual",
                "event": {"type": "lap.automation.manual", "data": encode_request(self.request)},
            },
        }

    def request_http(self, method, path, payload=None):
        self.assertEqual((method, payload), ("GET", None))
        prefix = "/api/automations/" + self.identity["automation_id"]
        return copy.deepcopy(
            {
                prefix: self.row,
                prefix + "/code": self.code,
                prefix + "/runs/" + self.identity["run_id"]: self.run,
            }[path]
        ), {}

    def check(self):
        import native_github_broker as native

        class Http:
            request = staticmethod(self.request_http)

        return authority.helper_checked(
            self.wire,
            self.f.ceiling,
            self.f.key,
            Http(),
            self.identity,
            self.request,
            native.decode_request,
        )

    def test_exact_executing_helper_and_event_are_required(self):
        self.check()
        self.run["code_ref"] = "v0"
        with self.assertRaisesRegex(ValueError, "frozen grant"):
            self.check()
        self.run["code_ref"] = "v1"
        self.run["item"]["event"]["data"] = encode_request({**self.request, "method": "GET"})
        with self.assertRaisesRegex(ValueError, "current helper attempt"):
            self.check()

    def test_changed_installed_code_cannot_use_original_grant(self):
        self.code["current"]["files"]["target.py"] = "changed helper"
        with self.assertRaisesRegex(ValueError, "frozen grant"):
            self.check()

    def test_owner_lost_while_queued_returns_proven_no_effect(self):
        import tempfile
        from pathlib import Path

        import epic_target_repo_entry as entry

        self.parent.owner["running_run_id"] = None
        fixture = self

        class Http:
            def request(self, method, path, payload=None):
                if path.startswith("/api/automations/" + fixture.identity["automation_id"]):
                    return fixture.request_http(method, path, payload)
                return fixture.parent.request(method, path, payload)

        def no_repository_access(*args, **kwargs):
            raise AssertionError("No GitHub effect or read should precede owner authorization")

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(entry.native.PreEffectRefused):
                entry.handle(
                    self.f.ceiling,
                    self.request,
                    temporary,
                    self.f.key,
                    Http(),
                    self.identity,
                    read=no_repository_access,
                    write=no_repository_access,
                    now=lambda: 1001,
                )
            self.assertEqual(list(Path(temporary).iterdir()), [])


class RepositoryProbeEffectTests(unittest.TestCase):
    def setUp(self):
        self.f = test_target_probe.TargetProbeTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.checks = 0

    def gate(self):
        self.checks += 1

    def apply(self, purpose="write", gate=None):
        f = self.f
        return target_repo_probe.apply(
            f.frame(purpose),
            f.policy,
            f.f.policy,
            f.f.rpc.key,
            f.f.http,
            f.read,
            f.write,
            owner_check=gate or self.gate,
            now=lambda: 101,
        )

    def test_exact_green_final_pr_closes_once_and_observes(self):
        self.assertIsNone(self.apply("observe"))
        self.f.final_ci = False
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual(self.f.writes, [])
        self.f.final_ci = True
        result = self.apply()
        self.assertEqual(result["state"], "closed")
        self.assertEqual(self.apply("observe"), result)
        self.assertEqual(self.apply(), result)
        self.assertEqual(len(self.f.writes), 1)
        self.assertGreaterEqual(self.checks, 5)

    def test_owner_rechecked_immediately_before_patch(self):
        def gate():
            self.checks += 1
            if self.checks == 2:
                raise ValueError("owner no longer exclusive")

        with self.assertRaisesRegex(ValueError, "no longer exclusive"):
            self.apply(gate=gate)
        self.assertEqual(self.f.writes, [])

    def test_closed_original_probe_observes_after_provider_base_projection_advances(self):
        self.assertEqual(self.apply()["state"], "closed")
        self.f.probe["base"]["sha"] = "d" * 40
        self.assertEqual(self.apply("observe")["state"], "closed")
        self.assertEqual(len(self.f.writes), 1)
        self.f.probe["head"]["sha"] = "0" * 40
        with self.assertRaisesRegex(ValueError, "exact adopted revision"):
            self.apply("observe")
        self.assertEqual(len(self.f.writes), 1)


class RepositoryPackageTests(unittest.TestCase):
    def test_isolated_package_imports_and_preserves_legacy_sources(self):
        import os
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        from collegium_pipeline import target_package, target_repo_package

        fixture = test_target_repo.RepositoryTargetTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        source = Path(__file__).resolve().parents[1]
        _, _, cap = fixture.admitted("-repo-package", 101)
        from collegium_pipeline import target_repo

        literal, probe = target_repo.literal_policies(cap, fixture.ceiling, fixture.key)
        old = target_package.files(source, literal, probe_policy=probe)
        package = target_repo_package.files(source, fixture.ceiling)
        self.assertLess(sum(len(v.encode()) for v in package.values()), 256000)
        for name, value in old.items():
            relative = name.removeprefix("epic-target/")
            if relative.endswith(".py") and relative != "collegium_pipeline/__init__.py":
                self.assertEqual(package["epic-target-repo/" + relative], value)
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            for name, text in package.items():
                path = base / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    "import sys; sys.path.insert(0, '.'); import epic_target_repo_entry",
                ],
                cwd=base / "epic-target-repo",
                check=True,
                capture_output=True,
                env={k: v for k, v in os.environ.items() if not k.startswith("PYTHON")},
            )
        body = target_repo_package.automation(source, fixture.ceiling, "ghc_test", "repo-target")
        self.assertEqual(body["status"], "paused")
        self.assertEqual(body["code"]["files"], package)


class RepositoryTransportTests(unittest.TestCase):
    def test_exact_package_scope_and_no_generic_routes(self):
        import json
        from pathlib import Path

        from collegium_pipeline import target_repo_package
        from collegium_pipeline.domain import PolicyError
        from collegium_pipeline.epic_templates import Template
        from collegium_pipeline.target_repo_transport import Transport

        fixture = test_target_repo.RepositoryTargetTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        source = Path(__file__).resolve().parents[1]
        body = target_repo_package.automation(source, fixture.ceiling, "ghc_test", "repo-target")
        row = {
            "id": "aut_" + "9" * 32,
            "project_id": body["project_id"],
            "status": "paused",
            "triggers": body["triggers"],
            "target": {
                "kind": "script",
                "secrets": body["secrets"],
                "repositories": body["repositories"],
                "command": body["command"],
                "variables": [],
                "mcp_servers": [],
            },
        }
        code = {"current": {"files": body["code"]["files"]}}
        definition = copy.deepcopy(fixture.f.definition)
        definition["execution"]["target_policy"] = {
            "schema_version": "epic-target-grant/v1",
            "mode": "disjoint_once",
            "max_advances": 1,
            "ceiling_digest": contract.identity(fixture.ceiling),
            "helper_binding": {
                "automation_id": row["id"],
                "approved_digest": binding_digest(row, code),
            },
        }
        fixture.f.parent["github_connection_id"] = "ghc_test"
        fixture.f.template = Template(fixture.f.parent, definition)
        engine, root, cap = fixture.admitted("-repo-transport", 111)
        prefix = "/api/automations/" + row["id"]
        answers = {
            prefix: row,
            prefix + "/code": code,
            "/api/projects/" + body["project_id"] + "/github-connections": {
                "connections": [{"id": engine.config["github_connection_id"], "kind": "github_app"}]
            },
        }
        # Use the actual installed connection field, not a second implicit grant.
        row["target"]["repositories"][0]["connection"] = engine.config["github_connection_id"]
        if engine.config["github_connection_id"] != "ghc_test":
            self.fail("Fixture connection changed: rebuild the admitted grant before use")

        class Http:
            def request(self, method, path, payload=None):
                if method != "GET" or payload is not None:
                    raise AssertionError("Scope checks must be read only")
                return copy.deepcopy(answers[path]), {}

        transport = Transport(
            engine.config, Http(), engine.journal, root, fixture.key, fixture.ceiling, cap
        )
        self.assertEqual(transport.scope()["kind"], "github_app")
        with self.assertRaisesRegex(PolicyError, "four typed routes"):
            transport.request("POST", "/repos/owner/repo/pulls", {})
        with self.assertRaisesRegex(PolicyError, "four typed routes"):
            transport.request("GET", "/repos/owner/repo/pulls/1")
        code["current"]["files"]["epic-target-repo/target_repo_scope.json"] = json.dumps({})
        with self.assertRaisesRegex(PolicyError, "frozen grant"):
            transport.scope()

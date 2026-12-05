import copy
import unittest
from dataclasses import asdict
from unittest.mock import Mock

import test_epics

from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import PolicyError, Task, digest
from collegium_pipeline.epic_profile import (
    checked,
    publication_policy,
    reconcile_publication,
    settings,
)
from collegium_pipeline.epics import graph_checked
from collegium_pipeline.operator import event_for
from collegium_pipeline.recovery import recovery_profiles, resolve_recovery_profile


class EpicProfileTests(unittest.TestCase):
    def setUp(self):
        self.f = test_epics.EpicTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.parent = {
            **self.f.config,
            "execution_enabled": False,
            "broker_enabled": False,
            "native_broker": {"automation_id": "aut_" + "1" * 32, "approved_digest": "a" * 64},
        }
        self.spec = {
            "schema_version": "epic-delivery/v1",
            "repository": "owner/repo",
            "repository_id": 123,
            "strategy": "integration_branch",
            "integration_branch": "collegium-integration/11111111-1111-4111-8111-111111111111",
            "final_branch": "main",
            "child_target": "reviewed_pr",
            "child_merges": "external_reviewed",
            "final_target": "reviewed_pr",
            "native_broker": {"automation_id": "aut_" + "2" * 32, "approved_digest": "b" * 64},
            "final_broker": self.parent["native_broker"],
        }
        self.config = settings(self.parent, self.spec)
        self.f.config = self.config
        self.f.shared.refs[self.spec["integration_branch"]] = self.f.base
        self.engine = self.f.new_engine()
        self.graph = copy.deepcopy(self.f.graph)
        self.graph["strategy"] = "integration_branch"
        self.graph["epic"] = asdict(
            Task("text", "reusable-epic", "owner/repo", "Reusable graph", "Any permitted graph")
        )
        for i, node in enumerate(self.graph["tickets"]):
            node["task"] = asdict(
                Task("text", "reusable-" + str(i), "owner/repo", node["key"], "Deliver")
            )

    def test_explicit_strategy_and_broker_pins_do_not_change_parent(self):
        self.assertEqual(self.parent["base_branch"], "main")
        self.assertEqual(self.parent["native_broker"], self.spec["final_broker"])
        graph_checked(self.graph, self.config)
        with self.assertRaisesRegex(PolicyError, "strategy"):
            graph_checked(self.graph, self.parent)
        for key, value in [
            ("child_merges", "automatic"),
            ("final_target", "merged"),
            ("repository", "other/repo"),
            ("integration_branch", "main"),
        ]:
            with self.subTest(key=key), self.assertRaises(PolicyError):
                checked({**self.spec, key: value}, self.parent)

    def test_nonfixture_graph_admission_freezes_real_destination_and_repeats_once(self):
        root = self.engine.admit(self.graph)["run_id"]
        doc = self.engine.load(root)
        self.assertEqual(self.engine.admit(self.graph)["run_id"], root)
        self.assertEqual(doc["epic_publication"]["target_head"], self.f.base)
        self.assertEqual(doc["epic_publication"]["profile_digest"], digest(self.spec))
        self.assertEqual(doc["graph_digest"], doc["epic_publication"]["graph_digest"])
        self.assertEqual(len(doc["nodes"]), 3)
        self.assertEqual(self.f.http.created, 0)
        self.assertEqual(self.f.shared.writes, [])
        self.assertEqual(
            publication_policy(self.config, root, doc)["native_broker"],
            self.parent["native_broker"],
        )

    def test_completed_literal_epic_selects_its_frozen_final_broker_for_recovery(self):
        from collegium_pipeline.aggregate_recovery import _publication_profile

        root = self.engine.admit(self.graph)["run_id"]
        self.assertNotIn("epic_origin", self.config)
        before = copy.deepcopy(self.config)
        actual = _publication_profile(self.config, self.f.journal, root, None)
        self.assertEqual(actual["native_broker"], self.spec["final_broker"])
        self.assertEqual(actual["base_branch"], self.spec["final_branch"])
        self.assertTrue(actual["broker_enabled"])
        self.assertEqual(self.config, before)
        child = self.f.journal.admit(
            Task(**self.graph["tickets"][0]["task"]), config_digest(self.config)
        )
        self.assertEqual(_publication_profile(self.config, self.f.journal, child, None), before)

    def test_literal_final_read_tail_uses_the_original_final_helper_without_dispatch(self):
        self.check_literal_final_read_tail()

    def test_warm_final_read_retains_its_original_byte_identical_code_revision(self):
        self.check_literal_final_read_tail(revised=True)

    def test_queued_final_read_recovers_without_a_started_receipt_or_another_dispatch(self):
        self.check_literal_final_read_tail(queued=True)

    def test_malformed_final_read_returns_a_typed_recovery_error(self):
        self.check_literal_final_read_tail(malformed=True)

    def check_literal_final_read_tail(self, *, revised=False, queued=False, malformed=False):
        from types import SimpleNamespace

        from test_native_broker import PlatformFixture

        from collegium_pipeline.aggregate_recovery import _read_helper_tails
        from collegium_pipeline.epic_profile import publication_config
        from collegium_pipeline.native_broker import ScriptTransport, binding_digest
        from collegium_pipeline.transport import RemoteError

        self.config.update(broker_transport="collegium_script", github_connection_id="app")
        preview = {
            **self.config,
            "base_branch": self.spec["final_branch"],
            "native_broker": self.spec["final_broker"],
        }
        native = PlatformFixture(preview)
        native.row["project_id"] = self.config["project_id"]
        native.code["current"]["version"] = 1
        self.spec["final_broker"]["approved_digest"] = binding_digest(native.row, native.code)
        root = self.engine.admit(self.graph)["run_id"]
        doc = self.engine.load(root)
        policy = publication_policy(self.config, root, doc)
        doc["final_pr"] = {
            "policy_digest": digest(policy),
            "head": policy["head"],
            "target_head": policy["target_head"],
        }
        self.engine.save(root, doc)
        actual = publication_config(self.config, policy)
        path = "/api/automations/" + self.spec["final_broker"]["automation_id"]

        historical = {}
        queue_id = "itm_1796253264547000001_abcdefabcdef"

        def request(method, url, payload=None):
            if url == path + "/code?version=1":
                files = copy.deepcopy(native.code["current"]["files"])
                if historical.get("wrong_files"):
                    files["unapproved.py"] = "different code"
                return {"current": {"version": 1, "files": files}}, {}
            if url.startswith("/api/automations/") and not url.startswith(path):
                raise RemoteError("Read belongs to another pinned helper", status=404)
            if url == path + "/runs?limit=100":
                return {"runs": [{"id": "1", "item_id": queue_id}]}, {}
            row, headers = native.request(method, url, payload)
            if queued and method == "POST":
                return {"run": None, "item": {"id": queue_id}}, headers
            if "/runs/" in url:
                rid = url.rsplit("/", 1)[1]
                row.update(
                    id=rid,
                    automation_id=self.spec["final_broker"]["automation_id"],
                    code_ref="v1",
                    item_id=queue_id if queued else None,
                    item={
                        "id": queue_id if queued else None,
                        "event": {"data": native.requests[rid]},
                    },
                )
                if historical.get("malformed"):
                    from collegium_pipeline.native_broker import MARKER

                    row["output_tail"] = MARKER + "{"
            return row, headers

        http = SimpleNamespace(request=request)
        sequence = self.f.journal.connection.execute("SELECT MAX(sequence) FROM events").fetchone()[
            0
        ]
        native.reply = {"ref": "refs/heads/main", "object": {"sha": self.f.base}}
        transport = ScriptTransport(actual, http, self.f.journal, root)
        if queued:
            from unittest.mock import patch

            with patch.object(
                transport, "assigned_run", side_effect=RuntimeError("cut after queue receipt")
            ):
                with self.assertRaisesRegex(RuntimeError, "cut after queue receipt"):
                    transport.request("GET", "/repos/owner/repo/git/ref/heads/main")
            self.assertFalse(
                any(e["kind"] == "broker_rpc_started" for e in self.f.journal.events(root))
            )
        else:
            self.assertEqual(
                transport.request("GET", "/repos/owner/repo/git/ref/heads/main")[0], native.reply
            )
        if revised:
            native.code["current"]["version"] = 2
        before = tuple(self.f.journal.connection.iterdump())
        if malformed:
            historical["malformed"] = True
            with self.assertRaisesRegex(PolicyError, "read.*JSON"):
                _read_helper_tails(
                    self.config,
                    self.f.journal,
                    http,
                    {config_digest(self.config): self.config},
                    sequence,
                    None,
                    None,
                )
            self.assertEqual(tuple(self.f.journal.connection.iterdump()), before)
            self.assertEqual(native.submissions, 1)
            return
        for _ in range(2):
            helpers, contexts = _read_helper_tails(
                self.config,
                self.f.journal,
                http,
                {config_digest(self.config): self.config},
                sequence,
                None,
                None,
            )
            self.assertEqual(len(helpers), 1)
            self.assertEqual(contexts, {})
        if revised:
            historical["wrong_files"] = True
            with self.assertRaisesRegex(PolicyError, "historical read code"):
                _read_helper_tails(
                    self.config,
                    self.f.journal,
                    http,
                    {config_digest(self.config): self.config},
                    sequence,
                    None,
                    None,
                )
        self.assertEqual(tuple(self.f.journal.connection.iterdump()), before)
        self.assertEqual(native.submissions, 1)

    def test_missing_ref_or_occupied_integration_ref_never_admits_children(self):
        branch = self.spec["integration_branch"]
        del self.f.shared.refs[branch]
        count = self.f.journal.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        with self.assertRaisesRegex(PolicyError, "Create or explicitly adopt"):
            self.engine.admit(self.graph)
        self.assertEqual(
            self.f.journal.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0], count
        )
        self.f.shared.refs[branch] = self.f.base
        self.engine.admit(self.graph)
        other = copy.deepcopy(self.graph)
        other["epic"]["source_id"] = "second-epic"
        with self.assertRaisesRegex(PolicyError, "already owned"):
            self.engine.admit(other)
        self.assertEqual(self.f.http.created, 0)

    def test_profile_registry_preserves_old_and_integration_origins_without_new_authority(self):
        registry = recovery_profiles(self.parent, self.config)
        for current, origin in [(self.parent, self.config), (self.config, self.parent)]:
            self.assertEqual(
                resolve_recovery_profile(current, config_digest(origin), registry), origin
            )
        unrelated = {**self.parent, "base_branch": "unrelated"}
        with self.assertRaisesRegex(PolicyError, "base scope"):
            resolve_recovery_profile(
                self.parent, config_digest(unrelated), recovery_profiles(self.parent, unrelated)
            )
        with self.assertRaisesRegex(PolicyError, "different frozen"):
            resolve_recovery_profile(self.parent, config_digest(self.config))

    def test_final_target_is_frozen_and_recovery_only_observes(self):
        self.config["epic_service_test"] = {"fixture": True}
        root = self.engine.admit(self.graph)["run_id"]
        doc = self.engine.load(root)
        doc["integration_head"] = "d" * 40
        policy = publication_policy(self.config, root, doc)
        doc["final_pr"] = {
            "policy_digest": digest(policy),
            "head": "d" * 40,
            "target_head": self.f.base,
        }
        self.engine.save(root, doc)
        branch = "collegium/" + root
        op = {
            "run_id": root,
            "key": "branch",
            "operation": "branch",
            "payload": {"ref": "refs/heads/" + branch, "sha": "d" * 40},
        }
        github = Mock()
        github.ref.return_value = "d" * 40
        self.f.journal.record(
            root,
            "broker_intent",
            {
                "key": "branch",
                "identity": digest(
                    {"run": root, "key": "branch", "operation": "branch", "payload": op["payload"]}
                ),
            },
        )
        from unittest.mock import patch

        from collegium_pipeline import recovery_clients

        canonical = config_digest(self.config)
        with patch.object(
            recovery_clients, "observation_client", wraps=recovery_clients.observation_client
        ) as selected:
            self.assertEqual(
                reconcile_publication(self.config, self.f.journal, github, op), {"branch": branch}
            )
        actual = selected.call_args.args[0]
        self.assertNotIn("epic_service_test", actual)
        self.assertEqual(actual["base_branch"], "main")
        self.assertEqual(actual["native_broker"], self.spec["final_broker"])
        self.assertEqual(config_digest(self.config), canonical)
        from collegium_pipeline.recovery import reconcile_broker

        self.assertEqual(
            reconcile_broker(self.config, self.f.journal, github, op), {"branch": branch}
        )
        body = "<!-- collegium-run:" + root + " -->\n\nCombined verified epic"
        payload = {
            "head": branch,
            "base": "main",
            "title": "[Collegium epic] Reusable graph",
            "body": body,
            "draft": False,
        }
        github.pages.return_value = [
            {
                "number": 42,
                "node_id": "PR_42",
                "html_url": "https://github.com/owner/repo/pull/42",
                "body": body,
                "state": "open",
                "head": {"sha": "d" * 40, "repo": {"id": 123}},
                "base": {"sha": self.f.base, "ref": "main", "repo": {"id": 123}},
            }
        ]
        pr_op = {"run_id": root, "key": "pr", "operation": "pr", "payload": payload}
        self.assertEqual(reconcile_broker(self.config, self.f.journal, github, pr_op)["number"], 42)
        github.mutate.assert_not_called()
        corrupt = {**op, "payload": {**op["payload"], "sha": "e" * 40}}
        with self.assertRaises(PolicyError):
            reconcile_publication(self.config, self.f.journal, github, corrupt)
        doc["epic_publication"]["graph_digest"] = "f" * 64
        with self.assertRaises(PolicyError):
            publication_policy(self.config, root, doc)

    def test_ordinary_brokers_cannot_commit_to_integration_destination(self):
        import runpy
        from pathlib import Path

        check = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/native_github_broker.py")
        )["check_scope"]
        scope = {k: self.config[k] for k in ("repository", "base_branch", "allowed_paths")}
        with self.assertRaisesRegex(ValueError, "run-owned"):
            check(
                scope,
                {
                    "method": "GIT_COMMIT",
                    "path": "/repos/owner/repo/git/commit-on-branch",
                    "payload": {
                        "branch": {
                            "repositoryNameWithOwner": "owner/repo",
                            "branchName": self.spec["integration_branch"],
                        },
                        "expectedHeadOid": self.f.base,
                    },
                },
            )

    def test_combined_diff_starts_at_frozen_final_target_for_an_ahead_integration_ref(self):
        self.config.update(execution_enabled=True, broker_enabled=True)
        tip = "e" * 40
        self.f.shared.commits[tip] = {
            "parents": [{"sha": self.f.base}],
            "tree": self.f.shared.commits[self.f.base]["tree"],
        }
        self.f.shared.refs[self.spec["integration_branch"]] = tip
        root = self.engine.admit(self.graph)["run_id"]
        self.engine.step(root)
        self.assertEqual(self.engine.load(root)["base"], self.f.base)
        self.assertNotEqual(tip, self.f.base)

    def test_publication_broker_supports_exact_pr_ci_query_and_rejects_commits(self):
        import runpy
        import sys
        import types
        from pathlib import Path
        from unittest.mock import patch

        scripts = Path(__file__).resolve().parents[1] / "scripts"
        guard = runpy.run_path(str(scripts / "native_github_broker.py"))
        with patch.dict(
            sys.modules,
            {"native_github_broker": types.SimpleNamespace(check_scope=guard["check_scope"])},
        ):
            check = runpy.run_path(str(scripts / "epic_profile_broker.py"))["checked"]
        scope = {k: self.parent[k] for k in ("repository", "base_branch", "allowed_paths")}
        check(
            scope,
            {
                "method": "GET",
                "path": "/repos/owner/repo/actions/runs?event=pull_request&head_sha="
                + "a" * 40
                + "&per_page=100&page=1",
            },
        )
        with self.assertRaises(ValueError):
            check(
                scope,
                {
                    "method": "GET",
                    "path": "/repos/owner/repo/actions/runs?event=push&head_sha=" + "a" * 40,
                },
            )
        with self.assertRaisesRegex(ValueError, "never commits"):
            check(
                scope,
                {
                    "method": "GIT_COMMIT",
                    "path": "/repos/owner/repo/git/commit-on-branch",
                    "payload": {
                        "branch": {
                            "repositoryNameWithOwner": "owner/repo",
                            "branchName": "collegium/11111111-1111-4111-8111-111111111111",
                        },
                        "expectedHeadOid": self.f.base,
                    },
                },
            )

    def test_operator_selects_only_installed_epic_profile(self):
        self.assertEqual(
            event_for("prepare", "epic", profile="epic-integration", payload=self.graph)["profile"],
            "epic-integration",
        )
        with self.assertRaises(PolicyError):
            event_for("prepare", "ticket", profile="epic-integration", payload={})

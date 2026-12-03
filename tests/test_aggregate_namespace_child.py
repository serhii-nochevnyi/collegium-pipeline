"""Child publication uses actual local Git and signed authority/native-state fixtures."""

import copy
import json
import subprocess
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlparse

import test_aggregate_broker_write as grants
import test_aggregate_client_hold as source_fx
import test_aggregate_namespace_cache as cache_fx
import test_epic_integration_broker as git_fx
import test_epic_templates as templates
import test_namespace_client as namespace_fx
from test_aggregate_accounting import policy as original_policy
from test_checkpoint_delta import Rpc

from collegium_pipeline.broker import PRBroker
from collegium_pipeline.delivery import Delivery
from collegium_pipeline.domain import AdmissionHeld
from collegium_pipeline.epic_profile import integration_policy
from collegium_pipeline.namespace_publication import Authority
from collegium_pipeline.native_broker import MARKER, NativeGithubApp, binding_digest, broker_scope
from collegium_pipeline.recovery_clients import observation_client
from collegium_pipeline.transport import RemoteError
from scripts.aggregate import broker_http, writes
from scripts.aggregate.ledger import Denied


class NamespaceChildTests(unittest.TestCase):
    fixture = grants.AggregateBrokerWriteTests.fixture
    permit = grants.AggregateBrokerWriteTests.permit
    setup_flow = grants.AggregateBrokerWriteTests.setup_flow

    def scenario(
        self,
        *,
        bootstrap=False,
        write_capacity=8,
        write_slots=3,
        child_modes=False,
        token_capacity=300,
        final_publication=False,
    ):
        from scripts import epic_profile_broker as final_fx

        native_run = subprocess.run

        def policy():
            value = original_policy()
            value["write_slots"] = write_slots
            if bootstrap:
                for ceiling in value["ceilings"].values():
                    ceiling["writes"] = write_capacity
                    ceiling["tokens"] = token_capacity
            value["ceilings"]["epic:*"] = copy.deepcopy(value["ceilings"]["epic:E"])
            return value

        with (
            patch.object(source_fx, "policy", side_effect=policy),
            patch.object(
                source_fx,
                "Rpc",
                side_effect=lambda *a, **k: Rpc(*a, **{**k, "project": "prj_" + "e" * 32}),
            ),
        ):
            source, _, _, _, _, flow, _ = self.setup_flow()
        self.authority = source
        download = subprocess.run

        def route_process(args, *rest, **kwargs):
            target = native_run if str(args[0]) == "git" else download
            return target(args, *rest, **kwargs)

        self.enterContext(patch.object(subprocess, "run", side_effect=route_process))
        git = git_fx.IntegrationBrokerTests()
        git.setUp()
        self.addCleanup(git.doCleanups)
        case = cache_fx.NamespaceCacheTests()
        case.delivery_budget = True
        case.native_identity = copy.deepcopy(flow.client.native)
        case.http_headers = flow.access.headers
        case.authority_automation = flow.client.binding["authority"]["automation_id"]
        setup = templates.EpicTemplateTests.setUp

        def parent_setup(value):
            setup(value)
            value.parent["project_id"] = flow.client.writer["project_id"]
            value.parent["recovery_store"]["owner"] = flow.client.native["automation_id"]
            value.f.shared.refs["main"] = git.seed
            if child_modes:
                value.parent.update(pr_draft=True, repair_pr_mode="draft")
            if final_publication:
                value.fixture.graph["tickets"] = value.fixture.graph["tickets"][:1]
                scope = broker_scope(value.parent)
                helper = {
                    "role": "final",
                    "policy": scope,
                    "row": {
                        "project_id": value.parent["project_id"],
                        "status": "paused",
                        "triggers": [],
                        "target": {
                            "kind": "script",
                            "command": "python3 epic_profile_broker.py",
                            "secrets": [],
                            "variables": [],
                            "mcp_servers": [],
                            "repositories": [
                                {
                                    "type": "github_repository",
                                    "url": "https://github.com/owner/repo",
                                    "connection": "ghc_fixture_app",
                                    "access": "contributor",
                                }
                            ],
                        },
                    },
                    "code": {
                        "current": {
                            "version": 1,
                            "files": {
                                "broker_scope.json": json.dumps(scope),
                                "epic_profile_broker.py": Path(final_fx.__file__).read_text(),
                                "native_github_broker.py": Path(
                                    namespace_fx.broker.native.__file__
                                ).read_text(),
                            },
                        }
                    },
                }
                self.final_helper = helper
                binding = {
                    "automation_id": "aut_" + "4" * 32,
                    "approved_digest": binding_digest(helper["row"], helper["code"]),
                }
                value.parent["native_broker"] = binding
                value.definition["delivery"]["final_broker"] = binding

        gateway_class = namespace_fx.Gateway

        def mode_gateway(config, directory, store):
            value = gateway_class(config, directory, store)
            for helper in value.helpers.values():
                files = helper["code"]["current"]["files"]
                scope = json.loads(files["broker_scope.json"])
                scope.update(pr_draft=True, pr_mode_changes=True)
                files["broker_scope.json"] = json.dumps(scope)
            return value

        def final_gateway(config, directory, store):
            value = gateway_class(config, directory, store)
            aid = config["epic_delivery"]["final_broker"]["automation_id"]
            helper = copy.deepcopy(self.final_helper)
            value.helpers[aid] = helper
            original = value.request
            prefix = "/api/automations/" + aid

            def request(method, path, payload=None):
                if not (path == prefix or path.startswith(prefix + "/")):
                    return original(method, path, payload)
                if path == prefix:
                    return helper["row"], {}
                if path.endswith("/code") or "/code?version=" in path:
                    return helper["code"], {}
                if method == "POST":
                    decoded = namespace_fx.broker.native.decode_request(payload["data"])
                    with patch.object(
                        namespace_fx.broker.native, "check_scope", side_effect=final_fx.checked
                    ):
                        status, result = namespace_fx.broker.native.execute(
                            helper["policy"], decoded
                        )
                    rid = "run_final_" + str(len(value.rows))
                    value.rows[rid] = {
                        "id": rid,
                        "automation_id": aid,
                        "code_ref": "v1",
                        "item": {"event": {"data": payload["data"]}},
                        "status": "succeeded",
                        "output_cut": False,
                        "output_tail": MARKER
                        + json.dumps(
                            {
                                "request_digest": namespace_fx.broker.native.identity(decoded),
                                "status": status,
                                "body": result,
                            }
                        ),
                    }
                    if decoded["method"] != "GET":
                        value.effects.append(("final", decoded["method"], decoded["payload"]))
                    return {"run": {"id": rid}}, {}
                if "/runs/" in path:
                    return value.rows[path.rsplit("/", 1)[1]], {}
                raise AssertionError((method, path))

            value.request = request
            return value

        self.addCleanup(case.doCleanups)
        with (
            patch.object(cache_fx, "policy", side_effect=lambda: copy.deepcopy(flow.client.policy)),
            patch.object(
                cache_fx, "binding", side_effect=lambda _: copy.deepcopy(flow.client.binding)
            ),
            patch.object(templates.EpicTemplateTests, "setUp", parent_setup),
            patch.object(namespace_fx, "Gateway", side_effect=final_gateway)
            if final_publication
            else patch.object(namespace_fx, "Gateway", side_effect=mode_gateway)
            if child_modes
            else nullcontext(),
        ):
            case.setUp()
        gateway, context, engine = case.f.gateway, case.context, case.f.engine
        authority_path = "/api/automations/" + flow.client.binding["authority"]["automation_id"]
        original_gateway = gateway.request

        def request(method, path, payload=None):
            if path.startswith(authority_path):
                return (
                    flow.access.request(method, path, payload)
                    if payload is not None
                    else flow.access.request(method, path)
                )
            return original_gateway(method, path, payload)

        gateway.request = request
        self.enterContext(patch.object(broker_http, "JsonHttp", return_value=gateway))
        if not bootstrap:
            # External fixture precondition: accepted integration ref exists. This does
            # not execute or claim aggregate integration-role bootstrap acceptance.
            git.git("push", "origin", git.seed + ":refs/heads/" + engine.config["base_branch"])
            doc = engine.load(case.root)
            doc["native_head"] = git.seed
            doc["epic_publication"]["bootstrap"]["state"] = "ready"
            engine.save(case.root, doc)
        case.cache.prepare()
        prs, posts = {}, []
        original_read = git.read

        def read(path):
            parsed = urlparse(path)
            plain = unquote(parsed.path)
            if plain.startswith("/repos/owner/repo/git/trees/"):
                tree = plain.rsplit("/", 1)[1]
                out = subprocess.check_output(
                    ["git", "--git-dir", str(git.remote), "ls-tree", "-r", "-t", tree], text=True
                )
                rows = []
                for line in out.splitlines():
                    mode_type_sha, filename = line.split("\t", 1)
                    mode, kind, sha = mode_type_sha.split()
                    rows.append({"path": filename, "mode": mode, "type": kind, "sha": sha})
                return {"tree": rows, "truncated": False}
            if plain == "/repos/owner/repo/pulls":
                query = parse_qs(parsed.query)
                rows = list(prs.values())
                if "head" in query:
                    head = query["head"][0].split(":", 1)[-1]
                    rows = [pr for pr in rows if pr["head"]["ref"] == head]
                if "base" in query:
                    rows = [pr for pr in rows if pr["base"]["ref"] == query["base"][0]]
                return rows
            if plain.startswith("/repos/owner/repo/pulls/"):
                parts = plain.split("/")
                pr = prs[int(parts[5])]
                pr["head"]["sha"] = read("/repos/owner/repo/git/ref/heads/" + pr["head"]["ref"])[
                    "object"
                ]["sha"]
                base = read("/repos/owner/repo/git/ref/heads/" + pr["base"]["ref"])["object"]["sha"]
                included = (
                    subprocess.run(
                        [
                            "git",
                            "--git-dir",
                            str(git.remote),
                            "merge-base",
                            "--is-ancestor",
                            pr["head"]["sha"],
                            base,
                        ],
                        capture_output=True,
                        check=False,
                    ).returncode
                    == 0
                )
                if included and not pr["merged"]:
                    # Provider lifecycle model, derived only from actual contained commits.
                    pr.update(state="closed", merged=True, merged_at="2026-12-03T00:00:00Z")
                if parts[6:] == ["files"]:
                    names = subprocess.check_output(
                        [
                            "git",
                            "--git-dir",
                            str(git.remote),
                            "diff",
                            "--name-only",
                            read("/repos/owner/repo/git/ref/heads/" + pr["base"]["ref"])["object"][
                                "sha"
                            ]
                            + "..."
                            + pr["head"]["sha"],
                        ],
                        text=True,
                    ).splitlines()
                    return [{"filename": name, "status": "added"} for name in names]
                if len(parts) != 6:
                    raise AssertionError(path)
                return pr
            if final_publication and plain.endswith("/actions/runs"):
                sha = parse_qs(parsed.query)["head_sha"][0]
                rows = [
                    {
                        "id": pr["number"] * 1000,
                        "head_sha": sha,
                        "event": "pull_request",
                        "check_suite_id": pr["number"] * 1000,
                        "pull_requests": [{"number": pr["number"]}],
                        "status": "completed",
                        "conclusion": "success",
                    }
                    for pr in prs.values()
                    if read("/repos/owner/repo/git/ref/heads/" + pr["head"]["ref"])["object"]["sha"]
                    == sha
                ]
                return {"total_count": len(rows), "workflow_runs": rows}
            if plain.endswith("/check-runs"):
                # Explicit synthetic CI provider evidence for this frozen profile.
                sample = original_read(path)["check_runs"][0]
                rows = [
                    {
                        **sample,
                        "id": i + 1,
                        "name": requirement["name"],
                        "app": {"id": i + 1, "slug": requirement["app_slug"]},
                    }
                    for i, requirement in enumerate(
                        integration_policy(engine.config)["required_checks"]
                    )
                ]
                if final_publication:
                    sha = plain.split("/commits/", 1)[1].split("/", 1)[0]
                    matching = [
                        pr
                        for pr in prs.values()
                        if read("/repos/owner/repo/git/ref/heads/" + pr["head"]["ref"])["object"][
                            "sha"
                        ]
                        == sha
                    ]
                    if matching:
                        rows = [
                            {
                                **row,
                                "id": pr["number"] * 100 + i,
                                "check_suite": {"id": pr["number"] * 1000},
                            }
                            for pr in matching
                            for i, row in enumerate(rows)
                        ]
                return {"total_count": len(rows), "check_runs": rows}
            try:
                return original_read(unquote(path))
            except IndexError:
                if "/git/ref/heads/" in plain:
                    return None
                raise

        git.read = read

        def provider(method, path, payload=None):
            if method == "GET":
                value = read(path)
                return (404, {}) if value is None else (200, value)
            posts.append((method, path, copy.deepcopy(payload)))
            if method == "POST" and path.endswith("/git/refs"):
                # GitHub creates refs from objects already in the server repository.
                # A prior integration commit need not exist in this fixture's work clone.
                subprocess.check_output(
                    [
                        "git",
                        "--git-dir",
                        str(git.remote),
                        "update-ref",
                        payload["ref"],
                        payload["sha"],
                        "0" * 40,
                    ],
                    stderr=subprocess.PIPE,
                    text=True,
                )
                return 201, {
                    "ref": payload["ref"],
                    "object": {"type": "commit", "sha": payload["sha"]},
                }
            if child_modes and method == "POST" and path == "/graphql":
                pr = next(
                    p
                    for p in prs.values()
                    if p["node_id"] == payload["variables"]["input"]["pullRequestId"]
                )
                draft = "convertPullRequestToDraft" in payload["query"]
                op = "convertPullRequestToDraft" if draft else "markPullRequestReadyForReview"
                pr["draft"] = draft
                return 200, {"data": {op: {"pullRequest": {"id": pr["node_id"], "isDraft": draft}}}}
            if final_publication and method == "PATCH" and "/pulls/" in path:
                assert payload == {"state": "closed"}
                pr = prs[int(path.rsplit("/", 1)[1])]
                pr.update(state="closed")
                return 200, pr
            if method == "POST" and path.endswith("/pulls"):
                number = len(prs) + 1
                value = {
                    "number": number,
                    "node_id": "PR_" + str(number),
                    "html_url": "https://example.test/pr/" + str(number),
                    "state": "open",
                    "merged": False,
                    "mergeable": True,
                    "changed_files": 1,
                    **payload,
                    "head": {
                        "ref": payload["head"],
                        "sha": read("/repos/owner/repo/git/ref/heads/" + payload["head"])["object"][
                            "sha"
                        ],
                        "repo": {"id": 123},
                    },
                    "base": {
                        "ref": payload["base"],
                        "sha": read("/repos/owner/repo/git/ref/heads/" + payload["base"])["object"][
                            "sha"
                        ],
                        "repo": {"id": 123},
                    },
                }
                prs[number] = value
                return 201, value
            raise AssertionError((method, path))

        self.enterContext(
            patch.object(namespace_fx.broker.native, "http_request", side_effect=provider)
        )
        original_run = subprocess.run

        def local_clone(args, *rest, **kwargs):
            args = [str(x) for x in args]
            if args[:3] == ["git", "clone", "--no-checkout"]:
                args = [
                    str(git.remote) if a == "https://github.com/owner/repo.git" else a for a in args
                ]
            return original_run(args, *rest, **kwargs)

        self.enterContext(patch.object(subprocess, "run", side_effect=local_clone))
        self.case, self.context, self.engine, self.git = case, context, engine, git
        if bootstrap:
            from collegium_pipeline.epic_integration import Actions

            self.integration = Actions(
                engine.config,
                case.journal,
                gateway,
                case.root,
                case.f.store.key,
                gateway.identity,
                artifacts=engine.artifacts,
            )
            self.finish(lambda: self.integration.ensure(engine))
        child = next(iter(engine.load(case.root)["nodes"].values()))["run_id"]
        authority = Authority(
            engine.config,
            case.journal,
            gateway,
            engine.artifacts,
            child,
            case.f.store.key,
            gateway.identity,
        )
        client = NativeGithubApp(
            engine.config, gateway, case.journal, child, namespace_authority=authority
        )
        driver = Delivery(engine.config, case.journal, client, gateway, engine.artifacts.directory)
        client.model_base(None, git.seed)
        branch = "collegium/" + child
        child_doc = {
            "state": "branching",
            "cycle": 0,
            "base": git.seed,
            "head": git.seed,
            "branch": branch,
        }
        driver._save(child, child_doc)
        self.case, self.context, self.engine, self.git = case, context, engine, git
        self.child, self.branch, self.authority, self.client, self.driver, self.doc = (
            child,
            branch,
            authority,
            client,
            driver,
            child_doc,
        )
        self.broker, self.prs, self.posts = (
            PRBroker(engine.config, case.journal, client),
            prs,
            posts,
        )

    def finish(self, call):
        reason = None
        for _ in range(32):
            try:
                return call()
            except AdmissionHeld as exc:
                reason = str(exc)
        self.fail("No admitted child write: " + str(reason))

    def test_child_modes_share_root_budget_and_recover_original_ready(self):
        self.scenario(child_modes=True, write_slots=5, bootstrap=True, write_capacity=16)
        self.finish(lambda: self.broker.branch(self.child, self.git.seed))
        path = self.engine.load(self.case.root)["graph"]["tickets"][0]["paths"][0]
        head = self.finish(
            lambda: self.broker.commit(
                self.child, self.branch, self.git.seed, {path: "value = 1\n"}, 0
            )
        )
        self.doc.update(head=head, state="opening_pr")
        self.driver._save(self.child, self.doc)
        result = self.finish(
            lambda: self.broker.open_pr(self.child, self.branch, head, self.git.seed, "Draft child")
        )
        pr = self.prs[result["number"]]
        self.assertTrue(pr["draft"])
        self.doc.update(pr=result, state="reviewing")
        self.driver._save(self.child, self.doc)
        for side in ("head", "base"):
            pr[side]["repo"]["full_name"] = "owner/repo"
        original = self.context.observe_broker
        interrupted = []

        def observe(github, operation, found):
            if operation["operation"] == "ready" and not interrupted:
                interrupted.append(copy.deepcopy(operation))
                raise RuntimeError("fixture interrupted after ready helper response")
            return original(github, operation, found)

        with patch.object(self.context, "observe_broker", side_effect=observe):
            with self.assertRaises(RuntimeError):
                self.finish(
                    lambda: self.broker.draft(
                        self.child, pr["number"], pr["node_id"], draft=False, cycle=0
                    )
                )
        before = copy.deepcopy(self.case.journal.events(self.child))
        effects = len(self.case.f.gateway.effects)
        self.case.journal.aggregate_native_controller = None
        reader = observation_client(
            self.engine.config,
            self.case.journal,
            self.child,
            http=self.case.f.gateway,
            provided=None,
            control_key=self.case.f.store.key,
            artifacts=self.engine.artifacts,
        )
        for _ in range(2):
            self.assertEqual(reader.aggregate_observe(interrupted[0])["result"], {"draft": False})
        self.assertEqual(self.case.journal.events(self.child), before)
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        self.case.journal.aggregate_native_controller = self.context
        self.finish(
            lambda: self.broker.draft(self.child, pr["number"], pr["node_id"], draft=False, cycle=0)
        )
        self.finish(
            lambda: self.broker.draft(self.child, pr["number"], pr["node_id"], draft=True, cycle=1)
        )
        self.assertTrue(pr["draft"])
        for _ in range(12):
            if writes.flush(self.context.flow, self.child)["state"] == "ready":
                break
        else:
            self.fail("No final child settlement ACK")
        self.assertEqual(len(self.prs), 1)
        self.assertEqual(
            sum(
                e["kind"] == "aggregate_permit_consumed"
                for e in self.case.journal.events(self.child)
            ),
            5,
        )
        self.assertEqual(
            sum(method == "POST" and path == "/graphql" for method, path, _ in self.posts), 2
        )

    def test_child_branch_commit_pr_settle_once_and_repeat(self):
        self.scenario()
        self.assertEqual(
            self.finish(lambda: self.broker.branch(self.child, self.git.seed)), self.branch
        )
        path = self.engine.load(self.case.root)["graph"]["tickets"][0]["paths"][0]
        original = self.context.observe_broker
        interrupted = []

        def observe(github, operation, found):
            if operation["operation"] == "commit" and not interrupted:
                interrupted.append(copy.deepcopy(operation))
                raise RuntimeError("fixture interrupted after original helper run checkpoint")
            return original(github, operation, found)

        with patch.object(self.context, "observe_broker", side_effect=observe):
            with self.assertRaises(RuntimeError):
                self.finish(
                    lambda: self.broker.commit(
                        self.child, self.branch, self.git.seed, {path: "value = 1\n"}, 0
                    )
                )
        before = copy.deepcopy(self.case.journal.events(self.child))
        effects = len(self.case.f.gateway.effects)
        self.case.journal.aggregate_native_controller = None
        reader = observation_client(
            self.engine.config,
            self.case.journal,
            self.child,
            http=self.case.f.gateway,
            provided=None,
            control_key=self.case.f.store.key,
            artifacts=self.engine.artifacts,
        )
        for _ in range(2):
            proof = reader.aggregate_observe(interrupted[0])
            self.assertEqual(proof["kind"], "original_native_broker")
        self.assertEqual(self.case.journal.events(self.child), before)
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        self.case.journal.aggregate_native_controller = self.context
        head = self.finish(
            lambda: self.broker.commit(
                self.child, self.branch, self.git.seed, {path: "value = 1\n"}, 0
            )
        )
        self.doc.update(head=head, state="opening_pr")
        self.driver._save(self.child, self.doc)
        pr = self.finish(
            lambda: self.broker.open_pr(
                self.child, self.branch, head, self.git.seed, "Child candidate"
            )
        )
        for _ in range(12):
            if writes.flush(self.context.flow, self.child)["state"] == "ready":
                break
        else:
            self.fail("No final child settlement ACK")
        self.assertEqual(len(self.prs), 1)
        self.assertEqual(pr["number"], 1)
        self.assertEqual(
            self.broker.open_pr(self.child, self.branch, head, self.git.seed, "Child candidate"), pr
        )
        self.assertEqual(
            self.broker.commit(self.child, self.branch, self.git.seed, {path: "value = 1\n"}, 0),
            head,
        )
        events = self.case.journal.events(self.child)
        self.assertEqual(sum(e["kind"] == "aggregate_permit_consumed" for e in events), 3)
        self.assertEqual(sum(e["kind"] == "broker_done" for e in events), 3)
        self.assertEqual(
            sum(
                k.startswith("write-settle:")
                for k in writes.documents(self.context.flow, self.child)
            ),
            3,
        )
        registered = json.loads(
            self.case.journal.connection.execute(
                "SELECT document FROM aggregate_admission_roots WHERE root=?", (self.child,)
            ).fetchone()[0]
        )
        self.assertIn("epic:" + self.case.root, registered["reservation"]["domains"])

    def test_lost_original_helper_receipt_never_adopts_visible_branch_or_reposts(self):
        self.scenario()
        self.case.f.gateway.lose = True
        with self.assertRaises(RemoteError):
            self.finish(lambda: self.broker.branch(self.child, self.git.seed))
        effects = len(self.case.f.gateway.effects)
        self.assertEqual(len(self.posts), 1)
        for _ in range(2):
            with self.assertRaises((Denied, ValueError)):
                self.broker.branch(self.child, self.git.seed)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.case.f.gateway.effects), effects)
        self.assertFalse(
            any(e["kind"] == "broker_done" for e in self.case.journal.events(self.child))
        )

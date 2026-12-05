"""Real SDK receipts and core native-helper enqueue; all API endpoints are fixtures."""

import copy
import json
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import test_aggregate_admission as base
import test_aggregate_client_hold as source_fx
from test_checkpoint_delta import Rpc
from test_native_broker import PlatformFixture

from collegium_pipeline.broker import PRBroker
from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import AdmissionHeld, PolicyError, Task, digest
from collegium_pipeline.epics import Epics
from collegium_pipeline.native_broker import (
    MARKER,
    NativeGithubApp,
    binding_digest,
    broker_scope,
    mutation_request,
)
from collegium_pipeline.recovery import WriteAhead
from collegium_pipeline.store import Journal
from scripts.aggregate import broker_http, client_hold, controller, origin, state_file


class AggregateBrokerWriteTests(unittest.TestCase):
    def test_nested_github_receipt_fields_reject_nonobjects_with_typed_denial(self):
        from scripts.aggregate.broker_observation import github_result
        from scripts.aggregate.ledger import Denied

        for kind, field in (("branch", "object"), ("commit", "commit")):
            operation = {"operation": kind, "payload": {"ref": "refs/heads/test", "sha": "a" * 40}}
            for value in ("malformed", ["malformed"]):
                with self.subTest(operation=kind, nested_type=type(value).__name__):
                    with self.assertRaisesRegex(Denied, "broker_observation_.*_result"):
                        github_result(operation, {"ref": "refs/heads/test", field: value})

    fixture = base.AggregateAdmissionTests.fixture
    permit = base.AggregateAdmissionTests.permit
    setup_flow = base.AggregateAdmissionTests.setup_flow

    def setup_broker(
        self,
        *,
        lost=False,
        forged_producer=False,
        pr_modes=False,
        mcp=False,
        task=None,
        pr_draft=False,
        workers=None,
        epic=False,
        reuse_worker_sessions=False,
        source_files=None,
        source_version=1,
        first_denial=None,
    ):
        project = "prj_" + "e" * 32
        with patch.object(
            source_fx,
            "Rpc",
            side_effect=lambda *args, **kw: Rpc(*args, **{**kw, "project": project}),
        ):
            f, journal, old, _, _, flow, posts = self.setup_flow(first_denial=first_denial)
        original = json.loads(
            journal.connection.execute(
                "SELECT document FROM aggregate_admission_roots WHERE root=?",
                (old,),
            ).fetchone()[0]
        )
        config = {
            **f.source_config,
            "server": f.http.origin,
            "project_id": flow.client.writer["project_id"],
            "repository_id": 123,
            "github_connection_id": "app",
            "base_branch": "main",
            "allowed_paths": ["tests/"],
            "execution_enabled": True,
            "broker_enabled": True,
            "broker_transport": "collegium_script",
            "max_total_tokens": 100,
            "aggregate_admission": {
                "schema_version": "aggregate-source/v1",
                "authority_project": flow.client.binding["authority"]["project_id"],
                "policy": flow.client.policy,
                "budgets": {
                    "delivery": {
                        "tokens": original["reservation"]["tokens"],
                        "maximum": original["maxima"],
                    }
                },
            },
            "native_broker": {"automation_id": "aut_" + "9" * 32},
        }
        if epic:
            config["epic"] = {"integration_token_reserve": 100}
            config["aggregate_admission"]["budgets"]["epic"] = copy.deepcopy(
                config["aggregate_admission"]["budgets"]["delivery"]
            )
        if workers is not None:
            config["workers"] = copy.deepcopy(workers)
        if reuse_worker_sessions:
            config["reuse_worker_sessions"] = True
        if pr_modes:
            config["repair_pr_mode"] = "draft"
        if pr_draft:
            config["pr_draft"] = True
        native = PlatformFixture(config)
        native.code["current"]["files"]["broker_scope.json"] = json.dumps(broker_scope(config))
        native.mutations, native.visible, native.external_visible = 0, False, False
        native.wires = {}
        native.row["project_id"] = config["project_id"]
        native.row["target"]["repositories"][0]["url"] = "https://github.com/org/repo"
        native.code["current"]["version"] = 1
        config["native_broker"]["approved_digest"] = binding_digest(native.row, native.code)
        if epic:
            engine = Epics(config, journal, None, f.http, f.source_folder / "state/artifacts")
            graph = {
                "schema_version": "epic/v1",
                "version": 1,
                "strategy": "direct_to_base",
                "epic": asdict(Task("text", "broker-fixture", "org/repo", "Broker", "Publish")),
                "tickets": [
                    {
                        "key": "A",
                        "task": asdict(
                            Task("text", "broker-fixture-A", "org/repo", "Child", "Service child")
                        ),
                        "depends_on": [],
                        "paths": ["tests/"],
                        "resources": None,
                    }
                ],
            }
            root = engine.admit(graph)["run_id"]
        else:
            root = journal.admit(
                task or Task("text", "broker-fixture", "org/repo", "Broker", "Publish"),
                config_digest(config),
            )
        # Use the normal frozen-profile resolver, without rewriting either root.
        journal.before_effect = WriteAhead(
            config,
            journal,
            f.source_folder / "state/artifacts",
            f.source_checkpoints,
            flow.client.native,
            profiles={
                config_digest(f.source_config): f.source_config,
                config_digest(config): config,
            },
        ).save
        journal.aggregate_hold_guard = None
        client_hold.guard(journal)
        original = json.loads(
            journal.connection.execute(
                "SELECT document FROM aggregate_admission_roots WHERE root=?",
                (old,),
            ).fetchone()[0]
        )
        reservation = {**original["reservation"], "root": root}
        if epic:
            reservation["domains"] = [*reservation["domains"], "epic:" + root]
        flow.register_root(root, reservation, original["maxima"])
        before = f.http.request.side_effect
        helper = "/api/automations/" + config["native_broker"]["automation_id"]
        writer = flow.client.writer
        source_row = {
            "id": writer["automation_id"],
            "project_id": writer["project_id"],
            "status": "paused",
            "target": {"kind": "script"},
            "running_run_id": writer["run_id"],
        }
        if mcp:
            source_row["target"]["mcp_servers"] = [
                {
                    "name": "atlassian-rovo",
                    "level": "project",
                    "connection": "mcpc_" + "7" * 32,
                    "tools": ["getJiraIssue", "searchJiraIssuesUsingJql", "executeWrite"],
                }
            ]
        source_code = {
            "current": {
                "version": source_version,
                "files": source_files or {"source.py": "service source"},
            }
        }
        source_run = {
            "id": writer["run_id"],
            "automation_id": writer["automation_id"],
            "status": "running",
            "code_ref": "v" + str(source_version),
            "attempts": [{"id": writer["attempt_id"], "n": 1, "status": "running"}],
        }

        def request(method, path, payload=None, **kwargs):
            if path.startswith("/api/automations/" + writer["automation_id"]):
                return (
                    source_code
                    if path.endswith("/code")
                    or path.endswith("/code?version=" + str(source_version))
                    else source_run
                    if "/runs/" in path
                    else source_row
                ), {}
            if path.startswith(helper) or path.endswith("/github-connections"):
                value, headers = native.request(method, path, payload)
                if method == "POST":
                    native.wires[str(native.submissions)] = copy.deepcopy(payload["data"])
                if method == "POST" and native.requests[str(native.submissions)]["method"] != "GET":
                    native.mutations += 1
                    native.visible = not lost
                    if lost:
                        from collegium_pipeline.transport import RemoteError

                        raise RemoteError("service lost helper reply", unknown_outcome=True)
                if "/runs/" in path:
                    remote = path.rsplit("/", 1)[1]
                    requested = native.requests[remote]
                    if requested["method"] != "GET":
                        from collegium_pipeline.domain import digest

                        body = {
                            "ref": requested["payload"].get("ref"),
                            "object": {"sha": requested["payload"].get("sha")},
                        }
                        if requested["method"] == "GIT_COMMIT":
                            body = {"commit": {"oid": "b" * 40}}
                        if requested["path"].endswith("/pulls"):
                            body = {
                                "number": 1,
                                "node_id": "PR_service",
                                "html_url": "https://github.com/org/repo/pull/1",
                            }
                        if requested["method"] == "PR_MODE":
                            body = {
                                "pullRequest": {
                                    "id": requested["payload"]["pullRequestId"],
                                    "isDraft": requested["payload"]["draft"],
                                }
                            }
                        value["output_tail"] = MARKER + json.dumps(
                            {"request_digest": digest(requested), "status": 200, "body": body}
                        )
                    if requested["method"] == "GET" and "/git/ref/heads/" in requested["path"]:
                        from collegium_pipeline.domain import digest

                        value["output_tail"] = MARKER + json.dumps(
                            {
                                "request_digest": digest(requested),
                                "status": 200,
                                "body": {"object": {"sha": "a" * 40}},
                            }
                        )
                    value.update(
                        id=remote,
                        item={"event": {"data": native.wires[remote]}},
                        automation_id=config["native_broker"]["automation_id"],
                        code_ref="v99" if forged_producer else "v1",
                    )
                return value, headers
            return (
                before(method, path, payload, **kwargs)
                if payload is not None
                else before(method, path, **kwargs)
            )

        f.http.request.side_effect = request
        self.enterContext(patch.object(broker_http, "JsonHttp", return_value=f.http))
        environ = {
            "PIPELINE_AGGREGATE_BINDING": json.dumps(flow.client.binding),
            "PIPELINE_AGGREGATE_SOURCE": json.dumps(
                {
                    "schema_version": "aggregate-source-pin/v1",
                    "project_id": writer["project_id"],
                    "automation_id": writer["automation_id"],
                    "approved_digest": origin.binding_digest(source_row, source_code),
                    "policy_digest": flow.client.binding["policy_digest"],
                }
            ),
        }
        context = controller.configure(config, journal, environ, f.http, flow.client.native)
        flow = context.flow
        github = NativeGithubApp(config, f.http, journal, root)
        return f, journal, root, flow, posts, native, PRBroker(config, journal, github), context

    def action(self, broker, root, native, key="branch", operation="branch", payload=None):
        payload = payload or {"ref": "refs/heads/collegium/" + root, "sha": "a" * 40}
        return broker.action(
            root,
            key,
            operation,
            payload,
            lambda: (
                {"branch": "collegium/" + root, "head": payload.get("sha")}
                if native.external_visible
                or native.visible
                and mutation_request(broker.config["repository"], operation, payload)
                in native.requests.values()
                else None
            ),
        )

    def test_exact_native_write_once_then_positive_settlement_and_repeat_no_post(self):
        f, journal, root, flow, posts, native, broker, _ = self.setup_broker()
        result = None
        for _ in range(16):
            before = len(posts) + native.mutations
            try:
                result = self.action(broker, root, native)
                break
            except AdmissionHeld:
                pass
            self.assertLessEqual(len(posts) + native.mutations - before, 1)
        self.assertEqual(result, {"branch": "collegium/" + root, "head": "a" * 40})
        self.assertEqual(native.mutations, 1)
        before = len(posts)
        self.assertEqual(self.action(broker, root, native), result)
        self.assertEqual(native.mutations, 1)
        self.assertEqual(len(posts), before)
        for _ in range(8):
            state = flow.finish_root(root)
            if state["state"] == "ready":
                break
        self.assertEqual(state["state"], "ready")
        _, parts = state_file._frame(f.blob)
        effects = json.loads(parts["checkpoint"])["body"]["snapshot"]["authority_effects"]
        self.assertEqual([row[3] for row in effects if row[0] == root and row[3] != 0], [3])
        self.assertEqual(
            len([e for e in journal.events(root) if e["kind"] == "aggregate_permit_consumed"]), 1
        )

    def test_owned_already_draft_mode_is_readonly_without_a_new_write_receipt(self):
        _, journal, root, _, _, native, broker, _ = self.setup_broker(pr_modes=True, pr_draft=True)
        native.reply = {
            "id": 123,
            "number": 1,
            "node_id": "PR_service",
            "state": "open",
            "draft": True,
            "body": f"<!-- collegium-run:{root} -->",
            "head": {"ref": "collegium/" + root, "sha": "b" * 40, "repo": {"id": 123}},
            "base": {"ref": "main", "repo": {"id": 123}},
        }
        self.assertEqual(
            broker.draft(root, 1, "PR_service", draft=True, cycle=1),
            {"draft": True, "unchanged": True},
        )
        self.assertEqual(
            broker.draft(root, 1, "PR_service", draft=True, cycle=1),
            {"draft": True, "unchanged": True},
        )
        self.assertEqual(native.mutations, 0)
        self.assertFalse(
            any(
                e["kind"] in {"broker_intent", "broker_done", "aggregate_permit_consumed"}
                for e in journal.events(root)
            )
        )
        native.reply["body"] = "another run"
        with self.assertRaisesRegex(PolicyError, "exact owned native PR"):
            broker.draft(root, 1, "PR_service", draft=True, cycle=1)
        self.assertEqual(native.mutations, 0)

    def test_scope_entry_refusal_is_proven_unstarted_and_retries_the_same_action(self):
        _, journal, root, _, _, native, broker, context = self.setup_broker()
        original = context.broker_scope

        @contextmanager
        def fail_entry(*args, **kwargs):
            raise PolicyError("original witness could not be saved")
            yield  # Scope entry fails before any checkpoint or mutation.

        with patch.object(context, "broker_scope", side_effect=fail_entry):
            for _ in range(16):
                try:
                    self.action(broker, root, native)
                except AdmissionHeld:
                    continue
                except PolicyError as exc:
                    self.assertIn("witness could not be saved", str(exc))
                    break
            else:
                self.fail("No scope entry failure observed")
        self.assertEqual(native.mutations, 0)
        self.assertEqual(sum(e["kind"] == "broker_not_started" for e in journal.events(root)), 1)
        self.assertEqual(context.broker_scope, original)
        for _ in range(16):
            try:
                result = self.action(broker, root, native)
                break
            except AdmissionHeld:
                pass
        else:
            self.fail("Proven unstarted action did not recover")
        self.assertEqual(result["head"], "a" * 40)
        self.assertEqual(native.mutations, 1)
        self.assertEqual(self.action(broker, root, native), result)
        self.assertEqual(native.mutations, 1)

    def test_commit_pr_and_mode_results_settle_and_repeat_without_a_second_write(self):
        for operation in ("commit", "pr", "draft", "ready"):
            with self.subTest(operation=operation):
                _, journal, root, flow, posts, native, broker, _ = self.setup_broker(
                    pr_modes=operation in {"draft", "ready"}
                )
                if operation == "commit":
                    payload = {
                        "branch": {
                            "repositoryNameWithOwner": "org/repo",
                            "branchName": "collegium/" + root,
                        },
                        "expectedHeadOid": "a" * 40,
                        "message": {"headline": "Service", "body": "service-marker"},
                        "fileChanges": {
                            "additions": [
                                {"path": "tests/service.py", "contents": "dmFsdWUgPSAxCg=="}
                            ],
                            "deletions": [],
                        },
                    }
                    expected = {
                        "head": "b" * 40,
                        "parent": "a" * 40,
                        "changes_digest": digest({"tests/service.py": "value = 1\n"}),
                    }
                elif operation == "pr":
                    payload = {
                        "head": "collegium/" + root,
                        "base": "main",
                        "title": "Service",
                        "body": "service-marker",
                    }
                    expected = {
                        "number": 1,
                        "node_id": "PR_service",
                        "url": "https://github.com/org/repo/pull/1",
                    }
                else:
                    payload = {
                        "pullRequestId": "PR_service",
                        "number": 1,
                        "branchName": "collegium/" + root,
                        "expectedHeadOid": "b" * 40,
                    }
                    expected = {"draft": operation == "draft"}

                def action(
                    broker=broker,
                    root=root,
                    operation=operation,
                    payload=payload,
                    expected=expected,
                    native=native,
                ):
                    return broker.action(
                        root,
                        operation,
                        operation,
                        payload,
                        lambda: expected if native.visible else None,
                    )

                for _ in range(16):
                    try:
                        self.assertEqual(action(), expected)
                        break
                    except AdmissionHeld:
                        continue
                else:
                    self.fail("Positive native write did not finish")
                before = len(posts)
                self.assertEqual(action(), expected)
                self.assertEqual(len(posts), before)
                self.assertEqual(native.mutations, 1)
                for _ in range(8):
                    state = flow.finish_root(root)
                    if state["state"] == "ready":
                        break
                self.assertEqual(state["state"], "ready")
                self.assertEqual(native.mutations, 1)
                self.assertEqual(
                    len([e for e in journal.events(root) if e["kind"] == "broker_done"]), 1
                )

    def test_lost_helper_submission_keeps_original_and_never_posts_replacement(self):
        from collegium_pipeline.transport import RemoteError

        _, _, root, _, _, native, broker, _ = self.setup_broker(lost=True)
        for _ in range(16):
            try:
                self.action(broker, root, native)
            except AdmissionHeld:
                continue
            except RemoteError:
                break
        self.assertEqual(native.mutations, 1)

        # Provider absence/visibility is not permission for a replacement POST.
        self.assertFalse(native.visible)
        with self.assertRaisesRegex(PolicyError, "observation only"):
            self.action(broker, root, native)
        self.assertEqual(native.mutations, 1)

    def test_matching_provider_ref_cannot_override_rejected_native_producer(self):
        from collegium_pipeline.transport import RemoteError

        _, journal, root, _, _, native, broker, _ = self.setup_broker(forged_producer=True)
        for _ in range(16):
            try:
                self.action(broker, root, native)
            except AdmissionHeld:
                continue
            except RemoteError:
                break
        self.assertTrue(native.visible)
        with self.assertRaisesRegex(ValueError, "original_producer"):
            self.action(broker, root, native)
        self.assertEqual(native.mutations, 1)
        self.assertFalse(any(e["kind"] == "broker_done" for e in journal.events(root)))

    def test_cached_commit_requires_the_original_changes_digest(self):
        from scripts.aggregate.ledger import Denied

        _, journal, root, _, _, native, broker, _ = self.setup_broker()
        changes = {"tests/service.py": "value = 1\n", "tests/removed.py": None}
        payload = {
            "branch": {"repositoryNameWithOwner": "org/repo", "branchName": "collegium/" + root},
            "expectedHeadOid": "a" * 40,
            "message": {"headline": "Service", "body": "service-marker"},
            "fileChanges": {
                "additions": [{"path": "tests/service.py", "contents": "dmFsdWUgPSAxCg=="}],
                "deletions": [{"path": "tests/removed.py"}],
            },
        }
        result = {"head": "b" * 40, "parent": "a" * 40, "changes_digest": digest(changes)}

        def action():
            return broker.action(
                root, "commit:0", "commit", payload, lambda: result if native.visible else None
            )

        for _ in range(16):
            try:
                self.assertEqual(action(), result)
                break
            except AdmissionHeld:
                continue
        else:
            self.fail("Original commit stayed held")
        done = next(e for e in journal.events(root) if e["kind"] == "broker_done")
        for changed in (
            {"head": result["head"], "parent": result["parent"]},
            {**result, "changes_digest": "f" * 64},
        ):
            with self.subTest(result=changed):
                journal.connection.execute(
                    "UPDATE events SET data=? WHERE sequence=?",
                    (
                        json.dumps({**done["data"], "result": changed}),
                        done["sequence"],
                    ),
                )
                with self.assertRaisesRegex(Denied, "broker_observation_provider_result_differ"):
                    action()
        self.assertEqual(native.mutations, 1)

    def test_valid_helper_commit_cannot_adopt_an_alternate_provider_commit(self):
        from scripts.aggregate.ledger import Denied

        _, journal, root, _, _, native, broker, _ = self.setup_broker()
        payload = {
            "branch": {"repositoryNameWithOwner": "org/repo", "branchName": "collegium/" + root},
            "expectedHeadOid": "a" * 40,
            "message": {"headline": "Service", "body": "service-marker"},
            "fileChanges": {
                "additions": [{"path": "tests/service.py", "contents": "dmFsdWUgPSAxCg=="}],
                "deletions": [],
            },
        }
        for _ in range(16):
            try:
                broker.action(
                    root,
                    "commit:0",
                    "commit",
                    payload,
                    lambda: {"head": "c" * 40, "parent": "a" * 40} if native.visible else None,
                )
            except AdmissionHeld:
                continue
            except Denied as error:
                self.assertEqual(str(error), "broker_observation_provider_result_differ")
                break
        else:
            self.fail("Alternate provider commit was accepted")
        self.assertEqual(native.mutations, 1)
        self.assertFalse(any(e["kind"] == "broker_done" for e in journal.events(root)))

    def test_external_match_after_positive_prepost_refusal_is_not_adopted(self):
        from scripts.aggregate.ledger import Denied

        _, journal, root, _, _, native, broker, context = self.setup_broker()
        with patch.object(
            context, "before_broker_http", side_effect=Denied("service_prepost_refusal")
        ):
            for _ in range(16):
                try:
                    self.action(broker, root, native)
                except AdmissionHeld:
                    continue
                except Denied:
                    break
        self.assertEqual(native.mutations, 0)
        native.external_visible = True
        with self.assertRaisesRegex(Denied, "no_consumed_permit|no_original_submission"):
            self.action(broker, root, native)
        self.assertEqual(native.mutations, 0)
        self.assertFalse(any(e["kind"] == "broker_done" for e in journal.events(root)))

    def test_unsupported_adapter_is_refused_before_any_reservation_or_intent(self):
        _, journal, root, _, posts, native, broker, _ = self.setup_broker()
        unsupported = PRBroker(broker.config, journal, object())
        with self.assertRaisesRegex(PolicyError, "exact native script broker"):
            unsupported.action(root, "branch", "branch", {}, lambda: None)
        self.assertEqual(posts, [])
        self.assertEqual(native.mutations, 0)
        self.assertFalse(any(e["kind"] == "broker_intent" for e in journal.events(root)))

    def test_signed_cold_restore_recovers_original_broker_with_no_live_controller(self):
        from collegium_pipeline.recovery import restore_checkpoint

        f, journal, root, flow, posts, native, broker, context = self.setup_broker()
        record = journal.record

        def cut(run, kind, value):
            if kind == "broker_done":
                raise RuntimeError("service-cut-before-done")
            return record(run, kind, value)

        with patch.object(journal, "record", side_effect=cut):
            for _ in range(16):
                try:
                    self.action(broker, root, native)
                except AdmissionHeld:
                    continue
                except RuntimeError as error:
                    self.assertIn("service-cut-before-done", str(error))
                    break
        self.assertEqual(native.mutations, 1)
        self.assertFalse(any(e["kind"] == "broker_done" for e in journal.events(root)))
        before = f.http.request.side_effect
        writer = flow.client.writer

        def ended(method, path, *args, **kwargs):
            if path == "/api/automations/" + writer["automation_id"] + "/runs/" + writer["run_id"]:
                return {
                    "id": writer["run_id"],
                    "automation_id": writer["automation_id"],
                    "status": "failed",
                    "started_at": 1,
                    "attempts": [{"id": writer["attempt_id"], "n": 1, "status": "failed"}],
                    "item": {"event": {"data": {"action": "ticket", "operation": "start"}}},
                }, {}
            return before(method, path, *args, **kwargs)

        f.http.request.side_effect = ended
        destination = Path(self.enterContext(tempfile.TemporaryDirectory()))
        before_posts = len(posts)
        restore_checkpoint(
            context.config,
            destination,
            f.source_checkpoints,
            f.http,
            None,
            profiles={config_digest(context.config): context.config},
        )
        recovered = Journal(destination / "journal.sqlite3")
        self.addCleanup(recovered.close)
        self.assertIsNone(getattr(recovered, "aggregate_native_controller", None))
        self.assertTrue(any(e["kind"] == "broker_done" for e in recovered.events(root)))
        self.assertEqual(native.mutations, 1)
        self.assertEqual(len(posts), before_posts)

"""Exact served SDK executes its own HTTP/retry code; HTTPS alone is synthetic."""

import copy
import importlib.machinery
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_aggregate_broker_write as base
import test_aggregate_client_hold as source_fx
import test_aggregate_native_state as native_fx
from test_aggregate_bindings import NATIVE
from test_checkpoint_delta import Rpc

from collegium_pipeline.domain import AdmissionHeld
from collegium_pipeline.jira_export import Export, preview
from scripts.aggregate import jira_http, jira_plan, native_execution, origin
from scripts.aggregate.ledger import Denied, digest


class JiraHttpTests(unittest.TestCase):
    fixture = base.AggregateBrokerWriteTests.fixture
    permit = base.AggregateBrokerWriteTests.permit
    setup_flow = base.AggregateBrokerWriteTests.setup_flow
    setup_broker = base.AggregateBrokerWriteTests.setup_broker

    def registered_authority(self, original, instance, *, write_retirement=True):
        """Build truthful registration metadata before any fixture binding or receipt."""
        http, owner, row, code, run, versions = original(instance)
        project = "prj_" + "e" * 32
        source_row = {
            "id": NATIVE["automation_id"],
            "project_id": project,
            "status": "paused",
            "target": {
                "kind": "script",
                "mcp_servers": [
                    {
                        "name": "atlassian-rovo",
                        "level": "project",
                        "connection": "mcpc_" + "7" * 32,
                        "tools": ["getJiraIssue", "searchJiraIssuesUsingJql", "executeWrite"],
                    }
                ],
            },
        }
        source_code = {"current": {"version": 1, "files": {"source.py": "service source"}}}
        approved = origin.binding_digest(source_row, source_code)
        p = source_fx.policy()
        p["ceilings"]["project:" + project] = copy.deepcopy(p["ceilings"]["project:A"])
        p["ceilings"]["repository:123"] = copy.deepcopy(p["ceilings"]["repository:R"])
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        recovery = Rpc(folder, owner=NATIVE["automation_id"], project=project).config[
            "recovery_store"
        ]
        source = {
            "project_id": project,
            "automation_id": NATIVE["automation_id"],
            "approved_digest": approved,
            "recovery_store": recovery,
            "namespace": "delivery",
            "repositories": {"org/repo": 123},
            "write_abandonment_guard": {
                "schema_version": "aggregate-write-retirement/v1",
                "approved_digest": approved,
            },
        }
        if not write_retirement:
            source.pop("write_abandonment_guard")
        row["target"] = {
            "kind": "script",
            "command": native_execution.COMMAND,
            "secrets": ["project/PIPELINE_CONTROL_KEY"],
            "repositories": [],
            "mcp_servers": [],
            "variables": [],
        }
        code["current"]["files"][native_execution.SETTINGS] = json.dumps(
            {
                "project_id": owner["project_id"],
                "policy": p,
                "sources": [source],
            }
        )
        owner["approved_digest"] = origin.binding_digest(row, code)
        self.authority_code = code
        return http, owner, row, code, run, versions

    def prepared(
        self,
        *,
        expired=False,
        write_handler=None,
        tickets=None,
        task=None,
        prepare_write=True,
        write_retirement=True,
    ):
        original = native_fx.AggregateNativeStateTests.fixture
        initial_policy = source_fx.policy()
        with (
            patch.object(source_fx, "policy", side_effect=lambda: copy.deepcopy(initial_policy)),
            patch.object(
                native_fx.AggregateNativeStateTests,
                "fixture",
                new=lambda instance: JiraHttpTests.registered_authority(
                    self, original, instance, write_retirement=write_retirement
                ),
            ),
        ):
            _, journal, root, flow, posts, _, _, context = self.setup_broker(mcp=True, task=task)
        path = Path(__file__).parent / "fixtures/lap_mcp_0300.py.txt"
        loader = importlib.machinery.SourceFileLoader("reviewed_lap_mcp", str(path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        sdk = importlib.util.module_from_spec(spec)
        loader.exec_module(sdk)
        writer = flow.client.writer
        self.enterContext(
            patch.dict(
                "os.environ",
                {
                    **{
                        "LAP_" + k.upper(): writer[k]
                        for k in ("automation_id", "run_id", "attempt_id")
                    },
                    "LAP_ATTEMPT_KEY": "test-only-attempt-key",
                    "LAP_API_URL": "https://agentic-platform.infrateam-dev.xyz",
                },
            )
        )
        self.enterContext(patch.object(jira_http, "JsonHttp", return_value=context.flow.access))
        requests = []

        class Response:
            def __init__(self, value):
                method = value["method"]
                self.status = 404 if expired and method == "tools/call" else 200
                self.body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": value.get("id"),
                        "result": {"protocolVersion": sdk.PROTOCOL_VERSION}
                        if method == "initialize"
                        else {
                            "structuredContent": write_handler(value["params"]["arguments"])
                            if write_handler is not None and not expired and method == "tools/call"
                            else {"id": "1", "key": "SNTEST1-1"}
                        },
                    }
                ).encode()
                self.initial = method == "initialize"

            def getheader(self, name):
                return (
                    "test-session"
                    if name == "Mcp-Session-Id" and self.initial
                    else "application/json"
                )

            def read(self):
                return self.body

            def close(self):
                pass

        class Https:
            def __init__(self, host, port, *, timeout):
                if host != "agentic-platform.infrateam-dev.xyz":
                    raise AssertionError("Unexpected host")

            def request(self, method, path, *, body, headers):
                self.value = json.loads(body)
                requests.append(self.value)

            def getresponse(self):
                return Response(self.value)

            def close(self):
                pass

        self.enterContext(patch.object(sdk.http.client, "HTTPSConnection", Https))
        task = {"title": "service", "requirements": "Verify service graph"}
        graph = {"epic": task, "tickets": tickets or []}
        policy = json.loads(Path("config/dev/jira-export.json").read_text())
        self.doc = {
            "paused": True,
            "graph": graph,
            "investigation_handoff": {
                "approval_id": policy["approval_ids"][0],
                "graph_digest": digest(graph),
            },
        }
        engine = Mock(journal=journal)
        engine.load.side_effect = lambda _: self.doc
        self.doc["jira_export"] = {
            "plan_digest": digest(preview(engine, root, policy)),
            "issues": {},
            "links": {},
        }
        self.export = Export(engine, root, policy, Mock())
        self.export.record["metered_mcp"] = jira_http.current_mcp(context)
        operation = jira_plan.operation(self.export, "jira:create:epic")
        wanted = None
        if prepare_write:
            for _ in range(16):
                try:
                    wanted = context.prepare_broker(operation)
                    break
                except AdmissionHeld:
                    continue
            else:
                self.fail("No semantic write permit")
        return journal, root, posts, context, operation, wanted, sdk, requests

    def call(self, context, operation, wanted, sdk):
        with context.broker_scope(operation, wanted):
            journal = context.client.journal
            identity = digest(
                {
                    "run": operation["run_id"],
                    "key": operation["key"],
                    "operation": operation["operation"],
                    "payload": operation["payload"],
                }
            )
            journal.record(
                operation["run_id"],
                "broker_intent",
                {
                    "key": operation["key"],
                    "identity": identity,
                    "operation": operation["operation"],
                },
            )
            journal.checkpoint(operation)
            conn = jira_http.connection(context, operation, wanted, export=self.export, sdk=sdk)
            return conn.call("executeWrite", **operation["payload"]["arguments"])

    def test_exact_native_sdk_write_consumes_one_grant_and_saves_direct_reply(self):
        journal, root, _, context, operation, wanted, sdk, requests = self.prepared()
        self.assertEqual(
            self.call(context, operation, wanted, sdk), {"id": "1", "key": "SNTEST1-1"}
        )
        self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 1)
        self.assertEqual(
            sum(e["kind"] == "aggregate_permit_consumed" for e in journal.events(root)), 1
        )
        self.assertEqual(sum(e["kind"] == "jira_http_reply" for e in journal.events(root)), 1)

    def test_sdk_404_retry_cannot_send_a_second_physical_write(self):
        journal, root, _, context, operation, wanted, sdk, requests = self.prepared(expired=True)
        with self.assertRaisesRegex(Denied, "original_submission_requires_reconciliation"):
            self.call(context, operation, wanted, sdk)
        self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 1)
        self.assertEqual(sum(r["method"] == "initialize" for r in requests), 2)
        self.assertEqual(
            sum(e["kind"] == "aggregate_permit_consumed" for e in journal.events(root)), 1
        )
        self.assertFalse(any(e["kind"] == "jira_http_reply" for e in journal.events(root)))

    def test_graph_change_after_connection_creation_refuses_before_socket(self):
        journal, root, _, context, operation, wanted, sdk, requests = self.prepared()
        with context.broker_scope(operation, wanted):
            conn = jira_http.connection(context, operation, wanted, export=self.export, sdk=sdk)
            self.doc["paused"] = False
            from collegium_pipeline.jira_export import ExportError

            with self.assertRaises(ExportError):
                conn.call("executeWrite", **operation["payload"]["arguments"])
        self.assertEqual(requests, [])
        self.assertFalse(
            any(e["kind"] == "aggregate_permit_consumed" for e in journal.events(root))
        )

    def test_same_alias_with_new_source_approved_connection_cannot_use_old_grant(self):
        from scripts.aggregate import origin

        journal, root, _, context, operation, wanted, sdk, requests = self.prepared()
        path = "/api/automations/" + context.client.writer["automation_id"]
        row, _ = context.flow.access.request("GET", path)
        code, _ = context.flow.access.request("GET", path + "/code")
        row["target"]["mcp_servers"][0]["connection"] = "mcpc_" + "8" * 32
        context.source_pin["approved_digest"] = origin.binding_digest(row, code)
        with context.broker_scope(operation, wanted):
            with self.assertRaisesRegex(Denied, "original_reference_differ"):
                jira_http.connection(context, operation, wanted, export=self.export, sdk=sdk)
        self.assertEqual(requests, [])
        self.assertFalse(
            any(e["kind"] == "aggregate_permit_consumed" for e in journal.events(root))
        )

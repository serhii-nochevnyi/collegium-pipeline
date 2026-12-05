"""Approved service graph through actual guarded SDK and signed write settlements."""

import contextlib
import copy
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_aggregate_client_hold as source_fx
import test_aggregate_jira_http as base
from test_aggregate_accounting import policy as original_policy

from collegium_pipeline.domain import AdmissionHeld
from scripts.aggregate import jira_export, jira_receipts, writes


class JiraExportTests(unittest.TestCase):
    fixture = base.JiraHttpTests.fixture
    permit = base.JiraHttpTests.permit
    setup_flow = base.JiraHttpTests.setup_flow
    setup_broker = base.JiraHttpTests.setup_broker
    prepared = base.JiraHttpTests.prepared

    def scenario(self, *, children=False, write_retirement=True, prepare_write=True, epic=False):
        issues, links, calls = {}, [], []

        def write(args):
            calls.append(copy.deepcopy(args))
            data = args["inputs"]
            if args["name"] == "createJiraIssueLink":
                links.append((data["inwardIssue"], data["outwardIssue"]))
                return {}
            key = "SNTEST1-" + str(len(issues) + 1)
            issues[key] = {
                "id": str(len(issues) + 1),
                "key": key,
                "fields": {
                    "project": {"id": "16981"},
                    "issuetype": {"id": "10000" if data["issueType"] == "Epic" else "10002"},
                    "labels": data["labels"],
                    "parent": {"key": data.get("parent")},
                },
            }
            return {"id": issues[key]["id"], "key": key}

        task = {"title": "service child", "requirements": "Verify service graph"}
        tickets = (
            [
                {"key": "A", "task": task, "depends_on": []},
                {"key": "B", "task": task, "depends_on": ["A"]},
            ]
            if children
            else []
        )

        def service_policy():
            value = original_policy()
            if epic:
                value["ceilings"]["epic:*"] = copy.deepcopy(value["ceilings"]["epic:E"])
            value["write_slots"] = 4 if children else 2
            return value

        # Configure capacity before bindings, authority state or root registration.
        with patch.object(source_fx, "policy", side_effect=service_policy):
            journal, root, posts, context, operation, wanted, sdk, requests = self.prepared(
                write_handler=write,
                tickets=tickets,
                write_retirement=write_retirement,
                prepare_write=write_retirement and prepare_write,
            )

        def read(tool, **args):
            if tool == "searchJiraIssuesUsingJql":
                marker = args["jql"].split('labels = "')[1][:-1]
                return {
                    "issues": [
                        copy.deepcopy(i) for i in issues.values() if marker in i["fields"]["labels"]
                    ],
                    "isLast": True,
                }
            self.assertEqual(tool, "getJiraIssue")
            issue = copy.deepcopy(issues[args["issueIdOrKey"]])
            issue["fields"]["issuelinks"] = [
                {"type": {"id": "10000"}, "outwardIssue": {"key": b}}
                for a, b in links
                if a == issue["key"]
            ]
            return issue

        self.export.connection.call.side_effect = read
        return journal, root, context, sdk, requests, calls, issues, operation

    def finish(self, context, sdk):
        for _ in range(90):
            try:
                return jira_export.run(self.export, context, sdk=sdk)
            except AdmissionHeld as exc:
                if str(exc) == "jira_write_retired_before_socket":
                    raise
                continue
        self.fail("No verified export after bounded grant/settlement ticks")

    def dispatch_finish(self, context, sdk):
        from collegium_pipeline.jira_export import dispatch
        from scripts.aggregate.ledger import digest

        event = {
            "action": "epic",
            "operation": "export-jira",
            "run_id": self.export.root,
            "profile": "working",
            "plan_digest": digest(self.export.plan),
        }
        self.export.engine.config = context.config
        with (
            patch.dict("sys.modules", {"lap_mcp": sdk}),
            patch.object(sdk, "connection", return_value=self.export.connection),
            patch("collegium_pipeline.decision_handoff.person_run"),
        ):
            held = 0
            for _ in range(90):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    status = dispatch(
                        self.export.engine,
                        event,
                        self.export.policy,
                        context.client.journal,
                        context.flow.access,
                        context.client.native,
                    )
                line = next(
                    line
                    for line in output.getvalue().splitlines()
                    if line.startswith("COLLEGIUM_EPIC_RESULT=")
                )
                value = json.loads(line.split("=", 1)[1])
                self.assertTrue(value["paused"])
                self.assertFalse(value["agent_started"])
                if status == 0:
                    self.assertGreater(held, 0)
                    return value["export"]
                self.assertEqual(status, 2)
                self.assertEqual(value["admission"]["state"], "held")
                self.assertTrue(
                    all(v["state"] == "verified" for v in value["export"]["issues"].values())
                )
                held += 1
        self.fail("No verified manual dispatch after bounded grant/settlement ticks")

    def test_graph_creates_and_settles_once_then_repeat_has_no_writes(self):
        journal, root, context, sdk, requests, calls, issues, _ = self.scenario(children=True)
        result = copy.deepcopy(self.dispatch_finish(context, sdk))
        self.assertEqual(result["state"], "verified")
        self.assertEqual(len(calls), 4)
        self.assertEqual(len(issues), 3)
        self.assertEqual(sum(r["method"] == "tools/call" for r in requests), 4)
        self.assertEqual(sum(e["kind"] == "broker_done" for e in journal.events(root)), 4)
        phases = writes.documents(context.flow, root)
        self.assertEqual(sum(k.startswith("write-settle:") for k in phases), 4)
        self.assertEqual(self.finish(context, sdk), result)
        self.assertEqual(len(calls), 4)

    def test_warm_export_mapping_survives_real_epic_save_before_checkpoint(self):
        self.check_warm_export_completion()

    def test_warm_export_dependency_link_survives_real_epic_save_before_checkpoint(self):
        self.check_warm_export_completion(stage="link")

    def test_warm_final_export_state_survives_real_epic_save_before_checkpoint(self):
        self.check_warm_export_completion(stage="final")

    def test_warm_export_broker_receipt_before_document_save_keeps_original_mapping(self):
        self.check_warm_export_completion(stage="broker")

    def check_warm_export_completion(self, *, stage="issue"):
        import base64

        from collegium_pipeline import aggregate_recovery
        from collegium_pipeline.epics import Epics
        from scripts.aggregate import bindings

        setup = self.setup_broker
        captured = {}

        def capture(*args, **kwargs):
            result = setup(*args, **{**kwargs, "epic": True})
            captured["source"] = result[0]
            return result

        with patch.object(self, "setup_broker", side_effect=capture):
            journal, root, context, sdk, requests, calls, _, _ = self.scenario(
                prepare_write=False, epic=True, children=stage in {"link", "final"}
            )
        from collegium_pipeline.domain import digest

        self.doc.update(state="paused", graph_digest=digest(self.doc["graph"]))
        journal.connection.execute(
            "UPDATE epics SET document=? WHERE run_id=?",
            (json.dumps(self.doc, sort_keys=True), root),
        )
        self.export.engine.save.side_effect = lambda rid, doc: Epics.save(
            self.export.engine, rid, doc
        )
        save = self.export.engine.save.side_effect

        def cut(rid, doc):
            result = save(rid, doc)
            record = doc["jira_export"]
            reached = stage != "broker" and (
                record["issues"].get("epic", {}).get("state") == "verified"
                if stage == "issue"
                else any(v.get("state") == "verified" for v in record["links"].values())
                if stage == "link"
                else record.get("state") == "verified"
            )
            if reached:
                captured["checkpoint"], captured["value"] = captured[
                    "source"
                ].source_checkpoints.get()
                raise OSError("cut after real epic save before checkpoint")
            return result

        record = journal.record

        def cut_broker(rid, kind, value):
            result = record(rid, kind, value)
            if stage == "broker" and kind == "broker_done":
                captured["checkpoint"], captured["value"] = captured[
                    "source"
                ].source_checkpoints.get()
                raise OSError("cut after broker receipt before real epic save")
            return result

        with (
            patch.object(self.export.engine, "save", side_effect=cut),
            patch.object(journal, "record", side_effect=cut_broker),
        ):
            with self.assertRaisesRegex(OSError, "real epic save"):
                self.finish(context, sdk)
        self.assertEqual(len(calls), 1 if stage in {"issue", "broker"} else 4)
        before = tuple(journal.connection.iterdump())
        data = base64.b64decode(captured["value"]["journal"])
        actual = bindings._source_journal_custody(
            data, context.client.policy, context.client.binding["authority"]["project_id"]
        )
        with patch.dict(
            "sys.modules", {"lap_mcp": SimpleNamespace(connection=lambda _: self.export.connection)}
        ):
            observed = aggregate_recovery._snapshot_observations(
                context.config,
                journal,
                context.http,
                None,
                actual["events"]["last_sequence"],
                context.key,
                context.artifacts,
            )
            proof = observed[1]
        for _ in range(2):
            self.assertEqual(
                aggregate_recovery._memory_matches(
                    journal,
                    data,
                    actual,
                    captured["checkpoint"],
                    captured["value"],
                    [],
                    brokers=proof,
                ),
                [],
            )
        from collegium_pipeline.domain import PolicyError
        from collegium_pipeline.store import Journal

        forged = Journal(":memory:")
        self.addCleanup(forged.close)
        journal.connection.backup(forged.connection)
        changed = copy.deepcopy(self.doc)
        changed["jira_export"]["issues"]["epic"]["key"] = "SNTEST1-999"
        forged.connection.execute(
            "UPDATE epics SET document=? WHERE run_id=?", (json.dumps(changed), root)
        )
        with self.assertRaisesRegex(PolicyError, "export document differs"):
            aggregate_recovery._memory_matches(
                forged, data, actual, captured["checkpoint"], captured["value"], [], brokers=proof
            )
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(len(calls), 1 if stage in {"issue", "broker"} else 4)
        self.assertEqual(
            sum(r["method"] == "tools/call" for r in requests),
            1 if stage in {"issue", "broker"} else 4,
        )
        self.assertEqual(self.finish(context, sdk)["state"], "verified")
        self.assertEqual(len(calls), 1 if stage in {"issue", "broker"} else 4)

    def test_direct_receipt_recovers_after_interruption_before_done(self):
        journal, root, context, sdk, _, calls, _, operation = self.scenario()
        original = jira_receipts.verify
        with patch.object(
            jira_receipts,
            "verify",
            side_effect=RuntimeError("fixture interrupted after durable direct receipt"),
        ):
            with self.assertRaises(RuntimeError):
                jira_export.run(self.export, context, sdk=sdk)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sum(e["kind"] == "jira_http_reply" for e in journal.events(root)), 1)
        self.assertEqual(
            original(context.config, self.export, operation), {"id": "1", "key": "SNTEST1-1"}
        )
        journal.connection.execute(
            "CREATE TABLE epics (run_id TEXT PRIMARY KEY, document TEXT NOT NULL)"
        )
        journal.connection.execute("INSERT INTO epics VALUES(?,?)", (root, json.dumps(self.doc)))
        for _ in range(2):
            recovered = jira_export.reconcile(
                context.config, journal, operation, connection=self.export.connection
            )
            self.assertEqual(recovered["result"], {"id": "1", "key": "SNTEST1-1"})
        from collegium_pipeline.recovery import reconcile_broker

        with patch.dict(
            "sys.modules", {"lap_mcp": SimpleNamespace(connection=lambda _: self.export.connection)}
        ):
            observed = reconcile_broker(context.config, journal, None, operation)
            self.assertEqual(observed["result"], {"id": "1", "key": "SNTEST1-1"})
        self.finish(context, sdk)
        self.assertEqual(len(calls), 1)

    def test_visible_marker_without_original_reply_never_reposts_or_adopts(self):
        journal, root, context, sdk, _, calls, _, _ = self.scenario()
        with patch.object(jira_receipts, "verify", side_effect=RuntimeError("fixture interrupted")):
            with self.assertRaises(RuntimeError):
                jira_export.run(self.export, context, sdk=sdk)
        # Synthetic lost-checkpoint cut: original response is not in this restored view.
        journal.connection.execute(
            "DELETE FROM events WHERE run_id=? AND kind='jira_http_reply'", (root,)
        )
        for _ in range(2):
            with self.assertRaisesRegex(AdmissionHeld, "original_response"):
                jira_export.run(self.export, context, sdk=sdk)
        self.assertEqual(len(calls), 1)
        self.assertFalse(any(e["kind"] == "broker_done" for e in journal.events(root)))

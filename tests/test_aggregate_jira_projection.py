"""One real pinned SDK transition with signed permit/ACK fixtures; no live Jira."""

import copy
import json
import unittest
from unittest.mock import patch

import test_aggregate_jira_http as base
import test_jira_projection_apply as legacy

from collegium_pipeline.domain import AdmissionHeld, Task, digest
from collegium_pipeline.jira_projection import preview
from collegium_pipeline.jira_projection_apply import (
    apply,
    completed,
    intents,
    not_started,
    pending,
    reconcile,
)
from collegium_pipeline.recovery import reconcile_broker
from scripts.aggregate import jira_projection, jira_receipts, writes


class JiraProjectionTests(unittest.TestCase):
    fixture = base.JiraHttpTests.fixture
    permit = base.JiraHttpTests.permit
    setup_flow = base.JiraHttpTests.setup_flow
    setup_broker = base.JiraHttpTests.setup_broker
    prepared = base.JiraHttpTests.prepared

    def scenario(self, *, write_retirement=True):
        jira = legacy.Jira()
        task = Task("jira", "123", "org/repo", "Example", "<p>Requirement</p>")
        journal, root, _, context, _, _, sdk, requests = self.prepared(
            task=task,
            prepare_write=False,
            write_retirement=write_retirement,
            write_handler=lambda args: jira.call("executeWrite", **args),
        )
        self.journal, self.root, self.context, self.jira, self.sdk, self.requests = (
            journal,
            root,
            context,
            jira,
            sdk,
            requests,
        )
        self.run = {"run_id": root, "state": "queued", "head": None}
        self.policy = {
            "schema_version": "jira-projection/v1",
            "cloud_id": "11111111-1111-1111-1111-111111111111",
            "repository": "org/repo",
            "projects": {
                "1": {
                    "queued": {"from_status_ids": ["10"], "status_id": "20", "transition_id": "31"}
                }
            },
        }
        self.permission = {
            "schema_version": "jira-projection-write/v1",
            "enabled": True,
            "issue_ids": ["123"],
        }
        self.plan = preview(task, self.run, self.policy, jira.issue)
        self.key = digest(self.plan)
        journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS deliveries "
            "(run_id TEXT PRIMARY KEY, document TEXT NOT NULL)"
        )
        journal.connection.execute(
            "INSERT INTO deliveries VALUES(?,?)", (root, json.dumps(self.run))
        )
        self.enterContext(patch.dict("sys.modules", {"lap_mcp": sdk}))

    def call(self):
        return apply(self.journal, self.run, self.policy, self.permission, self.key, self.jira)

    def finish(self):
        for _ in range(32):
            try:
                return self.call()
            except AdmissionHeld:
                continue
        self.fail("No settled original projection")

    def test_one_transition_then_settlement_and_repeat_observes(self):
        self.scenario()
        result = self.finish()
        self.assertEqual(result["status"], "projected")
        self.assertEqual(result["attribution"], "original_response_and_readback")
        self.assertEqual(len(self.jira.posts), 1)
        self.assertEqual(sum(r["method"] == "tools/call" for r in self.requests), 1)
        self.assertEqual(
            sum(e["kind"] == "aggregate_permit_consumed" for e in self.journal.events(self.root)), 1
        )
        self.assertEqual(
            sum(
                k.startswith("write-settle:")
                for k in writes.documents(self.context.flow, self.root)
            ),
            1,
        )
        self.assertEqual(pending(self.journal), [])
        self.assertEqual(self.call()["status"], "already_projected")
        self.assertEqual(len(self.jira.posts), 1)

    def interrupt_after_reply(self):
        original = jira_receipts.verify
        with patch.object(
            jira_receipts,
            "verify",
            side_effect=RuntimeError("fixture interrupted after response checkpoint"),
        ):
            with self.assertRaises(RuntimeError):
                for _ in range(32):
                    try:
                        self.call()
                    except AdmissionHeld:
                        continue
        self.assertEqual(len(self.jira.posts), 1)
        self.assertFalse(any(e["kind"] == "broker_done" for e in self.journal.events(self.root)))
        return original

    def test_original_reply_reconciles_without_controller_then_resumes_once(self):
        self.scenario()
        self.interrupt_after_reply()
        operation = intents(self.journal, self.root)[0]
        self.assertFalse(not_started(self.journal, operation))
        doc = jira_projection.documents(self.journal, self.root, operation["key"])[0]
        target = jira_projection.Projection(self.context.config, self.journal, doc, self.jira)
        semantic = target.operation()
        self.journal.aggregate_native_controller = None
        before = copy.deepcopy(self.journal.events(self.root))
        with patch.object(self.sdk, "connection", return_value=self.jira):
            for _ in range(2):
                self.assertEqual(
                    reconcile_broker(self.context.config, self.journal, None, semantic)["status"],
                    "projected",
                )
                self.assertEqual(
                    reconcile(self.journal, operation, self.jira, config=self.context.config)[
                        "status"
                    ],
                    "projected",
                )
        self.assertEqual(self.journal.events(self.root), before)
        self.journal.aggregate_native_controller = self.context
        self.finish()
        self.assertEqual(len(self.jira.posts), 1)

    def test_target_status_without_original_response_is_not_causal_completion(self):
        self.scenario()
        self.interrupt_after_reply()
        # Synthetic restored checkpoint cut, not a live journal repair.
        self.journal.connection.execute(
            "DELETE FROM events WHERE run_id=? AND kind='jira_http_reply'", (self.root,)
        )
        operation = intents(self.journal, self.root)[0]
        result = reconcile(self.journal, operation, self.jira, config=self.context.config)
        self.assertEqual(result["status"], "reconciling")
        self.assertEqual(result["attribution"], "unproven")
        self.assertEqual(result["reconciliation_writes"], 0)
        for _ in range(2):
            with self.assertRaisesRegex(AdmissionHeld, "original_response"):
                self.call()
        self.assertEqual(completed(self.journal, operation), [])
        self.assertEqual(len(self.jira.posts), 1)

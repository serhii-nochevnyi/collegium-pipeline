"""Known terminal non-applied ACK recovery; no actual native deployment claim."""

import copy
import json
import unittest
from unittest.mock import patch

import test_aggregate_ack as ack_fx

from scripts.aggregate import client_hold, sources, state_file
from scripts.aggregate.ledger import Denied


class AggregateAckRecoveryTests(unittest.TestCase):
    fixture = ack_fx.AggregateAckTests.fixture
    held_fixture = ack_fx.AggregateAckTests.held_fixture

    def failed_ack(self, *, queued=False, record=True):
        f, journal, root, held, started = self.held_fixture()
        wanted = started["request_digest"]
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            held.observe(root, wanted, f.http)
        ack = held.prepare_ack(root, wanted)["payload"]["data"]["ack"]
        # A source refusal is a successful authority fallback commit, not a
        # failed current archive producer. It keeps the exact original reply.
        writer = {**f.writer, "run_id": "run_" + "9" * 32, "attempt_id": "att_" + "8" * 32}
        owner = {k: writer[k] for k in ("project_id", "automation_id")}
        from test_aggregate_commands import command
        from test_aggregate_custody import KEY

        f.observed_blob = f.blob
        f.blob = state_file.prepare(f.blob, f.policy, owner, writer, KEY, command("status"))
        f.run.update(id=writer["run_id"], ended_at=30)
        f.run["attempts"][0].update(id=writer["attempt_id"], n=1, ended_at=30)
        item = "itm_1796253264547003848_e8adb07edc0f"
        f.run["item_id"] = item
        f.run["item"]["id"] = item
        f.run["item"]["event"]["data"] = {"action": "aggregate", "operation": "ack", "ack": ack}
        f.versions["current"] = 3
        f.versions["versions"][0].update(version=3, written_by_attempt=writer["attempt_id"])
        if record:
            held.record_ack_receipt(
                root, wanted, item_id=item, native_run=None if queued else writer["run_id"]
            )
        original_download = f.download

        def download(argv, **kwargs):
            self.assertIn("/state?version=3", kwargs["input"])
            return original_download(
                argv,
                **{
                    **kwargs,
                    "input": kwargs["input"].replace("/state?version=3", "/state?version=2"),
                },
            )

        return f, journal, root, held, wanted, ack, download

    def test_terminal_refusal_renews_once_then_completes_ack_without_repeating_the_request(self):
        f, journal, root, held, wanted, old_ack, download = self.failed_ack()
        before = copy.deepcopy(client_hold.pending(journal, root)["document"])
        with patch.object(sources.subprocess, "run", side_effect=download):
            result = held.rearm_ack(root, wanted, f.http)
        self.assertTrue(result["retry_ready"])
        self.assertFalse(result["may_post"])
        self.assertFalse(result["native_grant"])
        self.assertEqual(client_hold.pending(journal, root)["document"], before)
        prepared = held.prepare_ack(root, wanted)
        ack = prepared["payload"]["data"]["ack"]
        self.assertNotEqual(ack["id"], old_ack["id"])
        self.assertEqual(ack["request"], old_ack["request"])
        self.assertEqual(ack["receipt_digest"], old_ack["receipt_digest"])
        self.assertFalse(held.prepare_ack(root, wanted)["may_post"])
        latest = ack_fx.AggregateAckTests.committed_ack(self, f, ack, extra=1)
        with patch.object(sources.subprocess, "run", side_effect=latest):
            self.assertTrue(held.confirm_ack(root, wanted, f.http)["acknowledged"])
        self.assertIsNone(client_hold.pending(journal, root))
        self.assertEqual(
            len(
                [
                    e
                    for e in journal.events(root)
                    if e["kind"] == "aggregate_ack_terminal_not_applied"
                ]
            ),
            1,
        )

    def test_queued_ack_can_resolve_its_exact_native_run_by_known_item(self):
        f, journal, root, held, wanted, _, download = self.failed_ack(queued=True)
        self.assertIsNone(
            journal.connection.execute(
                "SELECT native_run FROM aggregate_client_ack_intents"
            ).fetchone()[0]
        )
        with patch.object(sources.subprocess, "run", side_effect=download):
            result = held.rearm_ack(root, wanted, f.http)
        self.assertTrue(result["retry_ready"])
        proof = [
            e["data"]
            for e in journal.events(root)
            if e["kind"] == "aggregate_ack_terminal_not_applied"
        ][0]
        self.assertEqual(proof["terminal"]["run_id"], f.run["id"])
        self.assertEqual(proof["terminal"]["item_id"], f.run["item_id"])

    def test_unknown_running_or_wrong_native_ack_never_rearms(self):
        for problem in ("unknown", "running", "wrong_event", "old_archive"):
            with self.subTest(problem=problem):
                f, journal, root, held, wanted, _, download = self.failed_ack(
                    record=problem != "unknown"
                )
                if problem == "running":
                    f.run["status"] = f.run["attempts"][0]["status"] = "running"
                elif problem == "wrong_event":
                    f.run["item"]["event"]["data"] = {"action": "unrelated"}
                elif problem == "old_archive":
                    observed = json.loads(
                        journal.connection.execute(
                            "SELECT document FROM aggregate_client_observations"
                        ).fetchone()[0]
                    )
                    observed["native"]["version"] = 4
                    journal.connection.execute(
                        "UPDATE aggregate_client_observations SET document=?",
                        (json.dumps(observed),),
                    )
                    journal.connection.commit()
                original = journal.connection.execute(
                    "SELECT document FROM aggregate_client_ack_intents"
                ).fetchone()[0]
                with patch.object(sources.subprocess, "run", side_effect=download):
                    with self.assertRaises(Denied):
                        held.rearm_ack(root, wanted, f.http)
                self.assertEqual(
                    journal.connection.execute(
                        "SELECT document FROM aggregate_client_ack_intents"
                    ).fetchone()[0],
                    original,
                )
                self.assertEqual(client_hold.pending(journal, root)["state"], 1)
                self.assertFalse(held.prepare_ack(root, wanted)["may_post"])

    def test_cancelled_ack_can_rearm_against_a_later_successful_current_archive(self):
        f, journal, root, held, wanted, _, download = self.failed_ack()
        cancelled = copy.deepcopy(f.run)
        cancelled["status"] = cancelled["attempts"][0]["status"] = "cancelled"
        from test_aggregate_commands import command
        from test_aggregate_custody import KEY

        writer = {**f.writer, "run_id": "run_" + "a" * 32, "attempt_id": "att_" + "b" * 32}
        f.blob = state_file.prepare(
            f.observed_blob,
            f.policy,
            {k: writer[k] for k in ("project_id", "automation_id")},
            writer,
            KEY,
            command("status"),
        )
        f.run.update(id=writer["run_id"])
        f.run["attempts"][0]["id"] = writer["attempt_id"]
        f.run["item"]["id"] = f.run["item_id"] = "itm_1796253264547003849_e8adb07edc0a"
        f.run["item"]["event"]["data"] = {"action": "observe_only"}
        f.versions["versions"][0]["written_by_attempt"] = writer["attempt_id"]
        old_get = f.http.request.side_effect

        def get(method, path):
            if path.endswith("/runs/" + cancelled["id"]):
                self.assertEqual(method, "GET")
                return copy.deepcopy(cancelled), {}
            return old_get(method, path)

        f.http.request.side_effect = get
        with patch.object(sources.subprocess, "run", side_effect=download):
            self.assertTrue(held.rearm_ack(root, wanted, f.http)["retry_ready"])
        proof = [
            e["data"]
            for e in journal.events(root)
            if e["kind"] == "aggregate_ack_terminal_not_applied"
        ][0]
        self.assertEqual(proof["terminal"]["status"], "cancelled")

"""Read an original held response after a code transition; no journal rebind."""

import copy
import io
import json
import tarfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_aggregate_native_reply as replies
import test_aggregate_upgrade_transition as transitions

from scripts.aggregate import actor, client_hold, native_execution, native_reply, origin, sources
from scripts.aggregate.ledger import Denied


class RetainedReceiptLineageTests(unittest.TestCase):
    fixture = replies.AggregateNativeReplyTests.fixture
    held_fixture = replies.AggregateNativeReplyTests.held_fixture
    transition = transitions.AuthorityUpgradeTransitionTests.transition

    def prepared(self):
        f, journal, root, client, started = self.held_fixture()
        f.journal, f.root, f.client, f.started = journal, root, client, started
        original = f.http.request.side_effect

        def idle(method, path):
            value, metadata = original(method, path)
            if path == "/api/automations/" + f.writer["automation_id"]:
                value["running_run_id"] = None
            return value, metadata

        f.http.request.side_effect = idle
        return f, {k: f.writer[k] for k in ("project_id", "automation_id")}

    def capture(self, f):
        from scripts.aggregate import bindings

        return bindings.capture_upgrade(f.binding, f.policy, f.writer["project_id"], f.http)

    def committed(self, *, legacy=False):
        from test_aggregate_custody import KEY

        from scripts.aggregate import state_file

        f, _, config, writer, event, plan, row, run, directory = self.transition()
        old_run = copy.deepcopy(f.run)
        if legacy:
            plan["schema_version"] = "aggregate-upgrade-capture/v1"
            del plan["receipt_producers"]
            previous_get = f.http.request.side_effect

            def legacy_code(method, url):
                value, metadata = previous_get(method, url)
                if url.endswith("/code"):
                    value["current"]["files"][native_execution.UPGRADE] = json.dumps(plan)
                return value, metadata

            f.http.request.side_effect = legacy_code
        actor.upgrade_exchange(directory, config, writer, event, f.http, KEY, plan)
        current_blob = (directory / state_file.NAME).read_bytes()
        run["status"] = "succeeded"
        run["attempts"][0].update(status="succeeded", ended_at=12)
        f.run.clear()
        f.run.update(copy.deepcopy(run))
        f.versions.update(
            current=3,
            versions=[
                {
                    "version": 3,
                    "committed_at": 12,
                    "written_by_attempt": writer["attempt_id"],
                    "is_current": True,
                }
            ],
        )
        row["running_run_id"] = None
        original = f.http.request.side_effect
        path = "/api/automations/" + writer["automation_id"]

        def read(method, url):
            if url == path + "/runs/" + old_run["id"]:
                self.assertEqual(method, "GET")
                return copy.deepcopy(old_run), {}
            return original(method, url)

        f.http.request.side_effect = read
        code, _ = read("GET", path + "/code")
        binding = copy.deepcopy(f.binding)
        binding["authority"]["approved_digest"] = origin.binding_digest(row, code)

        def download(argv, **kwargs):
            self.assertNotIn("--location", argv)
            self.assertNotIn(KEY, kwargs["input"])
            # The predecessor archive may already have expired after upgrade.
            self.assertIn("/state?version=3", kwargs["input"])
            data = current_blob
            with tarfile.open(argv[argv.index("--output") + 1], "w") as archive:
                member = tarfile.TarInfo(state_file.NAME)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
            return SimpleNamespace(returncode=0)

        return f, binding, row, code, download, path

    def test_exact_old_response_remains_observable_without_rebinding_or_resubmission(self):
        f, binding, _, _, download, _ = self.committed()
        held = copy.deepcopy(client_hold.pending(f.journal, f.root))
        with patch.object(sources.subprocess, "run", side_effect=download):
            result = native_reply.read(binding, f.policy, f.writer["project_id"], f.http, f.request)
            self.assertEqual(
                native_reply.read(binding, f.policy, f.writer["project_id"], f.http, f.request),
                result,
            )
        self.assertEqual(result["request"], held["document"]["request"])
        self.assertEqual(result["request"]["id"], f.request["id"])
        self.assertEqual(result["native"]["code_ref"], "v4")
        self.assertEqual(
            json.loads(result["receipt"])["body"]["producer"]["run_id"], f.original["id"]
        )
        self.assertFalse(result["native_grant"])
        self.assertEqual(client_hold.pending(f.journal, f.root), held)
        self.assertEqual(f.client.binding, f.binding)
        self.assertTrue(all(c.args[0] == "GET" for c in f.http.request.call_args_list))

    def test_wrong_captured_producer_code_cannot_authorize_an_old_response(self):
        f, binding, row, code, download, path = self.committed()
        plan = json.loads(code["current"]["files"][native_execution.UPGRADE])
        next(iter(plan["receipt_producers"].values()))["code_ref"] = "v99"
        code["current"]["files"][native_execution.UPGRADE] = json.dumps(plan)
        binding["authority"]["approved_digest"] = origin.binding_digest(row, code)
        original = f.http.request.side_effect

        def forged(method, url):
            return (copy.deepcopy(code), {}) if url == path + "/code" else original(method, url)

        f.http.request.side_effect = forged
        with patch.object(sources.subprocess, "run", side_effect=download):
            with self.assertRaisesRegex(Denied, "reply_upgrade_receipt_lineage_differ"):
                native_reply.read(binding, f.policy, f.writer["project_id"], f.http, f.request)
        self.assertEqual(client_hold.pending(f.journal, f.root)["state"], 1)

    def test_v1_transition_remains_valid_without_inventing_historical_reply_permission(self):
        f, binding, _, _, download, _ = self.committed(legacy=True)
        with patch.object(sources.subprocess, "run", side_effect=download):
            with self.assertRaisesRegex(Denied, "reply_no_reviewed_upgrade_lineage"):
                native_reply.read(binding, f.policy, f.writer["project_id"], f.http, f.request)
        self.assertEqual(client_hold.pending(f.journal, f.root)["state"], 1)

    def test_upgraded_authority_cannot_reset_accounting_when_history_is_missing(self):
        f, binding, _, _, _, _ = self.committed()
        f.versions.update(current=None, versions=[])
        execution = {"writer": f.writer, "binding": binding["authority"], "base_version": None}
        with self.assertRaisesRegex(Denied, "authority_upgrade_cannot_bootstrap_missing_history"):
            native_execution.loaded_base(f.http, execution, None, f.policy, "unused-fixture-key")

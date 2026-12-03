"""GET-only native-shaped reply custody; not live DEV acceptance."""

import copy
import io
import json
import subprocess
import tarfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import test_aggregate_native_state as native_fx
from test_aggregate_accounting import policy, request
from test_aggregate_commands import command
from test_aggregate_custody import KEY

from scripts.aggregate import client_hold, native_reply, sources, state_file
from scripts.aggregate.ledger import Denied, digest
from scripts.aggregate.origin import DEV
from scripts.aggregate.transport import JsonHttp as NativeJsonHttp


class AggregateNativeReplyTests(unittest.TestCase):
    def held_fixture(self):
        from test_aggregate_client_hold import AggregateClientHoldTests

        f = self.fixture()
        _, journal, root, _, op, _, _, p, _ = AggregateClientHoldTests.fixture(self)
        f.policy = p
        f.binding.update(epoch=p["epoch"], policy_digest=digest(p))
        held = client_hold.Holds(
            journal, f.binding, p, f.binding["authority"]["project_id"], op["origin"]
        )
        started = held.begin(root, op)
        f.request = held.prepare_submission(root, started["request_digest"])["payload"]["data"][
            "request"
        ]
        f.run["item"]["event"]["data"]["request"] = f.request
        f.original = copy.deepcopy(f.run)
        f.blob = state_file.prepare(
            None,
            p,
            {k: f.writer[k] for k in ("project_id", "automation_id")},
            f.writer,
            KEY,
            op,
            request=f.request,
        )
        return f, journal, root, held, started

    def fixture(self):
        http, owner, row, code, run, versions = native_fx.AggregateNativeStateTests().fixture()
        http.headers = {"X-Api-Key": "caller-viewer-only"}

        def metadata_transport(origin, headers, timeout):
            self.assertEqual((origin, headers, timeout), (DEV, http.headers, 3))
            return http

        self.enterContext(patch.object(native_reply, "JsonHttp", side_effect=metadata_transport))
        p, root = policy(), request()
        writer = {
            "project_id": owner["project_id"],
            "automation_id": owner["automation_id"],
            "run_id": run["id"],
            "attempt_id": run["attempts"][0]["id"],
        }
        op = command("reserve", request=root)
        wanted = {"id": str(uuid4()), "root": root["root"], "command": op}
        run["item"] = {
            "id": "itm_1796253264547003847_e8adb07edc0e",
            "automation_id": owner["automation_id"],
            "source": "manual",
            "event": {
                "type": "lap.automation.manual",
                "data": {"action": "aggregate", "operation": "command", "request": wanted},
            },
        }
        run["item_id"] = run["item"]["id"]
        binding = {
            "schema_version": "aggregate-authority-binding/v1",
            "server": DEV,
            "authority": owner,
            "epoch": p["epoch"],
            "policy_digest": digest(p),
        }
        f = SimpleNamespace(
            http=http,
            binding=binding,
            policy=p,
            request=wanted,
            writer=writer,
            run=run,
            versions=versions,
            original=copy.deepcopy(run),
        )
        f.blob = state_file.prepare(
            None,
            p,
            {k: writer[k] for k in ("project_id", "automation_id")},
            writer,
            KEY,
            op,
            request=wanted,
        )
        original_get = http.request.side_effect

        def get(method, path):
            if path.endswith("/runs/" + f.original["id"]) and f.original["id"] != run["id"]:
                self.assertEqual(method, "GET")
                return copy.deepcopy(f.original), {}
            return original_get(method, path)

        http.request.side_effect = get

        def download(argv, **kwargs):
            self.assertNotIn("--location", argv)
            self.assertNotIn("caller-viewer-only", " ".join(argv))
            self.assertNotIn(KEY, kwargs["input"])
            self.assertIn("caller-viewer-only", kwargs["input"])
            self.assertIn("/state?version=2", kwargs["input"])
            with tarfile.open(argv[argv.index("--output") + 1], "w") as archive:
                member = tarfile.TarInfo(state_file.NAME)
                member.size = len(f.blob)
                archive.addfile(member, io.BytesIO(f.blob))
            return SimpleNamespace(returncode=0)

        f.download = download
        return f

    def read(self, f):
        return native_reply.read(
            f.binding, f.policy, f.binding["authority"]["project_id"], f.http, f.request
        )

    def test_exact_native_reply_uses_own_viewer_key_without_grant_or_authority_key(self):
        f = self.fixture()
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            result = self.read(f)
        self.assertEqual(result["request"], f.request)
        self.assertEqual(json.loads(result["receipt"])["body"]["result"]["status"], "prepared")
        self.assertEqual(result["producer_item"], f.run["item"]["id"])
        self.assertEqual(result["authentication"], "native_committed_archive")
        self.assertFalse(result["native_grant"])
        self.assertTrue(all(c.args[0] == "GET" for c in f.http.request.call_args_list))

    def test_native_metadata_transport_disables_default_curl_config_before_any_other_flag(self):
        def curl(argv, **kwargs):
            self.assertEqual(argv[:4], ["curl", "--disable", "--proto", "=https"])
            self.assertNotIn("--location", argv)
            self.assertNotIn("own-viewer-key", " ".join(argv))
            Path(argv[argv.index("--dump-header") + 1]).write_text("HTTP/2 200\n")
            return subprocess.CompletedProcess(argv, 0, '{"ok":true}\n200', "")

        with patch.object(sources.subprocess, "run", side_effect=curl):
            value, _ = NativeJsonHttp(DEV, {"X-Api-Key": "own-viewer-key"}).request("GET", "/fixed")
        self.assertTrue(value["ok"])

    def test_original_reply_survives_later_archive_producers(self):
        f = self.fixture()
        original_receipt = state_file.decode(
            f.blob, f.policy, {k: f.writer[k] for k in ("project_id", "automation_id")}, KEY
        )["responses"][0]["receipt"]
        for n in range(25):
            writer = {
                **f.writer,
                "run_id": "run_" + f"{n + 10:032x}",
                "attempt_id": "att_" + f"{n + 10:032x}",
            }
            f.blob = state_file.prepare(
                f.blob,
                f.policy,
                {k: writer[k] for k in ("project_id", "automation_id")},
                writer,
                KEY,
                command("status"),
            )
        f.run["id"] = writer["run_id"]
        f.run["attempts"][0]["id"] = writer["attempt_id"]
        f.versions["versions"][0]["written_by_attempt"] = writer["attempt_id"]
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            result = self.read(f)
        self.assertEqual(result["receipt"], original_receipt)
        self.assertNotEqual(result["native"]["producer_run"], f.original["id"])

    def test_failed_or_wrong_original_native_event_remains_held(self):
        for kind in ("failed", "wrong-request"):
            f = self.fixture()
            if kind == "failed":
                f.run["status"] = "failed"
            else:
                f.run["item"]["event"]["data"]["request"] = {**f.request, "id": str(uuid4())}
            with patch.object(sources.subprocess, "run", side_effect=f.download):
                with self.assertRaises(Denied):
                    self.read(f)

    def test_missing_reply_is_not_absence_and_never_resubmits(self):
        f = self.fixture()
        f.request = {**f.request, "id": str(uuid4())}
        # Another request on the same canonical root must remain unresolved.
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            with self.assertRaisesRegex(Denied, "previous_result_unacknowledged"):
                self.read(f)
        self.assertTrue(all(c.args[0] == "GET" for c in f.http.request.call_args_list))

    def test_archive_head_movement_during_read_is_not_a_verified_reply(self):
        f = self.fixture()

        def moved(argv, **kwargs):
            result = f.download(argv, **kwargs)
            f.versions["current"] = 3
            f.versions["versions"][0]["version"] = 3
            return result

        with patch.object(sources.subprocess, "run", side_effect=moved):
            with self.assertRaisesRegex(Denied, "native_state_changed"):
                self.read(f)

    def test_timeout_remains_unknown_not_permission_to_post(self):
        f = self.fixture()
        with patch.object(
            sources.subprocess, "run", side_effect=subprocess.TimeoutExpired("curl", 5)
        ):
            with self.assertRaisesRegex(Denied, "native_observation_unavailable"):
                self.read(f)
        self.assertTrue(all(c.args[0] == "GET" for c in f.http.request.call_args_list))

    def test_unknown_rpc_observes_native_reply_and_checkpoints_once_without_releasing_hold(self):
        f, journal, root, held, started = self.held_fixture()
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            first = held.observe(root, started["request_digest"], f.http)
            second = held.observe(root, started["request_digest"], f.http)
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertFalse(first["native_grant"])
        self.assertTrue(first["requires_authenticated_ack"])
        pending = client_hold.pending(journal, root)
        self.assertEqual(pending["state"], 1)
        self.assertEqual(pending["item_id"], f.run["item_id"])
        self.assertFalse(held.prepare_submission(root, started["request_digest"])["may_post"])
        self.assertEqual(
            len([e for e in journal.events(root) if e["kind"] == "aggregate_reply_observed"]), 1
        )
        observed = json.loads(
            journal.connection.execute(
                "SELECT document FROM aggregate_client_observations"
            ).fetchone()[0]
        )
        self.assertEqual(observed["request"], f.request)
        self.assertEqual(journal.durable_checkpoint["checkpoint"], second["checkpoint"])

    def test_reply_for_a_different_known_native_run_does_not_replace_original_rpc_receipt(self):
        f, journal, root, held, started = self.held_fixture()
        held.record_receipt(root, started["request_digest"], native_run="run_" + "9" * 32)
        with patch.object(sources.subprocess, "run", side_effect=f.download):
            with self.assertRaisesRegex(Denied, "native_identity_differ"):
                held.observe(root, started["request_digest"], f.http)
        self.assertEqual(client_hold.pending(journal, root)["native_run"], "run_" + "9" * 32)

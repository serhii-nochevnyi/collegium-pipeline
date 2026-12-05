"""Client cutover custody preparation; no rebinding or live native acceptance."""

import copy
import json
import unittest
from unittest.mock import patch

import test_aggregate_admission as admissions
import test_aggregate_receipt_lineage as lineage

from collegium_pipeline.recovery import WriteAhead
from collegium_pipeline.store import Journal
from scripts.aggregate import admission, bindings, client_hold, sources
from scripts.aggregate.ledger import Denied, digest


class ClientUpgradeCaptureTests(unittest.TestCase):
    def fixture(self, *, legacy=False):
        owner = lineage.RetainedReceiptLineageTests()
        self.addCleanup(owner.doCleanups)
        return owner.committed(legacy=legacy)

    def test_committed_successor_and_original_client_custody_are_bound_without_rebinding(self):
        f, successor, _, _, download, _ = self.fixture()
        before = list(f.journal.connection.iterdump())
        held = copy.deepcopy(client_hold.pending(f.journal, f.root))
        old = copy.deepcopy(f.client.binding)
        project = successor["authority"]["project_id"]
        with patch.object(sources.subprocess, "run", side_effect=download):
            capture = bindings.capture_client_upgrade(
                f.journal, successor, f.policy, project, f.http
            )
            self.assertEqual(
                bindings.capture_client_upgrade(f.journal, successor, f.policy, project, f.http),
                capture,
            )
        self.assertEqual(capture["binding"], old)
        self.assertEqual(capture["successor"], successor)
        self.assertEqual(capture["native"]["code_ref"], "v4")
        self.assertEqual(
            capture["journal"]["tables"]["aggregate_client_requests"],
            {
                "rows": 1,
                "states": {"1": 1},
            },
        )
        self.assertFalse(capture["executable_migration"])
        self.assertFalse(capture["native_grant"])
        self.assertEqual(list(f.journal.connection.iterdump()), before)
        self.assertEqual(client_hold.pending(f.journal, f.root), held)
        self.assertEqual(held["document"]["request"]["id"], f.request["id"])
        self.assertEqual(f.client.binding, old)
        with self.assertRaisesRegex(Denied, "aggregate_binding_change_requires_migration"):
            client_hold.Holds(f.journal, successor, f.policy, project, f.client.writer)
        self.assertTrue(all(call.args[0] == "GET" for call in f.http.request.call_args_list))

    def test_predecessor_without_v2_custody_does_not_authorize_a_client_capture(self):
        f, successor, _, _, download, _ = self.fixture(legacy=True)
        before = list(f.journal.connection.iterdump())
        with patch.object(sources.subprocess, "run", side_effect=download):
            with self.assertRaisesRegex(Denied, "reply_no_reviewed_upgrade_lineage"):
                bindings.capture_client_upgrade(
                    f.journal, successor, f.policy, successor["authority"]["project_id"], f.http
                )
        self.assertEqual(list(f.journal.connection.iterdump()), before)
        self.assertEqual(client_hold.pending(f.journal, f.root)["state"], 1)


class RequestIssuedBindingTests(unittest.TestCase):
    def fixture(self):
        import test_aggregate_client_hold as source

        owner = source.AggregateClientHoldTests()
        self.addCleanup(owner.doCleanups)
        _, journal, root, client, command, _, _, _, _ = owner.fixture()
        return journal, root, client, command

    def test_creation_and_repeat_preserve_wire_uuid_and_deduplicated_issued_anchor(self):
        journal, root, client, command = self.fixture()
        first = client.begin(root, command)
        wanted = first["request_digest"]
        before = journal.connection.execute(
            "SELECT document,request_id FROM aggregate_client_requests WHERE request_digest=?",
            (wanted,),
        ).fetchone()
        document = json.loads(before[0])
        self.assertEqual(
            set(document),
            {
                "request_digest",
                "request",
                "policy_digest",
                "config_digest",
                "action_digest",
            },
        )
        self.assertEqual(set(document["request"]), {"id", "root", "command"})
        self.assertEqual(document["request"]["command"], command)
        self.assertEqual(bindings.binding_for_request(client, root, wanted), client.binding)
        self.assertEqual(client.begin(root, command)["request_digest"], wanted)
        self.assertEqual(
            tuple(
                journal.connection.execute(
                    "SELECT document,request_id FROM aggregate_client_requests "
                    "WHERE request_digest=?",
                    (wanted,),
                ).fetchone()
            ),
            tuple(before),
        )
        for table in ("aggregate_client_binding_anchors", "aggregate_client_request_bindings"):
            self.assertEqual(
                journal.connection.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 1
            )
        prepared = client.prepare_submission(root, wanted)
        self.assertEqual(prepared["payload"]["data"]["request"], document["request"])

    def test_legacy_rows_are_read_without_backfill_and_an_unapproved_anchor_stays_refused(self):
        journal, root, client, command = self.fixture()
        wanted = client.begin(root, command)["request_digest"]
        # A pre-feature source journal contains the request and original global anchor only.
        journal.connection.execute("DROP TABLE aggregate_client_request_bindings")
        journal.connection.execute("DROP TABLE aggregate_client_binding_anchors")
        before = list(journal.connection.iterdump())
        self.assertEqual(bindings.binding_for_request(client, root, wanted), client.binding)
        self.assertEqual(list(journal.connection.iterdump()), before)
        original = copy.deepcopy(client.binding)
        client.binding["authority"]["approved_digest"] = "0" * 64
        with self.assertRaisesRegex(Denied, "request_binding_current_anchor_differ"):
            bindings.binding_for_request(client, root, wanted)
        client.binding = original
        self.assertEqual(list(journal.connection.iterdump()), before)


class PhaseIssuedBindingTests(unittest.TestCase):
    def test_phase_checkpoint_before_begin_survives_restart_without_new_reservation(self):
        for new_attempt in (False, True):
            with self.subTest(new_attempt=new_attempt):
                owner = admissions.AggregateAdmissionTests()
                self.addCleanup(owner.doCleanups)
                f, journal, root, client, job, flow, posts = owner.setup_flow()
                root_document = journal.connection.execute(
                    "SELECT document FROM aggregate_admission_roots WHERE root=?", (root,)
                ).fetchone()[0]
                with patch.object(client, "begin", side_effect=RuntimeError("before begin")):
                    with self.assertRaisesRegex(RuntimeError, "before begin"):
                        flow.ensure_job(root, job, "work")
                phase = json.loads(
                    journal.connection.execute(
                        "SELECT document FROM aggregate_admission_steps WHERE root=? AND key=?",
                        (root, "reserve"),
                    ).fetchone()[0]
                )
                self.assertIsNone(client_hold.pending(journal, root))
                self.assertEqual(posts, [])
                self.assertEqual(
                    bindings.binding_for_phase(client, root, "reserve", phase), client.binding
                )
                self.assertEqual(
                    journal.connection.execute(
                        "SELECT binding_digest FROM aggregate_client_request_bindings "
                        "WHERE request_digest=?",
                        (phase["request_digest"],),
                    ).fetchone()[0],
                    digest(client.binding),
                )
                journal.close()
                restored = Journal(f.source_folder / "state/journal.sqlite3")
                self.addCleanup(restored.close)
                writer = copy.deepcopy(client.writer)
                if new_attempt:
                    writer.update(run_id="run_" + "1" * 32, attempt_id="att_" + "2" * 32)
                native = {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")}
                restored.before_effect = WriteAhead(
                    f.source_config,
                    restored,
                    f.source_folder / "state/artifacts",
                    f.source_checkpoints,
                    native,
                ).save
                current = client_hold.Holds(
                    restored,
                    client.binding,
                    client.policy,
                    client.binding["authority"]["project_id"],
                    writer,
                )
                resumed = admission.WorkerAdmissions(current, f.http)
                result = owner.finish(resumed, root, job, posts)
                self.assertEqual(result["state"], "ready")
                self.assertEqual(len(posts), 6)
                requests = [p["data"]["request"] for p in posts if "request" in p["data"]]
                self.assertEqual(len({r["id"] for r in requests}), 3)
                self.assertEqual(
                    restored.connection.execute(
                        "SELECT document FROM aggregate_admission_roots WHERE root=?", (root,)
                    ).fetchone()[0],
                    root_document,
                )
                if new_attempt:
                    self.assertNotIn(phase["request_id"], [r["id"] for r in requests])
                    retired = json.loads(
                        restored.connection.execute(
                            "SELECT document FROM aggregate_unsubmitted_requests "
                            "WHERE request_id=?",
                            (phase["request_id"],),
                        ).fetchone()[0]
                    )
                    self.assertEqual(retired["binding_digest"], digest(client.binding))
                    self.assertEqual(retired["request_digest"], phase["request_digest"])
                else:
                    self.assertEqual(requests[0]["id"], phase["request_id"])
                    self.assertEqual(digest(requests[0]), phase["request_digest"])
                self.assertEqual(resumed.ensure_job(root, job, "work"), result)
                self.assertEqual(len(posts), 6)

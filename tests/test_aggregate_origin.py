"""Native-shaped source intent checks; snapshot reader deployment is not claimed."""

import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from test_aggregate_accounting import policy
from test_aggregate_commands import ORIGIN, command

from scripts.aggregate import origin
from scripts.aggregate.ledger import Denied, digest, encoded

AUTHORITY = {
    "project_id": "prj_" + "a" * 32,
    "automation_id": "aut_" + "b" * 32,
    "approved_digest": "c" * 64,
}


class AggregateOriginTests(unittest.TestCase):
    def fixture(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "source.sqlite"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.executescript(
            "CREATE TABLE runs(id,repository,config_digest,source_id);"
            "CREATE TABLE events(sequence INTEGER PRIMARY KEY,run_id,kind,data);"
        )
        root, job = str(uuid4()), str(uuid4())
        for identity, source_id in ((root, "jira:PDF-fixture"), (job, root + ":0:validating:0")):
            db.execute(
                "INSERT INTO runs VALUES(?,?,?,?)", (identity, "org/repo", "a" * 64, source_id)
            )
        for identity, purpose in ((root, "delivery"), (job, "delivery_worker")):
            db.execute(
                "INSERT INTO events(run_id,kind,data) VALUES(?,?,?)",
                (identity, "admitted", json.dumps({"purpose": purpose})),
            )
        p = policy()
        op = command("prepare_job", root=root, job=job, stage="validation", maximum=20)
        intent = {
            "request_digest": digest(op),
            "command": op,
            "policy_digest": digest(p),
            "config_digest": "a" * 64,
            "action_digest": None,
        }
        db.execute(
            "INSERT INTO events(run_id,kind,data) VALUES(?,?,?)",
            (root, "aggregate_command_intent", json.dumps(intent)),
        )
        db.executescript(
            "CREATE TABLE aggregate_client_binding(id INTEGER PRIMARY KEY,document TEXT);"
            "CREATE TABLE aggregate_client_requests(request_digest TEXT PRIMARY KEY,root TEXT,"
            "document TEXT,state INTEGER,item_id TEXT,native_run TEXT,request_id TEXT);"
        )
        anchor = {
            "schema_version": "aggregate-authority-binding/v1",
            "server": origin.DEV,
            "authority": AUTHORITY,
            "epoch": p["epoch"],
            "policy_digest": digest(p),
        }
        db.execute("INSERT INTO aggregate_client_binding VALUES(1,?)", (encoded(anchor).decode(),))
        db.execute(
            "INSERT INTO aggregate_client_requests VALUES(?,?,?,1,NULL,NULL,NULL)",
            (digest(op), root, encoded(intent).decode()),
        )
        db.commit()
        row = {
            "id": ORIGIN["automation_id"],
            "project_id": ORIGIN["project_id"],
            "status": "paused",
            "running_run_id": ORIGIN["run_id"],
            "target": {"kind": "script"},
        }
        code = {"current": {"version": 2, "files": {"entry.py": "frozen source"}}}
        native = {
            "id": ORIGIN["run_id"],
            "automation_id": ORIGIN["automation_id"],
            "status": "running",
            "code_ref": "v2",
            "attempts": [{"id": ORIGIN["attempt_id"], "n": 1, "status": "running"}],
        }
        source = {
            "automation_id": row["id"],
            "project_id": row["project_id"],
            "approved_digest": origin.binding_digest(row, code),
            "recovery_store": {
                "owner": row["id"],
                "automation_id": "aut_" + "3" * 32,
                "approved_digest": "b" * 64,
            },
            "namespace": "delivery",
            "repositories": {"org/repo": 123},
        }
        http = Mock(origin=origin.DEV)

        def request(method, url):
            self.assertEqual(method, "GET")
            return (code if url.endswith("/code") else native if "/runs/" in url else row), None

        http.request.side_effect = request
        reader = Mock(
            side_effect=lambda _, **options: (
                path.read_bytes(),
                {
                    "state": "captured",
                    "store": source["recovery_store"]["automation_id"],
                    "owner": source["automation_id"],
                    "checkpoint": "c" * 64,
                },
            )
        )
        return db, p, op, intent, root, job, source, http, reader, row, code, native

    def test_exact_frozen_running_source_intent_is_read_only_and_not_a_grant(self):
        db, p, op, _, root, _, source, http, reader, *_ = self.fixture()
        before = db.total_changes
        result = origin.authorize(op, p, [source], http, reader, AUTHORITY)
        self.assertEqual(result["root"], root)
        self.assertFalse(result["native_grant"])
        self.assertEqual(result["request_digest"], digest(op))
        self.assertEqual(db.total_changes, before)
        reader.assert_called_once_with(source, require_current=True)
        self.assertTrue(all(call.args[0] == "GET" for call in http.request.call_args_list))

    def test_user_claim_without_checkpoint_intent_or_with_changed_scope_is_denied(self):
        db, p, op, _, _, _, source, http, reader, row, _, native = self.fixture()
        changed = copy.deepcopy(op)
        changed["arguments"]["maximum"] = 21
        with self.assertRaisesRegex(Denied, "source_command_intent_missing"):
            origin.authorize(changed, p, [source], http, reader, AUTHORITY)
        row["target"]["repositories"] = ["unexpected"]
        with self.assertRaisesRegex(Denied, "source_code_or_scope_changed"):
            origin.authorize(op, p, [source], http, reader, AUTHORITY)
        row["target"].pop("repositories")
        native["status"] = "failed"
        with self.assertRaisesRegex(Denied, "source_native_attempt_is_not_current"):
            origin.authorize(op, p, [source], http, reader, AUTHORITY)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 3)

    def test_quality_role_cannot_be_charged_to_work_pool(self):
        db, p, op, intent, root, _, source, http, reader, *_ = self.fixture()
        op["arguments"]["stage"] = "work"
        intent["command"], intent["request_digest"] = op, digest(op)
        db.execute(
            "UPDATE events SET data=? WHERE kind='aggregate_command_intent'", (json.dumps(intent),)
        )
        db.commit()
        with self.assertRaisesRegex(Denied, "source_quality_stage_relabelled"):
            origin.authorize(op, p, [source], http, reader, AUTHORITY)

    def test_reserve_domains_are_derived_from_source_repository_identity(self):
        db, p, _, intent, root, _, source, http, reader, *_ = self.fixture()
        request = {
            "root": root,
            "domains": ["global", "project:" + source["project_id"], "repository:123"],
            "tokens": {"work": 60, "validation": 20, "review": 20},
        }
        op = command("reserve", request=request)
        intent.update(command=op, request_digest=digest(op))
        db.execute(
            "UPDATE events SET data=? WHERE kind='aggregate_command_intent'", (json.dumps(intent),)
        )
        db.commit()
        db.execute(
            "UPDATE aggregate_client_requests SET request_digest=?,document=? WHERE root=?",
            (digest(op), encoded(intent).decode(), root),
        )
        db.commit()
        self.assertEqual(origin.authorize(op, p, [source], http, reader, AUTHORITY)["root"], root)
        request["domains"][-1] = "repository:124"
        intent.update(command=op, request_digest=digest(op))
        db.execute(
            "UPDATE events SET data=? WHERE kind='aggregate_command_intent'", (json.dumps(intent),)
        )
        db.commit()
        with self.assertRaisesRegex(Denied, "source_budget_domains_differ"):
            origin.authorize(op, p, [source], http, reader, AUTHORITY)

    def test_stale_running_pointer_and_scope_changed_during_capture_are_denied(self):
        _, p, op, _, _, _, source, http, reader, row, *_ = self.fixture()
        row["running_run_id"] = "run_" + "0" * 32
        with self.assertRaisesRegex(Denied, "source_native_attempt_is_not_current"):
            origin.authorize(op, p, [source], http, reader, AUTHORITY)
        reader.assert_not_called()
        row["running_run_id"] = ORIGIN["run_id"]
        capture = reader.side_effect

        def changed(source, **options):
            result = capture(source, **options)
            row["project_id"] = "prj_" + "0" * 32
            return result

        reader.side_effect = changed
        with self.assertRaisesRegex(Denied, "source_code_or_scope_changed"):
            origin.authorize(op, p, [source], http, reader, AUTHORITY)

    def test_worker_must_have_exact_admission_repository_and_config(self):
        db, p, op, _, _, job, source, http, reader, *_ = self.fixture()
        for column, value in (("repository", "foreign/repo"), ("config_digest", "b" * 64)):
            before = db.execute("SELECT " + column + " FROM runs WHERE id=?", (job,)).fetchone()[0]
            db.execute("UPDATE runs SET " + column + "=? WHERE id=?", (value, job))
            db.commit()
            with self.assertRaisesRegex(Denied, "source_job_does_not_belong_to_root"):
                origin.authorize(op, p, [source], http, reader, AUTHORITY)
            db.execute("UPDATE runs SET " + column + "=? WHERE id=?", (before, job))
            db.commit()
        db.execute(
            "UPDATE events SET data=? WHERE run_id=? AND kind='admitted'",
            (json.dumps({"purpose": "delivery"}), job),
        )
        db.commit()
        with self.assertRaisesRegex(Denied, "source_job_does_not_belong_to_root"):
            origin.authorize(op, p, [source], http, reader, AUTHORITY)

    def test_historical_or_observed_command_is_not_a_current_submission_hold(self):
        db, p, op, intent, root, _, source, http, reader, *_ = self.fixture()
        db.execute("UPDATE aggregate_client_requests SET state=2")
        db.commit()
        with self.assertRaisesRegex(Denied, "no_current_submission_hold"):
            origin.authorize(op, p, [source], http, reader, AUTHORITY)
        db.execute("UPDATE aggregate_client_requests SET state=1")
        later = command("status")
        value = {**intent, "command": later, "request_digest": digest(later)}
        db.execute(
            "INSERT INTO events(run_id,kind,data) VALUES(?,?,?)",
            (root, "aggregate_command_intent", json.dumps(value)),
        )
        db.commit()
        with self.assertRaisesRegex(Denied, "source_command_is_not_current"):
            origin.authorize(op, p, [source], http, reader, AUTHORITY)

    def test_source_pinned_binding_must_name_this_exact_authority(self):
        _, p, op, _, _, _, source, http, reader, *_ = self.fixture()
        other = {**AUTHORITY, "approved_digest": "e" * 64}
        with self.assertRaisesRegex(Denied, "source_authority_binding_differ"):
            origin.authorize(op, p, [source], http, reader, other)

    def test_final_current_hold_fence_rejects_source_that_retired_during_observation(self):
        db, p, op, _, _, _, source, http, reader, *_ = self.fixture()
        authorization = origin.authorize(op, p, [source], http, reader, AUTHORITY)
        db.execute("UPDATE aggregate_client_requests SET state=2")
        db.commit()
        with self.assertRaisesRegex(Denied, "no_current_submission_hold"):
            origin.fence(authorization, p, [source], http, reader)
        self.assertTrue(
            all(call.kwargs == {"require_current": True} for call in reader.call_args_list)
        )

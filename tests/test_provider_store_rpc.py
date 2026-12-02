"""Native-shaped transport with actual signed file store; no platform writes in tests."""

import copy
import json
import unittest
from unittest.mock import Mock

import test_provider_events

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.provider_checkpoint import Checkpoint, Store
from collegium_pipeline.provider_store_owner import helper_checked, owner_checked
from collegium_pipeline.provider_store_rpc import Exchange, binding_digest
from collegium_pipeline.store import CheckpointError
from collegium_pipeline.transport import RemoteError


class NativeFixture:
    def __init__(self, fixture):
        self.fixture, self.policy = fixture, fixture.policy
        self.origin = self.policy["server"]
        self.helper = "aut_" + "6" * 32
        self.identity = {
            "automation_id": self.policy["owner"],
            "run_id": "run_" + "3" * 32,
            "attempt_id": "att_" + "4" * 32,
        }
        self.rows, self.codes, self.runs, self.posts = {}, {}, {}, []
        self.lost_ack = False
        self.refusal = None
        for aid, prefix in [
            (self.policy["owner"], "provider-events"),
            (self.helper, "provider-store"),
        ]:
            target = {
                "kind": "script",
                "command": "python3 " + prefix + "/entry.py",
                "secrets": ["project/PIPELINE_CONTROL_KEY"],
                "mcp_servers": [],
                "variables": [],
                "repositories": [],
            }
            if prefix == "provider-events":
                target["repositories"] = [
                    {
                        "type": "github_repository",
                        "connection": self.policy["connection_id"],
                        "access": "read",
                        "url": "https://github.com/" + self.policy["repository"],
                    }
                ]
            self.rows[aid] = {
                "id": aid,
                "project_id": self.policy["project_id"],
                "status": "paused",
                "running_run_id": None,
                "target": target,
                "triggers": [],
                "limits": {"attempt_seconds": 300, "state_bytes": 5000000},
            }
            self.codes[aid] = {
                "current": {
                    "version": 1,
                    "files": {
                        prefix + "/policy.json": json.dumps(self.policy),
                        prefix + "/entry.py": "# fixture",
                    },
                }
            }
        owner = self.policy["owner"]
        self.rows[owner]["running_run_id"] = self.identity["run_id"]
        self.runs[self.identity["run_id"]] = self.run(
            owner,
            self.identity["run_id"],
            self.identity["attempt_id"],
            {"action": "provider-events", "operation": "process"},
        )
        self.store = Store(
            fixture.directory / "native-helper-store",
            self.policy,
            "test-key",
            lambda identity: owner_checked(self.policy, identity, self, "test-key"),
        )

    def run(self, aid, rid, attempt, data):
        item = "itm_fixture_" + rid
        return {
            "id": rid,
            "automation_id": aid,
            "status": "running",
            "code_ref": "v1",
            "item_id": item,
            "attempts": [{"id": attempt, "status": "running"}],
            "started_by": {"kind": "person", "id": "usr_" + "5" * 32},
            "item": {
                "id": item,
                "source": "manual",
                "automation_id": aid,
                "event_id": "manual-" + rid,
                "event": {
                    "specversion": "1.0",
                    "id": "manual-" + rid,
                    "source": "/api/automations/" + aid,
                    "type": "lap.automation.manual",
                    "datacontenttype": "application/json",
                    "time": "2026-12-02T20:00:00Z",
                    "data": data,
                },
            },
        }

    def request(self, method, path, payload=None):
        aid = path.split("/")[3]
        if method == "GET":
            if path.startswith("/api/projects/") and path.endswith("/github-connections"):
                return {
                    "connections": [{"id": self.policy["connection_id"], "kind": "github_app"}]
                }, {}
            if path.endswith("/code"):
                return copy.deepcopy(self.codes[aid]), {}
            if "/runs?limit=100" in path:
                return {
                    "runs": [
                        {"id": r["id"], "item_id": r["item_id"]}
                        for r in self.runs.values()
                        if r["automation_id"] == aid
                    ]
                }, {}
            if "/runs/" in path:
                return copy.deepcopy(self.runs[path.rsplit("/", 1)[1]]), {}
            return copy.deepcopy(self.rows[aid]), {}
        assert method == "POST" and aid == self.helper and path.endswith("/run")
        if self.refusal:
            refusal, self.refusal = self.refusal, None
            raise refusal
        self.posts.append(copy.deepcopy(payload))
        rid = "run_" + format(len(self.posts) + 10, "032x")
        attempt = "att_" + format(len(self.posts) + 10, "032x")
        self.rows[aid]["running_run_id"] = rid
        run = self.run(aid, rid, attempt, payload["data"])
        self.runs[rid] = run
        helper_checked(
            self.policy,
            {"automation_id": aid, "run_id": rid, "attempt_id": attempt},
            payload["data"],
            self,
        )
        result = self.store.exchange(payload["data"])
        run.update(status="succeeded", output_cut=False, output_tail=json.dumps(result))
        run["attempts"][0]["status"] = "succeeded"
        self.rows[aid]["running_run_id"] = None
        if self.lost_ack:
            self.lost_ack = False
            raise RemoteError("acknowledgement lost", unknown_outcome=True)
        return {"run": {"id": rid}, "item": {"id": run["item_id"]}}, {}


class ProviderStoreRPCTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_provider_events.ProviderEventsTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.native = NativeFixture(self.fixture)
        self.binding = {
            "automation_id": self.native.helper,
            "approved_digest": binding_digest(
                self.native.rows[self.native.helper], self.native.codes[self.native.helper]
            ),
        }
        self.exchange = self.new_exchange()
        self.checkpoint = Checkpoint(
            self.fixture.journal,
            self.fixture.policy,
            "test-key",
            self.exchange,
            self.native.identity,
        )
        self.fixture.ledger.checkpoint = self.checkpoint.save
        self.checkpoint.restore()

    def new_exchange(self):
        return Exchange(
            self.fixture.policy,
            self.binding,
            self.native,
            "test-key",
            self.fixture.directory / "rpc",
            pause=lambda _: None,
        )

    def test_native_scope_and_success_receipt_precede_refetch(self):
        self.fixture.ledger.receive(self.fixture.proof())
        read = Mock(return_value={"head": "d" * 40})
        self.assertEqual(self.fixture.ledger.process_one(read)["state"], "processed")
        read.assert_called_once()
        self.assertEqual(len(self.native.posts), 4)  # head, receipt, lease, result
        self.assertFalse(self.exchange.pending.exists())
        self.assertTrue(self.exchange.last.exists())
        self.assertEqual(len(list(self.exchange.directory.iterdir())), 1)
        wal = self.fixture.directory / "live.sqlite-wal"
        self.assertTrue(not wal.exists() or wal.stat().st_size == 0)

    def test_unknown_accepted_write_is_observed_after_new_transport_without_repost(self):
        self.native.lost_ack = True
        with self.assertRaises(CheckpointError):
            self.fixture.ledger.receive(self.fixture.proof())
        pending = json.loads(self.exchange.pending.read_text())
        before = len(self.native.posts)
        response = self.new_exchange()(pending["proof"])
        self.assertEqual(response["body"]["request_id"], pending["proof"]["body"]["request_id"])
        self.assertEqual(len(self.native.posts), before)
        self.assertFalse(self.exchange.pending.exists())

    def test_changed_helper_or_stopped_owner_cannot_confirm_new_persistence(self):
        self.native.codes[self.native.helper]["current"]["files"]["provider-store/entry.py"] += "x"
        with self.assertRaises(PolicyError):
            self.exchange.scope()
        self.native.codes[self.native.helper]["current"]["files"]["provider-store/entry.py"] = (
            "# fixture"
        )
        self.native.runs[self.native.identity["run_id"]]["status"] = "failed"
        with self.assertRaises(PolicyError):
            owner_checked(self.fixture.policy, self.native.identity, self.native, "test-key")

    @staticmethod
    def pre_enqueue_limit():
        return RemoteError(
            "native pre-enqueue limit",
            status=429,
            detail={"error": {"code": "automation_limit", "message": "runs_per_hour: reached"}},
        )

    def test_pre_enqueue_put_refusal_recovers_exact_rows_under_current_owner(self):
        self.native.refusal = self.pre_enqueue_limit()
        with self.assertRaises(CheckpointError):
            self.fixture.ledger.receive(self.fixture.proof())
        self.assertEqual(len(self.native.posts), 1)  # Only the initial HEAD was enqueued.
        # A separate status can inspect the staged receipt without a write.
        status = Checkpoint(
            self.fixture.journal,
            self.fixture.policy,
            "test-key",
            self.new_exchange(),
            self.native.identity,
        )
        status.restore(persist_staged=False)
        self.assertTrue(status.staged_write)
        self.assertEqual(len(self.native.posts), 2)
        self.assertTrue(self.exchange.staged.exists())
        identity = dict(self.native.identity, run_id="run_" + "7" * 32)
        self.native.rows[identity["automation_id"]]["running_run_id"] = identity["run_id"]
        self.native.runs[identity["run_id"]] = self.native.run(
            identity["automation_id"],
            identity["run_id"],
            identity["attempt_id"],
            {"action": "provider-events", "operation": "process"},
        )
        resumed = Checkpoint(
            self.fixture.journal, self.fixture.policy, "test-key", self.new_exchange(), identity
        )
        resumed.restore()
        self.assertFalse(resumed.staged_write)
        self.assertFalse(self.exchange.staged.exists())
        writes = [
            p["data"]["body"] for p in self.native.posts if p["data"]["body"]["operation"] == "put"
        ]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["native_identity"], identity)
        self.assertEqual(self.fixture.ledger.status()["states"], {"pending": 1})

    def test_pre_enqueue_head_refusal_does_not_wedge_next_read(self):
        self.native.refusal = self.pre_enqueue_limit()
        with self.assertRaises(RemoteError):
            self.checkpoint.restore()
        self.checkpoint.restore()
        self.assertFalse(self.exchange.pending.exists())
        self.assertFalse(self.exchange.staged.exists())

    def test_generic_429_is_observed_as_unknown_never_automatically_reposted(self):
        self.native.refusal = RemoteError("ambiguous target rate limit", status=429)
        with self.assertRaises(CheckpointError):
            self.fixture.ledger.receive(self.fixture.proof())
        record = json.loads(self.exchange.pending.read_text())
        self.assertEqual(record["stage"], "unknown")
        self.exchange.clock = Mock(side_effect=[0, 0, 121])
        before = len(self.native.posts)
        with self.assertRaises(RemoteError):
            self.exchange(record["proof"])
        self.assertEqual(len(self.native.posts), before)
        self.assertTrue(self.exchange.pending.exists())

    def test_scope_read_failure_after_sql_commit_keeps_exact_prepared_proposal(self):
        original = self.exchange.scope
        self.exchange.scope = Mock(side_effect=RemoteError("scope unavailable", status=503))
        with self.assertRaises(CheckpointError):
            self.fixture.ledger.receive(self.fixture.proof())
        self.assertTrue(self.exchange.staged.exists())
        self.assertFalse(self.exchange.pending.exists())
        self.exchange.scope = original
        self.checkpoint.restore()
        self.assertFalse(self.exchange.staged.exists())
        self.assertEqual(self.fixture.ledger.status()["states"], {"pending": 1})
        self.fixture.ledger.process_one(Mock(return_value={"head": "d" * 40}))
        self.checkpoint.restore()
        self.assertEqual(self.fixture.ledger.status()["states"], {"processed": 1})

    def test_acknowledged_staging_is_retired_before_later_checkpoint_advances(self):
        original = self.exchange.retire_staged
        self.exchange.retire_staged = Mock(side_effect=OSError("cleanup interrupted"))
        with self.assertRaises(CheckpointError):
            self.fixture.ledger.receive(self.fixture.proof())
        self.assertTrue(self.exchange.pending.exists())
        staged = self.exchange.staged.read_text()
        self.exchange.retire_staged = original
        self.checkpoint.restore()
        self.assertFalse(self.exchange.staged.exists())
        # Also reconcile the legacy interruption ordering: only staging remains
        # while the independently verified head already acknowledges its bytes.
        self.exchange.staged.write_text(staged)
        self.checkpoint.restore()
        self.assertFalse(self.exchange.staged.exists())
        self.fixture.ledger.process_one(Mock(return_value={"head": "d" * 40}))
        self.checkpoint.restore()
        self.assertEqual(self.fixture.ledger.status()["states"], {"processed": 1})

    def test_store_rejects_owner_with_write_grant_or_extra_mcp(self):
        target = self.native.rows[self.fixture.policy["owner"]]["target"]
        target["repositories"][0]["access"] = "write"
        with self.assertRaises(PolicyError):
            owner_checked(self.fixture.policy, self.native.identity, self.native, "test-key")
        target["repositories"][0]["access"] = "read"
        target["mcp_servers"] = ["unexpected"]
        with self.assertRaises(PolicyError):
            owner_checked(self.fixture.policy, self.native.identity, self.native, "test-key")

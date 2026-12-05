"""Actual queue/checkpoint boundary behind the pinned broker SDK/API fixture."""

import base64
import json
import unittest
from unittest.mock import patch

import test_aggregate_broker_write as fixture
import test_aggregate_namespace_child as namespace_fixture
import test_namespace_client as namespace_gateway

from collegium_pipeline.aggregate_recovery import _memory_matches, _read_helper_tails
from collegium_pipeline.config import config_digest
from collegium_pipeline.domain import AdmissionHeld, PolicyError
from collegium_pipeline.recovery import WriteAhead
from collegium_pipeline.store import CheckpointError, Journal
from collegium_pipeline.transport import RemoteError
from scripts.aggregate import bindings


class QueuedRecoveryTests(unittest.TestCase):
    def test_standalone_queued_read_matches_its_source_checkpoint_without_another_post(self):
        owner = fixture.AggregateBrokerWriteTests()
        self.addCleanup(owner.doCleanups)
        f, journal, root, _, _, native, broker, context = owner.setup_broker()
        journal.checkpoint({"kind": "tick", "run_id": root})
        checkpoint, value = f.source_checkpoints.get()
        original = f.http.request.side_effect
        path = "/api/automations/" + broker.config["native_broker"]["automation_id"]
        item = "itm_1796253264547000001_abcdefabcdef"
        captured = {}

        def request(method, url, payload=None, **kwargs):
            if method == "GET" and url == path + "/runs?limit=100":
                return {"runs": [{"id": captured["run"], "item_id": item}]}, {}
            row, headers = original(method, url, payload, **kwargs)
            if method == "POST" and url == path + "/run":
                captured["run"] = str(native.submissions)
                return {"run": None, "item": {"id": item}}, headers
            if method == "GET" and url == path + "/runs/" + captured.get("run", "absent"):
                row["item_id"] = row["item"]["id"] = "foreign" if captured.get("wrong") else item
            return row, headers

        f.http.request.side_effect = request
        with patch.object(
            broker.github.http, "assigned_run", side_effect=RuntimeError("cut after queue receipt")
        ):
            with self.assertRaisesRegex(RuntimeError, "queue receipt"):
                broker.github.http.request("GET", "/repos/org/repo/git/ref/heads/main")
        self.assertFalse(any(e["kind"] == "broker_rpc_started" for e in journal.events(root)))
        before, submissions = tuple(journal.connection.iterdump()), native.submissions
        data = base64.b64decode(value["journal"])
        actual = bindings._source_journal_custody(
            data, context.flow.client.policy, context.flow.client.binding["authority"]["project_id"]
        )
        profiles = {
            config_digest(f.source_config): f.source_config,
            config_digest(broker.config): broker.config,
        }
        for _ in range(2):
            helpers, contexts = _read_helper_tails(
                broker.config,
                journal,
                f.http,
                profiles,
                actual["events"]["last_sequence"],
                context.key,
                context.artifacts,
            )
            self.assertEqual(
                _memory_matches(
                    journal,
                    data,
                    actual,
                    checkpoint,
                    value,
                    [],
                    read_helpers=helpers,
                    contexts=contexts,
                ),
                [],
            )
        captured["wrong"] = True
        with self.assertRaisesRegex(PolicyError, "queued read assignment"):
            _read_helper_tails(
                broker.config,
                journal,
                f.http,
                profiles,
                actual["events"]["last_sequence"],
                context.key,
                context.artifacts,
            )
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(native.submissions, submissions)
        self.assertEqual(native.mutations, 0)

    def test_assigned_mutation_survives_the_next_checkpoint_cut_without_another_post(self):
        self.check_mutation_checkpoint_cut(queued=True)

    def test_direct_mutation_receipt_survives_its_checkpoint_cut_without_another_post(self):
        self.check_mutation_checkpoint_cut(queued=False)

    def test_queue_receipt_checkpoint_cut_recovers_before_any_started_record(self):
        self.check_mutation_checkpoint_cut(queued=True, queue_only=True)

    def check_mutation_checkpoint_cut(self, *, queued, queue_only=False):
        owner = fixture.AggregateBrokerWriteTests()
        self.addCleanup(owner.doCleanups)
        f, journal, root, _, _, native, broker, context = owner.setup_broker()
        original_http = f.http.request.side_effect
        path = "/api/automations/" + broker.config["native_broker"]["automation_id"]
        captured = {}

        def request(method, url, payload=None, **kwargs):
            if method == "GET" and url == path + "/runs?limit=100":
                return {
                    "runs": [{"id": captured["remote_run"], "item_id": captured["item_id"]}]
                }, {}
            if (
                method == "GET"
                and url.startswith(path + "/runs/")
                and url.rsplit("/", 1)[1] not in native.requests
            ):
                raise RemoteError("Unknown assigned helper", status=404)
            value, headers = original_http(method, url, payload, **kwargs)
            if (
                method == "POST"
                and url == path + "/run"
                and native.requests[str(native.submissions)]["method"] != "GET"
            ):
                captured.update(
                    remote_run=str(native.submissions),
                    item_id="itm_1796253264547000001_abcdefabcdef",
                )
                if queued:
                    return {"run": None, "item": {"id": captured["item_id"]}}, headers
            if method == "GET" and url == path + "/runs/" + captured.get("remote_run", "absent"):
                value["item_id"] = value["item"]["id"] = captured["item_id"]
            return value, headers

        f.http.request.side_effect = request
        save = journal.before_effect

        def cut(operation):
            started = [
                e
                for e in journal.events(root)
                if e["kind"] == "broker_rpc_started" and e["data"].get("mutation") is True
            ]
            saved_queue = any(
                e["kind"] == "broker_rpc_queued" and e["data"].get("causal_receipt") is True
                for e in journal.events(root)
            )
            if (saved_queue if queue_only else started) and not captured.get("cut"):
                captured["cut"] = True
                captured["checkpoint"] = f.source_checkpoints.get()
                raise RuntimeError("cut before assigned-run checkpoint publication")
            return save(operation)

        journal.before_effect = cut
        for _ in range(32):
            try:
                owner.action(broker, root, native)
            except AdmissionHeld:
                continue
            except CheckpointError:
                break
        else:
            self.fail("No queued assignment checkpoint cut")
        self.assertTrue(captured.get("cut"))
        self.assertEqual(native.mutations, 1)
        if queue_only:
            self.assertFalse(
                any(
                    e["kind"] == "broker_rpc_started" and e["data"].get("mutation") is True
                    for e in journal.events(root)
                )
            )
        if not queued:
            self.assertFalse(any(e["kind"] == "broker_rpc_queued" for e in journal.events(root)))
        posts, mutations = native.submissions, native.mutations
        before = tuple(journal.connection.iterdump())
        checkpoint, value = captured["checkpoint"]
        profiles = {
            config_digest(f.source_config): f.source_config,
            config_digest(broker.config): broker.config,
        }
        data = base64.b64decode(value["journal"])
        actual = bindings._source_journal_custody(
            data, context.flow.client.policy, context.flow.client.binding["authority"]["project_id"]
        )
        for _ in range(2):
            helpers, contexts = _read_helper_tails(
                broker.config,
                journal,
                f.http,
                profiles,
                actual["events"]["last_sequence"],
                context.key,
                context.artifacts,
            )
            self.assertEqual(
                _memory_matches(
                    journal,
                    data,
                    actual,
                    checkpoint,
                    value,
                    [],
                    read_helpers=helpers,
                    contexts=contexts,
                ),
                [],
            )
        isolated = Journal(":memory:")
        self.addCleanup(isolated.close)
        journal.connection.backup(isolated.connection)
        started = next(
            e
            for e in isolated.events(root)
            if (
                e["kind"] == "broker_rpc_queued" and e["data"].get("causal_receipt") is True
                if queue_only
                else e["kind"] == "broker_rpc_started" and e["data"].get("mutation") is True
            )
        )
        isolated.connection.execute(
            "UPDATE events SET data=? WHERE sequence=?",
            (
                json.dumps(
                    {**started["data"], ("item_id" if queue_only else "remote_run"): "unrelated"}
                ),
                started["sequence"],
            ),
        )
        with self.assertRaisesRegex(
            PolicyError,
            "existing native assignment" if queue_only else "assigned mutation producer",
        ):
            _read_helper_tails(
                broker.config,
                isolated,
                f.http,
                profiles,
                actual["events"]["last_sequence"],
                context.key,
                context.artifacts,
            )
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual((native.submissions, native.mutations), (posts, mutations))
        self.assertEqual(f.source_checkpoints.get(), captured["checkpoint"])
        if not queued or queue_only:
            for _ in range(32):
                try:
                    result = owner.action(broker, root, native)
                    break
                except AdmissionHeld:
                    continue
            else:
                self.fail("Original direct mutation did not resume")
            self.assertEqual(result, {"branch": "collegium/" + root, "head": "a" * 40})
            self.assertEqual((native.submissions, native.mutations), (posts, mutations))

    def test_original_queued_write_uses_its_saved_run_outside_recent_history(self):
        owner = fixture.AggregateBrokerWriteTests()
        self.addCleanup(owner.doCleanups)
        f, journal, root, _, posts, native, broker, _ = owner.setup_broker()
        original = f.http.request.side_effect
        path = "/api/automations/" + broker.config["native_broker"]["automation_id"]
        item = "itm_1796253264547000001_abcdefabcdef"
        captured = {}

        # Polling deadlines advance deterministically; no 180-second failure wait in CI.
        broker.github.http.clock = lambda: captured.get("now", 0)
        broker.github.http.pause = lambda seconds: captured.update(now=captured.get("now", 0) + 181)

        def request(method, url, payload=None, **kwargs):
            if method == "GET" and url == path + "/runs?limit=100":
                return {
                    "runs": (
                        [
                            {"id": "run_newer_" + str(n), "item_id": "itm_other_" + str(n)}
                            for n in range(100)
                        ]
                        if captured.get("old")
                        else [{"id": captured["run"], "item_id": item}]
                    )
                }, {}
            value, headers = original(method, url, payload, **kwargs)
            if method == "POST" and url == path + "/run":
                captured["run"] = str(native.submissions)
                return {"run": None, "item": {"id": item}}, headers
            if method == "GET" and url == path + "/runs/" + captured.get("run", "absent"):
                value["item_id"] = value["item"]["id"] = (
                    "itm_other" if captured.get("wrong") else item
                )
            return value, headers

        f.http.request.side_effect = request
        for _ in range(32):
            try:
                result = owner.action(broker, root, native)
                break
            except AdmissionHeld:
                continue
        else:
            self.fail("Original queued write did not complete")
        self.assertEqual(native.mutations, 1)
        captured["old"] = True
        before, submissions = tuple(journal.connection.iterdump()), native.submissions
        authorizations = len(posts)
        for _ in range(2):
            self.assertEqual(owner.action(broker, root, native), result)
        captured["wrong"] = True
        with self.assertRaisesRegex(ValueError, "queue"):
            owner.action(broker, root, native)
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(native.submissions, submissions)
        self.assertEqual(len(posts), authorizations)
        self.assertEqual(native.mutations, 1)

    def test_namespace_integration_assignment_keeps_its_original_queued_helper(self):
        self.check_namespace_assignment(queued=True)

    def test_namespace_integration_direct_receipt_keeps_its_original_helper(self):
        self.check_namespace_assignment(queued=False)

    def test_namespace_queue_checkpoint_cut_keeps_original_assignment_without_a_start(self):
        self.check_namespace_assignment(queued=True, queue_only=True)

    def check_namespace_assignment(self, *, queued, queue_only=False):
        owner = namespace_fixture.NamespaceChildTests()
        self.addCleanup(owner.doCleanups)
        captured = {}
        gateway_request = namespace_gateway.Gateway.request
        save = WriteAhead.save

        def request(gateway, method, url, payload=None):
            if method == "GET" and url == captured.get("path", "") + "/runs?limit=100":
                return {
                    "runs": [{"id": captured["remote_run"], "item_id": captured["item_id"]}]
                }, {}
            if method == "GET" and url.endswith("/runs?limit=100"):
                aid = url.split("/")[3]
                return {
                    "runs": [
                        {"id": row["id"], "item_id": row.get("item_id")}
                        for row in gateway.rows.values()
                        if row["automation_id"] == aid
                    ]
                }, {}
            value, headers = gateway_request(gateway, method, url, payload)
            if (
                method == "POST"
                and namespace_gateway.broker.native.decode_request(payload["data"]).get("method")
                == "NS_ACTION"
            ):
                rid = value["run"]["id"]
                item = "itm_1796253264547000001_abcdefabcdef"
                gateway.rows[rid]["item_id"] = gateway.rows[rid]["item"]["id"] = item
                captured.update(remote_run=rid, item_id=item, path=url[:-4])
                if queued:
                    return {"run": None, "item": {"id": item}}, headers
            return value, headers

        def cut(writer, operation):
            if (
                captured.get("remote_run")
                and hasattr(owner, "case")
                and writer.journal is owner.case.journal
            ):
                started = [
                    e
                    for e in writer.journal.events(owner.case.root)
                    if e["kind"] == "broker_rpc_started"
                    and e["data"].get("remote_run") == captured["remote_run"]
                ]
                saved_queue = any(
                    e["kind"] == "broker_rpc_queued"
                    and e["data"].get("item_id") == captured["item_id"]
                    for e in writer.journal.events(owner.case.root)
                )
                if (saved_queue if queue_only else started) and not captured.get("cut"):
                    captured.update(
                        cut=True, store=writer.checkpoints, checkpoint=writer.checkpoints.get()
                    )
                    raise RuntimeError("cut namespace assigned-run checkpoint")
            return save(writer, operation)

        with (
            patch.object(namespace_gateway.Gateway, "request", request),
            patch.object(WriteAhead, "save", cut),
        ):
            with self.assertRaises(CheckpointError):
                owner.scenario(bootstrap=True, write_slots=4, write_capacity=8)
        self.assertTrue(captured.get("cut"))
        journal, context = owner.case.journal, owner.context
        if queue_only:
            self.assertFalse(
                any(
                    e["kind"] == "broker_rpc_started"
                    and e["data"].get("remote_run") == captured["remote_run"]
                    for e in journal.events(owner.case.root)
                )
            )
        checkpoint, value = captured["checkpoint"]
        data = base64.b64decode(value["journal"])
        actual = bindings._source_journal_custody(
            data, context.flow.client.policy, context.flow.client.binding["authority"]["project_id"]
        )
        before = tuple(journal.connection.iterdump())
        effects = list(owner.case.f.gateway.effects)
        jobs = len(owner.case.f.gateway.rows)
        gateway = owner.case.f.gateway
        original_read = gateway.request

        def read(method, url, payload=None):
            if method == "GET" and url.endswith("/runs?limit=100"):
                aid = url.split("/")[3]
                return {
                    "runs": [
                        {"id": rid, "item_id": row.get("item_id")}
                        for rid, row in gateway.rows.items()
                        if row["automation_id"] == aid
                    ]
                }, {}
            return original_read(method, url, payload)

        with (
            patch.object(namespace_gateway.Gateway, "request", request),
            patch.object(gateway, "request", read),
        ):
            for _ in range(2):
                helpers, contexts = _read_helper_tails(
                    owner.engine.config,
                    journal,
                    owner.case.f.gateway,
                    owner.case.f.registry,
                    actual["events"]["last_sequence"],
                    owner.case.f.store.key,
                    owner.engine.artifacts,
                )
                self.assertEqual(
                    _memory_matches(
                        journal,
                        data,
                        actual,
                        checkpoint,
                        value,
                        [],
                        read_helpers=helpers,
                        contexts=contexts,
                    ),
                    [],
                )
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(owner.case.f.gateway.effects, effects)
        self.assertEqual(len(owner.case.f.gateway.rows), jobs)
        self.assertEqual(captured["store"].get(), captured["checkpoint"])

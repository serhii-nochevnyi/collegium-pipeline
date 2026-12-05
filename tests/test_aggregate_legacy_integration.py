"""Legacy signed integration through real ScriptTransport and fixture API receipts."""

import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_epic_integration as legacy

from collegium_pipeline.aggregate_recovery import _completed_broker_observations
from collegium_pipeline.domain import PolicyError, digest
from collegium_pipeline.native_broker import MARKER, ScriptTransport, binding_digest
from collegium_pipeline.store import Journal
from scripts.native_github_broker import decode_request


class LegacyIntegrationReceiptTests(unittest.TestCase):
    def test_completed_integration_requires_its_original_mutation_receipt(self):
        self.check_completed_integration()

    def test_queued_integration_retains_original_mutation_and_readback_receipts(self):
        self.check_completed_integration(queued=True)

    def test_readonly_refusal_then_admitted_refresh_retry_keeps_one_actual_effect(self):
        self.check_completed_integration(refusal_retry=True)

    def test_queue_only_refused_refresh_retries_once_after_positive_native_evidence(self):
        self.check_completed_integration(refusal_retry=True, queued=True, refusal_queue_only=True)

    def test_refusal_checkpoint_cut_revalidates_tail_before_one_admitted_retry(self):
        self.check_completed_integration(refusal_retry=True, refusal_cut=True)

    def test_pending_integration_receipt_is_observed_without_fabricating_completion(self):
        self.check_completed_integration(pending=True)

    def test_queue_only_pending_integration_keeps_real_queue_receipt_without_a_start(self):
        self.check_completed_integration(queued=True, pending=True, queue_only=True)

    def test_malformed_legacy_native_receipt_is_a_typed_recovery_error(self):
        self.check_completed_integration(malformed=True)

    def test_queue_only_integration_finishes_with_its_original_mutation_receipt(self):
        self.check_completed_integration(
            queued=True, pending=True, queue_only=True, queue_complete=True
        )

    def check_completed_integration(
        self,
        *,
        queued=False,
        refusal_retry=False,
        pending=False,
        queue_only=False,
        refusal_cut=False,
        malformed=False,
        queue_complete=False,
        refusal_queue_only=False,
    ):
        configured = legacy.settings
        metadata = {}

        def native_settings(parent, spec):
            config = configured({**parent, "github_connection_id": "ghc_fixture_app"}, spec)
            row = {
                "id": spec["integration_broker"]["automation_id"],
                "project_id": config["project_id"],
                "status": "paused",
                "triggers": [],
                "target": {
                    "kind": "script",
                    "command": "python3 fixture.py",
                    "secrets": ["project/PIPELINE_CONTROL_KEY"],
                    "variables": [],
                    "mcp_servers": [],
                    "repositories": [
                        {
                            "type": "github_repository",
                            "url": "https://github.com/" + config["repository"],
                            "connection": config["github_connection_id"],
                            "access": "contributor",
                        }
                    ],
                },
            }
            code = {
                "current": {
                    "version": 1,
                    "files": {
                        "fixture.py": "# original receipt fixture\n",
                        "broker_scope.json": json.dumps(
                            {k: config[k] for k in ("repository", "base_branch", "allowed_paths")}
                        ),
                    },
                }
            }
            config["epic_delivery"]["integration_broker"]["approved_digest"] = binding_digest(
                row, code
            )
            metadata.update(row=row, code=code)
            return config

        f = legacy.NativeIntegrationTests()
        with patch.object(legacy, "settings", native_settings):
            f.setUp()
        self.addCleanup(f.doCleanups)
        journal, root, config = f.fixture.f.journal, f.root, f.config
        rows, captured = {}, {}
        path = "/api/automations/" + metadata["row"]["id"]

        def request(method, url, payload=None):
            if method == "GET" and url == path:
                return metadata["row"], {}
            if method == "GET" and url in {path + "/code", path + "/code?version=1"}:
                return metadata["code"], {}
            if method == "GET" and url.endswith("/github-connections"):
                return {
                    "connections": [{"id": config["github_connection_id"], "kind": "github_app"}]
                }, {}
            if method == "GET" and url == path + "/runs?limit=100":
                return {
                    "runs": [{"id": r["id"], "item_id": r.get("item_id")} for r in rows.values()]
                }, {}
            if method == "GET" and url.startswith(path + "/runs/"):
                return rows[url.rsplit("/", 1)[1]], {}
            self.assertEqual((method, url), ("POST", path + "/run"))
            wire = decode_request(payload["data"])
            status = 200
            if (
                refusal_retry
                and wire["method"] == "EPIC_ACTION"
                and wire["payload"]["body"]["action"]["kind"] == "refresh"
                and not captured.get("refused")
            ):
                captured["refused"] = True
                status, body = (
                    400,
                    {"code": "broker_pre_effect_refused", "effect_not_started": True},
                )
            else:
                body, _ = f.transport.request(wire["method"], wire["path"], wire["payload"])
            rid = "run_legacy_integration_" + str(len(rows))
            rows[rid] = {
                "id": rid,
                "automation_id": metadata["row"]["id"],
                "status": "succeeded",
                "code_ref": "v1",
                "output_cut": False,
                "item": {"event": {"data": payload["data"]}},
                "output_tail": MARKER
                + json.dumps({"request_digest": digest(wire), "status": status, "body": body}),
            }
            if queued:
                item = "itm_" + rid
                rows[rid]["item_id"] = rows[rid]["item"]["id"] = item
                return {"run": None, "item": {"id": item}}, {}
            return {"run": {"id": rid}}, {}

        http = SimpleNamespace(request=request)
        f.actions.transport = ScriptTransport(
            {**config, "native_broker": config["epic_delivery"]["integration_broker"]},
            http,
            journal,
            root,
            control_key=True,
        )
        if pending:
            from collegium_pipeline.aggregate_recovery import _read_helper_tails
            from collegium_pipeline.config import config_digest

            save, record = journal.before_effect, journal.record

            def checkpoint(operation):
                result = save(operation)
                if operation.get("kind") == "broker":
                    captured["through"] = journal.connection.execute(
                        "SELECT MAX(sequence) FROM events"
                    ).fetchone()[0]
                return result

            def cut(rid, kind, value):
                if rid == root and kind == "broker_done":
                    raise RuntimeError("cut legacy integration before completion")
                return record(rid, kind, value)

            assigned = ScriptTransport.assigned_run

            def cut_assignment(transport, item_id, mutation):
                if queue_only and mutation:
                    raise RuntimeError("cut legacy integration before completion")
                return assigned(transport, item_id, mutation)

            with (
                patch.object(journal, "before_effect", checkpoint),
                patch.object(journal, "record", side_effect=cut),
                patch.object(ScriptTransport, "assigned_run", cut_assignment),
            ):
                with self.assertRaisesRegex(RuntimeError, "integration before completion"):
                    f.actions.ensure(f.engine)
            if queue_only:
                self.assertFalse(
                    any(
                        e["kind"] == "broker_rpc_started" and e["data"].get("mutation") is True
                        for e in journal.events(root)
                    )
                )
            before, jobs, effects = (
                tuple(journal.connection.iterdump()),
                len(rows),
                copy.deepcopy(f.transport.requests),
            )
            for _ in range(2):
                helpers, _ = _read_helper_tails(
                    config,
                    journal,
                    http,
                    {config_digest(config): config},
                    captured["through"],
                    "service-key",
                    f.engine.artifacts,
                )
                for e in journal.events(root):
                    if e["sequence"] > captured["through"] and e["kind"] in {
                        "broker_rpc_intent",
                        "broker_rpc_started",
                        "broker_rpc_queued",
                    }:
                        self.assertIn((root, digest(e["data"])), helpers)
            self.assertEqual(tuple(journal.connection.iterdump()), before)
            self.assertEqual(len(rows), jobs)
            self.assertEqual(f.transport.requests, effects)
            if not queue_complete:
                return
        f.actions.ensure(f.engine)
        if queue_complete:
            self.assertFalse(
                any(
                    e["kind"] == "broker_rpc_started" and e["data"].get("mutation") is True
                    for e in journal.events(root)
                )
            )
            self.assertEqual(sum(r[0] == "EPIC_ACTION" for r in f.transport.requests), 1)
        if refusal_retry:
            from collegium_pipeline import epic_integration
            from collegium_pipeline.transport import RemoteError

            refresh = f.actions.refresh

            def retry(engine, node, base):
                source_checkpoint = {}
                saved = journal.before_effect

                def capture_source(op):
                    result = saved(op)
                    if refusal_cut and op.get("kind") == "broker":
                        from scripts.aggregate import bindings

                        source_checkpoint.update(
                            data=journal.connection.serialize(),
                            through=journal.events(root)[-1]["sequence"],
                            actual={
                                "events": {"last_sequence": journal.events(root)[-1]["sequence"]},
                                "journal": bindings._client_journal_witness(journal),
                            },
                        )
                    return result

                with patch.object(journal, "before_effect", capture_source):
                    if refusal_queue_only:
                        assigned = ScriptTransport.assigned_run

                        def cut_refused_queue(transport, item_id, mutation):
                            if mutation:
                                raise RuntimeError("cut queued refusal before started")
                            return assigned(transport, item_id, mutation)

                        with patch.object(ScriptTransport, "assigned_run", cut_refused_queue):
                            with self.assertRaisesRegex(RuntimeError, "cut queued refusal"):
                                refresh(engine, node, base)
                        refused = next(
                            rid
                            for rid, row in rows.items()
                            if json.loads(row["output_tail"][len(MARKER) :])["status"] == 400
                        )
                        self.assertFalse(
                            any(
                                e["kind"] == "broker_rpc_started"
                                and e["data"].get("remote_run") == refused
                                for e in journal.events(root)
                            )
                        )
                    else:
                        with self.assertRaises(RemoteError) as error:
                            refresh(engine, node, base)
                        self.assertEqual(error.exception.status, 400)
                prepared = next(
                    e["data"]["core"]
                    for e in reversed(journal.events(root))
                    if e["kind"] == "epic_integration_prepared"
                )
                operation = {
                    "kind": "broker",
                    "run_id": root,
                    "key": "integration:" + prepared["action_id"],
                    "operation": "epic_integration",
                    "payload": prepared,
                }
                before = tuple(journal.connection.iterdump())
                helpers = len(rows)
                with patch.dict(
                    "os.environ",
                    {
                        "LAP_AUTOMATION_ID": f.identity["automation_id"],
                        "LAP_RUN_ID": f.identity["run_id"],
                        "LAP_ATTEMPT_ID": f.identity["attempt_id"],
                    },
                ):
                    for _ in range(2):
                        proof = epic_integration.reconcile(
                            config, journal, http, operation, control_key="service-key"
                        )
                        self.assertTrue(proof["not_started"])
                        self.assertEqual(tuple(journal.connection.iterdump()), before)
                self.assertEqual(len(rows), helpers)
                f.actions.identity = {
                    **f.identity,
                    "run_id": "run_retry",
                    "attempt_id": "att_retry",
                }
                if refusal_cut:
                    from collegium_pipeline.aggregate_recovery import (
                        _memory_matches,
                        _read_helper_tails,
                    )
                    from collegium_pipeline.config import config_digest
                    from collegium_pipeline.store import CheckpointError

                    data, through, actual = (
                        source_checkpoint[k] for k in ("data", "through", "actual")
                    )
                    save = journal.before_effect

                    def cut_checkpoint(op):
                        if op == {"kind": "tick", "run_id": root}:
                            raise RuntimeError("cut refusal checkpoint")
                        return save(op)

                    with patch.object(journal, "before_effect", cut_checkpoint):
                        with self.assertRaisesRegex(CheckpointError, "cut refusal checkpoint"):
                            refresh(engine, node, base)
                    snapshot = tuple(journal.connection.iterdump())
                    jobs, effects = len(rows), copy.deepcopy(f.transport.requests)
                    for _ in range(2):
                        helpers, contexts = _read_helper_tails(
                            config,
                            journal,
                            http,
                            {config_digest(config): config},
                            through,
                            "service-key",
                            f.engine.artifacts,
                        )
                        self.assertEqual(
                            _memory_matches(
                                journal,
                                data,
                                actual,
                                "source-checkpoint",
                                {"operation": operation, "identity": f.identity},
                                [],
                                read_helpers=helpers,
                                contexts=contexts,
                            ),
                            [],
                        )
                    self.assertEqual(tuple(journal.connection.iterdump()), snapshot)
                    self.assertEqual((len(rows), f.transport.requests), (jobs, effects))
                    refusal = next(
                        e for e in journal.events(root) if e["kind"] == "epic_integration_refusal"
                    )
                    forged = Journal(":memory:")
                    self.addCleanup(forged.close)
                    journal.connection.backup(forged.connection)
                    forged.connection.execute(
                        "UPDATE events SET data=? WHERE sequence=?",
                        (
                            json.dumps({**refusal["data"], "native_run": "run_foreign"}),
                            refusal["sequence"],
                        ),
                    )
                    with self.assertRaisesRegex(PolicyError, "refusal tail differs"):
                        _read_helper_tails(
                            config,
                            forged,
                            http,
                            {config_digest(config): config},
                            through,
                            "service-key",
                            f.engine.artifacts,
                        )
                f.actions.synchronize(engine)
                result = refresh(engine, node, base)
                actual = [
                    r
                    for r in f.transport.requests
                    if r[0] == "EPIC_ACTION" and r[2]["body"]["action"]["kind"] == "refresh"
                ]
                self.assertEqual(len(actual), 1)
                self.assertEqual(actual[0][2]["body"]["native_identity"], f.actions.identity)
                self.assertEqual(
                    sum(e["kind"] == "epic_integration_refusal" for e in journal.events(root)), 1
                )
                return result

            with patch.object(f.actions, "refresh", side_effect=retry):
                f.test_refreshed_child_gets_fresh_quality_workers_without_consuming_a_repair()
            return
        jobs, calls = len(rows), copy.deepcopy(f.transport.requests)
        before = tuple(journal.connection.iterdump())
        environ = {
            "LAP_AUTOMATION_ID": f.identity["automation_id"],
            "LAP_RUN_ID": f.identity["run_id"],
            "LAP_ATTEMPT_ID": f.identity["attempt_id"],
        }
        with patch.dict("os.environ", environ):
            for _ in range(2):
                self.assertTrue(
                    _completed_broker_observations(
                        config, journal, http, None, "service-key", f.engine.artifacts
                    )
                )
            if malformed:
                rid = next(
                    rid
                    for rid, row in rows.items()
                    if decode_request(row["item"]["event"]["data"])["method"] == "EPIC_ACTION"
                )
                original = copy.deepcopy(rows[rid])
                for field, value, message in (
                    ("code_ref", None, "native helper producer"),
                    ("output_tail", MARKER + "{", "native response JSON"),
                ):
                    with self.subTest(field=field):
                        rows[rid][field] = value
                        try:
                            with self.assertRaisesRegex(PolicyError, message):
                                _completed_broker_observations(
                                    config, journal, http, None, "service-key", f.engine.artifacts
                                )
                        finally:
                            rows[rid] = copy.deepcopy(original)
                self.assertEqual(tuple(journal.connection.iterdump()), before)
                self.assertEqual((len(rows), f.transport.requests), (jobs, calls))
                return
            isolated = Journal(":memory:")
            self.addCleanup(isolated.close)
            journal.connection.backup(isolated.connection)
            isolated.connection.execute(
                "DELETE FROM events WHERE run_id=? AND (kind='broker_rpc_intent' OR "
                "(kind='broker_rpc_started' AND json_extract(data,'$.mutation')=1))",
                (root,),
            )
            with self.assertRaisesRegex(PolicyError, "original.*(mutation|write|helper)"):
                _completed_broker_observations(
                    config, isolated, http, None, "service-key", f.engine.artifacts
                )
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(len(rows), jobs)
        self.assertEqual(f.transport.requests, calls)

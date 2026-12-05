"""Pinned native-shaped target receipts, signed cache and no replayed effects."""

import base64
import copy
import json
import unittest
from unittest.mock import patch

import test_target_client
import test_target_probe_client
import test_target_repo_probe_client
import test_target_repo_witness

from collegium_pipeline import target_probe, target_repo_client, target_revision
from collegium_pipeline.aggregate_recovery import _completed_broker_observations
from collegium_pipeline.aggregate_recovery_reads import completed_target
from collegium_pipeline.domain import PolicyError, digest
from collegium_pipeline.native_broker import MARKER, ScriptTransport, binding_digest
from collegium_pipeline.recovery import Checkpoints, WriteAhead
from collegium_pipeline.store import Journal
from scripts.native_github_broker import decode_request


class LegacyTargetCompletionTests(unittest.TestCase):
    def test_malformed_native_read_wires_and_outputs_raise_policy_error(self):
        from types import SimpleNamespace

        from collegium_pipeline.aggregate_recovery_reads import original_read, read_request

        request = {"method": "GET", "path": "/repos/owner/repo/read", "payload": None}
        item = {"key": digest(request), "remote_run": "run_original", "mutation": False}
        transport = SimpleNamespace(binding={"automation_id": "aut_read"})
        row = {
            "id": "run_original",
            "automation_id": "aut_read",
            "code_ref": "v1",
            "status": "succeeded",
            "output_cut": False,
            "item": {"event": {"data": request}},
            "output_tail": MARKER + "{",
        }
        cases = {
            "compressed_wire": lambda: read_request(
                {"encoding": "zlib-base64", "request_digest": "a" * 64, "data": "bm90LXpsaWI="}
            ),
            "response_json": lambda: original_read(transport, item, request, "v1", row),
        }
        for name, observe in cases.items():
            with self.subTest(case=name):
                with self.assertRaisesRegex(PolicyError, "decode|JSON"):
                    observe()

    def test_completed_target_requires_original_write_and_full_readback(self):
        self.check_completed_target()

    def test_completed_probe_requires_original_write_and_full_readback(self):
        self.check_completed_target(probe=True)

    def test_completed_target_read_survives_identical_helper_code_at_new_revision(self):
        self.check_completed_target(revised=True)

    def test_nonobject_original_mutation_and_read_receipts_fail_as_policy_errors(self):
        self.check_completed_target(malformed=True)

    def pin(self, f):
        config = f.engine.config
        helper = f.binding["automation_id"]
        row = {
            "id": helper,
            "project_id": config["project_id"],
            "status": "paused",
            "triggers": [],
            "target": {
                "kind": "script",
                "command": "python3 reviewed_target.py",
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
                    "reviewed_target.py": "# receipt-verification fixture\n",
                    "broker_scope.json": json.dumps(
                        {
                            "repository": config["repository"],
                            "base_branch": f.policy["integration_branch"],
                            "allowed_paths": f.policy["allowed_paths"],
                        }
                    ),
                },
            }
        }
        f.binding["approved_digest"] = binding_digest(row, code)
        return row, code

    def test_pending_target_receipt_keeps_original_signed_witness_without_a_replay(self):
        self.check_completed_target(pending=True)

    def test_pending_probe_receipt_keeps_original_signed_witness_without_a_replay(self):
        self.check_completed_target(probe=True, pending=True)

    def test_queue_only_target_finishes_with_its_original_mutation_receipt(self):
        self.check_completed_target(pending=True, queue_only=True)

    def test_queue_only_probe_finishes_with_its_original_mutation_receipt(self):
        self.check_completed_target(probe=True, pending=True, queue_only=True)

    def test_pending_repository_target_keeps_its_typed_native_scope(self):
        self.check_completed_target(repository=True, pending=True)

    def test_pending_repository_probe_keeps_its_typed_native_scope(self):
        self.check_completed_target(repository=True, probe=True, pending=True)

    def check_completed_target(
        self,
        *,
        probe=False,
        revised=False,
        malformed=False,
        pending=False,
        queue_only=False,
        repository=False,
    ):
        templates = test_target_client.test_epic_templates.EpicTemplateTests
        setup = templates.setUp

        def native_profile(case):
            setup(case)
            case.parent["github_connection_id"] = "ghc_fixture_app"

        metadata = None
        with patch.object(templates, "setUp", native_profile):
            if repository:
                with patch.object(
                    test_target_repo_witness.RepositoryWitnessTests,
                    "native_helper",
                    True,
                    create=True,
                ):
                    if probe:
                        scenario = test_target_repo_probe_client.RepositoryProbeClientTests()
                        scenario.setUp()
                        self.addCleanup(scenario.doCleanups)
                        scenario.transport_patch.stop()
                        witness = scenario.w
                    else:
                        witness = test_target_repo_witness.RepositoryWitnessTests()
                        witness.setUp()
                        self.addCleanup(witness.doCleanups)
                f = witness.f
                f.policy = witness.policy
                f.binding = f.engine.config["epic_execution"]["target_policy"]["helper_binding"]
                metadata = witness.helper_metadata
            elif probe:
                setup_client = test_target_client.TargetClientTests.setUp
                pinned = []

                def native_client(case):
                    setup_client(case)
                    pinned.append(self.pin(case))

                with patch.object(test_target_client.TargetClientTests, "setUp", native_client):
                    scenario = test_target_probe_client.TargetProbeClientTests()
                    scenario.setUp()
                self.addCleanup(scenario.doCleanups)
                scenario.patch.stop()
                f = scenario.s.f
                metadata = pinned[0]
            else:
                f = test_target_client.TargetClientTests()
                f.setUp()
                self.addCleanup(f.doCleanups)
        config, journal, root, key = f.engine.config, f.journal, f.root, f.rpc.key
        row, code = metadata or self.pin(f)
        historical = copy.deepcopy(code)
        helper = f.binding["automation_id"]
        original_http = f.http.request
        runs, external, effects = {}, {}, []
        path = "/api/automations/" + helper

        def request(method, url, payload=None):
            if method == "GET" and url == path:
                return row, {}
            if method == "GET" and url == path + "/code":
                return code, {}
            if method == "GET" and url == path + "/code?version=1":
                return historical, {}
            if method == "GET" and url == path + "/runs?limit=100":
                return {
                    "runs": [{"id": rid, "item_id": r.get("item_id")} for rid, r in runs.items()]
                }, {}
            if method == "GET" and url.startswith(path + "/runs/"):
                return runs[url.rsplit("/", 1)[1]], {}
            if method == "GET" and url.endswith("/github-connections"):
                return {
                    "connections": [{"id": config["github_connection_id"], "kind": "github_app"}]
                }, {}
            if method == "POST" and url == path + "/run":
                wire = decode_request(payload["data"])
                inner = wire["payload"]["request"] if repository else wire["payload"]
                body = (
                    target_probe.verified(inner["proof"], scenario.policy, f.policy, key)
                    if probe
                    else target_revision.verified(inner["proof"], f.policy, key)["body"]
                )
                if wire["method"] == "GET":
                    value = {"observed": bool(external), **external}
                else:
                    expected = "TARGET_REPO_PROBE_CLOSE" if probe else "TARGET_REPO_REVISION"
                    self.assertEqual(
                        wire["method"],
                        expected if repository else "PROBE_CLOSE" if probe else "TARGET_REVISION",
                    )
                    effects.append(wire)
                    if probe:
                        external.update(
                            sha=scenario.release["sha"],
                            ref=f.policy["integration_branch"],
                            state="closed",
                            pr=scenario.policy["probe"],
                        )
                    else:
                        external.update(
                            sha=target_revision.commit_identity(
                                body["core"], f.policy, key, tree="5" * 40
                            ),
                            ref=f.policy["integration_branch"],
                            receipt=target_revision.receipt(
                                body["core"], f.policy, key, tree="5" * 40
                            ),
                            already_observed=True,
                            observed_target=body["core"]["target_head"],
                            target_current=True,
                        )
                    value = copy.deepcopy(external)
                rid = "run_legacy_target_" + str(len(runs))
                runs[rid] = {
                    "id": rid,
                    "automation_id": helper,
                    "code_ref": "v1",
                    "status": "succeeded",
                    "output_cut": False,
                    "item": {"event": {"data": payload["data"]}},
                    "output_tail": MARKER
                    + json.dumps({"request_digest": digest(wire), "status": 200, "body": value}),
                }
                if queue_only and wire["method"] != "GET":
                    item = "itm_" + rid
                    runs[rid]["item_id"] = runs[rid]["item"]["id"] = item
                    return {"run": None, "item": {"id": item}}, {}
                return {"run": {"id": rid}}, {}
            return original_http(method, url, payload)

        with patch.object(f.http, "request", side_effect=request):
            if repository and not probe:
                journal.record(root, "epic_target_prepared", witness.proof)
                action = target_repo_client.Actions(
                    config, journal, f.http, root, key, observation_only=False
                )
            else:
                action = scenario.prepare() if probe else f.prepare()
            checkpoints = Checkpoints(config, f.rpc, key)
            writer = WriteAhead(
                config, journal, f.f.f.directory, checkpoints, f.identity, profiles=f.f.registry
            )
            journal.before_effect = writer.save
            if pending:
                from collegium_pipeline.aggregate_recovery import _read_helper_tails

                record = journal.record

                def cut(rid, kind, value):
                    if (
                        rid == root
                        and kind == "broker_done"
                        and value["key"] == action.descriptor()["key"]
                    ):
                        raise RuntimeError("cut legacy target before completion")
                    return record(rid, kind, value)

                assigned = ScriptTransport.assigned_run

                def cut_assignment(transport, item_id, mutation):
                    if queue_only and mutation:
                        raise RuntimeError("cut legacy target before completion")
                    return assigned(transport, item_id, mutation)

                with (
                    patch.object(journal, "record", side_effect=cut),
                    patch.object(ScriptTransport, "assigned_run", cut_assignment),
                ):
                    with self.assertRaisesRegex(RuntimeError, "target before completion"):
                        action.perform()
                _, value = checkpoints.get()
                import sqlite3
                import tempfile
                from pathlib import Path

                with tempfile.TemporaryDirectory() as temporary:
                    checkpoint_path = Path(temporary) / "checkpoint.sqlite3"
                    checkpoint_path.write_bytes(base64.b64decode(value["journal"]))
                    snapshot = sqlite3.connect(
                        checkpoint_path.as_uri() + "?mode=ro&immutable=1", uri=True
                    )
                    try:
                        through = snapshot.execute("SELECT MAX(sequence) FROM events").fetchone()[0]
                    finally:
                        snapshot.close()
                before, jobs = tuple(journal.connection.iterdump()), len(runs)
                for _ in range(2):
                    helpers, _ = _read_helper_tails(
                        config, journal, f.http, f.f.registry, through, key, f.engine.artifacts
                    )
                    for e in journal.events(root):
                        if e["sequence"] > through and e["kind"] in {
                            "broker_rpc_intent",
                            "broker_rpc_started",
                            "broker_rpc_queued",
                        }:
                            self.assertIn((root, digest(e["data"])), helpers)
                self.assertEqual(tuple(journal.connection.iterdump()), before)
                self.assertEqual(len(runs), jobs)
                self.assertEqual(len(effects), 1)
                if not queue_only:
                    return
            cached = action.perform()
            if queue_only:
                self.assertFalse(
                    any(
                        e["kind"] == "broker_rpc_started" and e["data"].get("mutation") is True
                        for e in journal.events(root)
                    )
                )
            self.assertEqual(len(effects), 1)
            if revised:
                code["current"]["version"] = 2
            done = next(
                e
                for e in journal.events(root)
                if e["kind"] == "broker_done" and e["data"]["key"] == action.descriptor()["key"]
            )
            before = tuple(journal.connection.iterdump())
            jobs = len(runs)
            for _ in range(2):
                proof = completed_target(config, journal, f.http, action.descriptor(), done, key)
                self.assertEqual(proof["result"], cached)
            if not probe:
                observed = _completed_broker_observations(
                    config, journal, f.http, f.f.registry, key, f.engine.artifacts
                )
                evidence = next(v for v in observed if v["root"] == root)["evidence"]
                self.assertEqual(evidence.get("result", evidence), cached)
            self.assertEqual(tuple(journal.connection.iterdump()), before)
            self.assertEqual(len(runs), jobs)
            self.assertEqual(len(effects), 1)
            if revised:
                from collegium_pipeline.aggregate_recovery_reads import (
                    approved_read_code,
                    original_read,
                )

                read = {
                    "method": "GET",
                    "path": action.path + "/observe",
                    "payload": action.payload("observe"),
                }
                event = next(
                    e
                    for e in journal.events(root)
                    if e["kind"] == "broker_rpc_started" and e["data"]["key"] == digest(read)
                )
                approved = approved_read_code(action.transport)
                original = copy.deepcopy(historical["current"])
                historical["current"]["files"] = {"entry.py": "different historical source"}
                with self.assertRaisesRegex(PolicyError, "read code"):
                    original_read(action.transport, event["data"], read, approved)
                historical["current"] = {**original, "version": 2}
                with self.assertRaisesRegex(PolicyError, "read code"):
                    original_read(action.transport, event["data"], read, approved)
                historical["current"] = original
                self.assertEqual(tuple(journal.connection.iterdump()), before)
                self.assertEqual(len(runs), jobs)
                self.assertEqual(len(effects), 1)
            if malformed:
                for mutation in (True, False):
                    with self.subTest(mutation=mutation):
                        native = [
                            r
                            for r in runs.values()
                            if (decode_request(r["item"]["event"]["data"])["method"] != "GET")
                            is mutation
                        ][-1]
                        previous = native["output_tail"]
                        native["output_tail"] = MARKER + "[]"
                        try:
                            with self.assertRaises(PolicyError):
                                completed_target(
                                    config, journal, f.http, action.descriptor(), done, key
                                )
                        finally:
                            native["output_tail"] = previous
                self.assertEqual(tuple(journal.connection.iterdump()), before)
                self.assertEqual(len(runs), jobs)
                self.assertEqual(len(effects), 1)
            isolated = Journal(":memory:")
            self.addCleanup(isolated.close)
            journal.connection.backup(isolated.connection)
            for alteration in (
                {"sha": "f" * 40},
                {"state": "open"} if probe else {"target_current": False},
            ):
                with self.subTest(alteration=alteration):
                    changed = copy.deepcopy(done)
                    changed["data"]["result"].update(alteration)
                    isolated.connection.execute(
                        "UPDATE events SET data=? WHERE sequence=?",
                        (json.dumps(changed["data"]), done["sequence"]),
                    )
                    if not probe:
                        with self.assertRaisesRegex(PolicyError, "completed target"):
                            _completed_broker_observations(
                                config, isolated, f.http, f.f.registry, key, f.engine.artifacts
                            )
                    with self.assertRaises(PolicyError):
                        completed_target(
                            config, isolated, f.http, action.descriptor(), changed, key
                        )

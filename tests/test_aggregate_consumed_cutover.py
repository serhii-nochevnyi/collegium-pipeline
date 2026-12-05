"""Real SDK/ledger/checkpoint cutover; platform metadata and HTTPS are fixtures."""

import copy
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_aggregate_jira_http as sdk_fx
import test_aggregate_jira_retirement as retirement_fx
from test_aggregate_custody import KEY
from test_checkpoint_delta import Rpc

from collegium_pipeline import aggregate_recovery
from collegium_pipeline.artifacts import Artifacts
from collegium_pipeline.broker import PRBroker
from collegium_pipeline.checkpoint_codec import pack
from collegium_pipeline.config import config_digest
from collegium_pipeline.delivery_workers import NativeJobs
from collegium_pipeline.domain import AdmissionHeld, PolicyError, Task, digest, select_model
from collegium_pipeline.epics import Epics
from collegium_pipeline.jira_export import Export
from collegium_pipeline.native_broker import NativeGithubApp, mutation_request
from collegium_pipeline.platform import Collegium, WorkerBinding, agent_digest
from collegium_pipeline.recovery import WriteAhead, reconcile_workers
from collegium_pipeline.recovery_clients import ObservationGithub
from collegium_pipeline.store import CheckpointError, Journal
from collegium_pipeline.transport import RemoteError as PlatformRemoteError
from scripts.aggregate import (
    actor,
    bindings,
    jira_export,
    jira_http,
    jira_receipts,
    native_execution,
    origin,
    pool_route,
    sources,
    state_file,
    worker_http,
)
from scripts.aggregate.ledger import Denied
from scripts.aggregate.transport import RemoteError


class ConsumedJiraCutoverTests(unittest.TestCase):
    def scenario(
        self,
        *,
        outcome="reply",
        before_stop=None,
        workers=None,
        derived=False,
        reuse_worker_sessions=False,
        epic=False,
    ):
        owner = retirement_fx.JiraRetirementTests()
        self.addCleanup(owner.doCleanups)
        prepared = sdk_fx.JiraHttpTests.prepared
        issues = {}

        def write_issue(arguments):
            data = arguments["inputs"]
            key = "SNTEST1-" + str(len(issues) + 1)
            issues[key] = {
                "id": str(len(issues) + 1),
                "key": key,
                "fields": {
                    "project": {"id": "16981"},
                    "issuetype": {"id": "10000" if data["issueType"] == "Epic" else "10002"},
                    "labels": data["labels"],
                    "parent": {"key": data.get("parent")},
                },
            }
            return {"id": issues[key]["id"], "key": key}

        def prepare(sdk_owner, *args, **kwargs):
            return prepared(
                sdk_owner,
                *args,
                **kwargs,
                prepare_write=outcome not in {"external", "export"},
                write_handler=write_issue if outcome == "export" else None,
            )

        setup = sdk_fx.JiraHttpTests.setup_broker

        def with_handles(sdk_owner, *args, **kwargs):
            value = setup(
                sdk_owner,
                *args,
                **kwargs,
                workers=workers,
                epic=outcome == "export" or derived or epic,
                reuse_worker_sessions=reuse_worker_sessions,
            )
            sdk_owner.native_broker, sdk_owner.broker = value[5:7]
            return value

        register = sdk_fx.JiraHttpTests.registered_authority

        def native_rpc(*args, **kwargs):
            rpc = Rpc(*args, **kwargs)
            rpc.config["recovery_store"]["automation_id"] = "aut_" + "4" * 32
            return rpc

        def registered(sdk_owner, original, instance, **kwargs):
            value = register(sdk_owner, original, instance, **kwargs)
            _, authority, row, code, _, _ = value
            settings = json.loads(code["current"]["files"][native_execution.SETTINGS])
            source = settings["sources"][0]
            folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
            store = native_rpc(folder, owner=source["automation_id"], project=source["project_id"])
            # Native archive and RPC clients have distinct pin projections.
            # Configure each before issuing any original grant or receipt.
            source["recovery_store"]["approved_digest"] = origin.binding_digest(
                store.row, store.code
            )
            code["current"]["files"][native_execution.SETTINGS] = json.dumps(settings)
            authority["approved_digest"] = origin.binding_digest(row, code)
            http = value[0]
            previous = http.request.side_effect
            store_path = "/api/automations/" + source["recovery_store"]["automation_id"]
            store_row = {
                "id": source["recovery_store"]["automation_id"],
                **copy.deepcopy(store.row),
            }
            store_code = copy.deepcopy(store.code)
            store_code["current"]["version"] = 1

            def store_metadata(method, path, *args, **kwargs):
                if method == "GET" and path in {store_path, store_path + "/code"}:
                    return copy.deepcopy(store_row if path == store_path else store_code), {}
                return previous(method, path, *args, **kwargs)

            http.request.side_effect = store_metadata
            return value

        original_policy = sdk_fx.source_fx.policy

        def policy():
            value = original_policy()
            if outcome == "export" or derived or epic:
                value["ceilings"]["epic:*"] = value["ceilings"].pop("epic:E")
            return value

        with (
            patch.object(sdk_fx.source_fx, "policy", side_effect=policy),
            patch.object(sdk_fx.JiraHttpTests, "registered_authority", new=registered),
            patch.object(sdk_fx.JiraHttpTests, "setup_broker", new=with_handles),
            patch.object(sdk_fx.JiraHttpTests, "prepared", new=prepare),
            patch.object(sdk_fx, "Rpc", side_effect=native_rpc),
            patch.object(sdk_fx.base, "Rpc", side_effect=native_rpc),
        ):
            sdk_owner, values = owner.fixture(expired=outcome == "unknown")
        journal, root, posts, context, operation, wanted, sdk, requests = values
        authority = sdk_owner.source_fixture
        if outcome == "external":
            pass
        elif outcome == "export":
            engine = Epics(context.config, journal, None, context.http, context.artifacts)
            doc = engine.load(root)
            doc["investigation_handoff"] = copy.deepcopy(
                sdk_owner.export.doc["investigation_handoff"]
            )
            doc["investigation_handoff"]["graph_digest"] = digest(doc["graph"])
            doc.update(state="paused", paused=True, graph_digest=digest(doc["graph"]))
            engine.save(root, doc)

            def reads(tool, **args):
                if tool == "searchJiraIssuesUsingJql":
                    marker = args["jql"].split('labels = "')[1][:-1]
                    return {
                        "issues": [
                            copy.deepcopy(i)
                            for i in issues.values()
                            if marker in i["fields"]["labels"]
                        ],
                        "isLast": True,
                    }
                self.assertEqual(tool, "getJiraIssue")
                return copy.deepcopy(issues[args["issueIdOrKey"]])

            connection = SimpleNamespace(call=reads)
            sdk_owner.export = Export(engine, root, sdk_owner.export.policy, connection)
            for _ in range(90):
                try:
                    record = jira_export.run(sdk_owner.export, context, sdk=sdk)
                    self.assertEqual(record["issues"]["epic"]["state"], "verified")
                    break
                except AdmissionHeld:
                    continue
            else:
                self.fail("Original export did not finish")
            self.enterContext(
                patch.dict(
                    "sys.modules", {"lap_mcp": SimpleNamespace(connection=lambda alias: connection)}
                )
            )
        elif outcome == "refused":

            def refuse(_):
                raise Denied("fixture_before_http")

            journal.aggregate_rpc_guard = refuse
            with self.assertRaisesRegex(Denied, "fixture_before_http"):
                sdk_owner.call(context, operation, wanted, sdk)
            journal.aggregate_rpc_guard = None
        elif outcome == "unknown":
            with self.assertRaisesRegex(Denied, "original_submission_requires_reconciliation"):
                sdk_owner.call(context, operation, wanted, sdk)
        else:
            self.assertEqual(
                sdk_owner.call(context, operation, wanted, sdk), {"id": "1", "key": "SNTEST1-1"}
            )
        self.assertEqual(
            sum(r["method"] == "tools/call" for r in requests),
            2 if outcome == "export" else int(outcome not in {"refused", "external"}),
        )
        extra = before_stop(sdk_owner, journal, root, context) if before_stop else None
        if derived:
            root = extra.root
            from scripts.aggregate import client_hold

            journal.before_effect = WriteAhead(
                context.config,
                journal,
                Path(journal.connection.execute("PRAGMA database_list").fetchone()[2]).parent
                / "artifacts",
                authority.source_checkpoints,
                context.client.native,
                profiles=extra.profiles,
            ).save
            journal.aggregate_hold_guard = None
            client_hold.guard(journal)
        # Finish the old source run through its real write-ahead path. An
        # uncommitted local SDK retry tail must not be silently imported.
        journal.checkpoint({"kind": "tick", "run_id": root, "phase": "source-stop"})
        http = context.http
        original_get, original_download = (
            http.request.side_effect,
            sources.subprocess.run.side_effect,
        )
        source_path = "/api/automations/" + context.client.writer["automation_id"]
        source_row, _ = original_get("GET", source_path)
        source_code, _ = original_get("GET", source_path + "/code")
        source_run, _ = original_get(
            "GET", source_path + "/runs/" + context.client.writer["run_id"]
        )
        source_row, source_code, source_run = (
            copy.deepcopy(source_row),
            copy.deepcopy(source_code),
            copy.deepcopy(source_run),
        )
        source_row["running_run_id"] = None
        source_run.update(
            status="failed",
            item={
                "source": "manual",
                "event": {
                    "type": "lap.automation.manual",
                    "data": extra.native_event if derived else {"action": "deliver"},
                },
            },
        )
        source_run["attempts"][0]["status"] = "failed"
        source_runs = {source_run["id"]: source_run}
        old_binding = copy.deepcopy(context.client.binding)
        auth_path = "/api/automations/" + old_binding["authority"]["automation_id"]
        auth_row, _ = original_get("GET", auth_path)
        auth_code, _ = original_get("GET", auth_path + "/code")
        auth_row, auth_code = copy.deepcopy(auth_row), copy.deepcopy(auth_code)
        auth_row["running_run_id"] = None
        config = json.loads(auth_code["current"]["files"][native_execution.SETTINGS])
        source = copy.deepcopy(origin.registered(config["sources"], context.client.writer))
        self.assertEqual(source["approved_digest"], origin.binding_digest(source_row, source_code))
        checkpoints = authority.source_checkpoints
        store_path = "/api/automations/" + source["recovery_store"]["automation_id"]
        store_row = {
            "id": source["recovery_store"]["automation_id"],
            **copy.deepcopy(checkpoints.http.row),
        }
        store_code = copy.deepcopy(checkpoints.http.code)
        store_code["current"]["version"] = 1
        self.assertEqual(
            source["recovery_store"]["approved_digest"],
            origin.binding_digest(store_row, store_code),
        )
        seen = {}
        auth_runs = {
            authority.run["id"]: copy.deepcopy(authority.run),
            authority.original["id"]: copy.deepcopy(authority.original),
        }
        upgrade_run = None

        def get(method, path, *args, **kwargs):
            if method == "GET" and path.startswith(store_path):
                head = checkpoints.head()["checkpoint"]
                version = seen.setdefault(head, len(seen) + 1)
                attempt = "att_" + head[:32]
                rid = "run_" + head[32:]
                value = (
                    store_row
                    if path == store_path
                    else store_code
                    if path == store_path + "/code"
                    else {
                        "current": version,
                        "versions": [
                            {
                                "version": version,
                                "committed_at": version * 10,
                                "is_current": True,
                                "written_by_attempt": attempt,
                            }
                        ],
                    }
                    if path.endswith("/state/versions")
                    else {"runs": [{"id": rid}]}
                    if path.endswith("?limit=32")
                    else {
                        "id": rid,
                        "automation_id": store_row["id"],
                        "code_ref": "v1",
                        "status": "succeeded",
                        "attempts": [
                            {"id": attempt, "status": "succeeded", "ended_at": version * 10}
                        ],
                    }
                )
                return copy.deepcopy(value), {}
            if method == "GET" and path.startswith(source_path):
                value = (
                    source_row
                    if path == source_path
                    else source_code
                    if path == source_path + "/code"
                    else {"runs": [{"id": rid} for rid in reversed(source_runs)]}
                    if path == source_path + "/runs?limit=100"
                    else source_runs[path.rsplit("/", 1)[1]]
                )
                return copy.deepcopy(value), {}
            if method == "GET" and path == auth_path:
                return copy.deepcopy(auth_row), {}
            if method == "GET" and path == auth_path + "/code":
                return copy.deepcopy(auth_code), {}
            if (
                method == "GET"
                and path.startswith(auth_path + "/runs/")
                and path.rsplit("/", 1)[1] in auth_runs
            ):
                return copy.deepcopy(auth_runs[path.rsplit("/", 1)[1]]), {}
            if method == "GET" and path == auth_path + "/runs?limit=32" and upgrade_run is not None:
                return {"runs": [{"id": rid} for rid in reversed(auth_runs)]}, {}
            return original_get(method, path, *args, **kwargs)

        http.request.side_effect = get

        def download(argv, **kwargs):
            if store_path not in kwargs["input"]:
                return original_download(argv, **kwargs)
            _, snapshot = checkpoints.get()
            packed = pack(snapshot, legacy=not getattr(checkpoints, "high_compression", False))
            head = hashlib.sha256(packed).hexdigest()
            self.assertEqual(head, checkpoints.head()["checkpoint"])
            with tarfile.open(argv[argv.index("--output") + 1], "w") as archive:
                contents = [
                    (
                        "checkpoints/delivery/head.json",
                        json.dumps({"checkpoint": head, "size": len(packed)}).encode(),
                    )
                ]
                contents += [
                    (f"checkpoints/delivery/{head}/{n // 120_000}", packed[n : n + 120_000])
                    for n in range(0, len(packed), 120_000)
                ]
                for name, body in contents:
                    member = tarfile.TarInfo(name)
                    member.size = len(body)
                    archive.addfile(member, io.BytesIO(body))
            return SimpleNamespace(returncode=0)

        self.enterContext(patch.object(sources.subprocess, "run", side_effect=download))
        source_capture = bindings.capture_source_upgrade(
            source, context.client.policy, old_binding["authority"]["project_id"], http
        )
        plan = bindings.capture_upgrade(
            old_binding, context.client.policy, old_binding["authority"]["project_id"], http
        )
        state_owner = {k: old_binding["authority"][k] for k in ("project_id", "automation_id")}
        before_authority = state_file.decode(
            authority.blob, context.client.policy, state_owner, KEY
        )
        source_code["current"] = {"version": 2, "files": {"source.py": "reviewed SDK successor"}}
        successor = copy.deepcopy(source)
        successor["approved_digest"] = origin.binding_digest(source_row, source_code)
        successor["source_upgrade"] = source_capture
        for guard in ("job_abandonment_guard", "write_abandonment_guard"):
            if guard in successor:
                successor[guard]["approved_digest"] = successor["approved_digest"]
        config["sources"] = [successor]
        native = {
            "project_id": old_binding["authority"]["project_id"],
            "automation_id": old_binding["authority"]["automation_id"],
            "run_id": "run_" + "5" * 32,
            "attempt_id": "att_" + "6" * 32,
        }
        auth_event = {"action": "aggregate", "operation": "upgrade"}
        auth_row["running_run_id"] = native["run_id"]
        auth_code["current"] = {
            "version": 4,
            "files": {
                native_execution.SETTINGS: json.dumps(config),
                native_execution.UPGRADE: json.dumps(plan),
            },
        }
        upgrade_run = {
            "id": native["run_id"],
            "automation_id": native["automation_id"],
            "code_ref": "v4",
            "status": "running",
            "started_by": {"kind": "person", "id": "usr_" + "7" * 32},
            "attempts": [
                {
                    "id": native["attempt_id"],
                    "status": "running",
                    "n": 1,
                    "state_base_version": authority.version,
                }
            ],
            "item": {
                "source": "manual",
                "event": {"type": "lap.automation.manual", "data": auth_event},
            },
        }
        auth_runs[upgrade_run["id"]] = upgrade_run
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (directory / state_file.NAME).write_bytes(authority.blob)
        result = actor.upgrade_exchange(directory, config, native, auth_event, http, KEY, plan)
        self.assertTrue(result["requires_native_commit"])
        authority.blob = (directory / state_file.NAME).read_bytes()
        authority.version += 1
        authority.versions.update(
            current=authority.version,
            versions=[
                {
                    "version": authority.version,
                    "committed_at": 100,
                    "written_by_attempt": native["attempt_id"],
                    "is_current": True,
                }
            ],
        )
        upgrade_run["status"] = "succeeded"
        upgrade_run["attempts"][0].update(status="succeeded", ended_at=100)
        auth_row["running_run_id"] = None
        binding = copy.deepcopy(old_binding)
        binding["authority"]["approved_digest"] = origin.binding_digest(auth_row, auth_code)
        after_authority = state_file.decode(authority.blob, context.client.policy, state_owner, KEY)
        for part in ("registry", "responses"):
            self.assertEqual(after_authority[part], before_authority[part])
        self.assertEqual(
            json.loads(after_authority["checkpoint"])["body"]["snapshot"],
            json.loads(before_authority["checkpoint"])["body"]["snapshot"],
        )
        writer = {
            **context.client.writer,
            "run_id": "run_" + "7" * 32,
            "attempt_id": "att_" + "8" * 32,
        }
        event = {"action": "deliver", "operation": "migrate-client", "root": root}
        source_row["running_run_id"] = writer["run_id"]
        source_runs[writer["run_id"]] = {
            "id": writer["run_id"],
            "automation_id": writer["automation_id"],
            "code_ref": "v2",
            "status": "running",
            "started_by": {"kind": "person", "id": "usr_" + "9" * 32},
            "attempts": [{"id": writer["attempt_id"], "n": 1, "status": "running"}],
            "item": {"source": "manual", "event": {"type": "lap.automation.manual", "data": event}},
        }
        database = Path(journal.connection.execute("PRAGMA database_list").fetchone()[2])
        journal.close()
        journal = Journal(database)
        self.addCleanup(journal.close)
        sdk_owner.export.engine.journal = journal
        journal.before_effect = WriteAhead(
            context.config,
            journal,
            database.parent / "artifacts",
            checkpoints,
            {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")},
            profiles=extra.profiles if derived else None,
        ).save
        return SimpleNamespace(
            journal=journal,
            extra=extra,
            state=database.parent,
            source_row=source_row,
            source_code=source_code,
            authority_row=auth_row,
            authority_code=auth_code,
            authority_runs=auth_runs,
            source_runs=source_runs,
            original_source_run=source_run,
            jira_issues=issues,
            native_registry=successor,
            profiles=extra.profiles
            if derived
            else {
                config_digest(authority.source_config): authority.source_config,
                config_digest(context.config): context.config,
            },
            root=root,
            http=http,
            context=context,
            sdk_owner=sdk_owner,
            operation=operation,
            wanted=wanted,
            requests=requests,
            checkpoints=checkpoints,
            binding=binding,
            policy=context.client.policy,
            writer=writer,
            event=event,
        )

    def cutover(self, f):
        result = bindings.migrate_client_binding(
            f.journal,
            f.binding,
            f.policy,
            f.binding["authority"]["project_id"],
            f.writer,
            f.event,
            f.http,
        )
        self.assertEqual(result["state"], "checkpointed")
        path = Path(f.journal.connection.execute("PRAGMA database_list").fetchone()[2])
        f.journal.close()
        f.journal = Journal(path)
        self.addCleanup(f.journal.close)
        f.sdk_owner.export.engine.journal = f.journal
        self.assertIsNone(f.journal.before_effect)
        self.assertIsNone(getattr(f.journal, "aggregate_native_controller", None))

    def test_consumed_sdk_reply_survives_cutover_and_cold_read_without_another_post(
        self,
    ):
        f = self.scenario()
        original = [
            tuple(row)
            for row in f.journal.connection.execute("SELECT * FROM aggregate_permit_consumptions")
        ]
        self.cutover(f)
        before = tuple(f.journal.connection.iterdump())
        response = jira_receipts.verify(
            f.context.config, f.sdk_owner.export, f.operation, http=f.http
        )
        self.assertEqual(response, {"id": "1", "key": "SNTEST1-1"})
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.assertEqual(
            [
                tuple(row)
                for row in f.journal.connection.execute(
                    "SELECT * FROM aggregate_permit_consumptions"
                )
            ],
            original,
        )
        self.assertEqual(sum(r["method"] == "tools/call" for r in f.requests), 1)

    def test_submitted_unknown_stays_held_after_cutover_without_another_post(self):
        f = self.scenario(outcome="unknown")
        self.cutover(f)
        before = tuple(f.journal.connection.iterdump())
        with self.assertRaisesRegex(Denied, "jira_original_receipt_requires_reconciliation"):
            jira_receipts.verify(f.context.config, f.sdk_owner.export, f.operation, http=f.http)
        with self.assertRaisesRegex(Denied, "jira_requires_positive_before_socket_refusal"):
            jira_http.refusal(
                f.context.config,
                f.journal,
                f.http,
                f.operation,
                f.context.key,
                f.context.artifacts,
            )
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.assertEqual(sum(r["method"] == "tools/call" for r in f.requests), 1)

    def test_before_socket_fact_survives_cutover_without_new_write(self):
        f = self.scenario(outcome="refused")
        self.cutover(f)
        before = tuple(f.journal.connection.iterdump())
        result = jira_http.refusal(
            f.context.config,
            f.journal,
            f.http,
            f.operation,
            f.context.key,
            f.context.artifacts,
        )
        self.assertTrue(result["not_started"])
        self.assertEqual(result["evidence"]["kind"], "source_jira_before_socket_refusal")
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.assertEqual(sum(r["method"] == "tools/call" for r in f.requests), 0)

    def test_completed_export_rejects_result_contradicting_original_jira_response(self):
        def contradict_done(owner, journal, root, context):
            done = next(
                e
                for e in journal.events(root)
                if e["kind"] == "broker_done" and e["data"]["key"] == "jira:create:epic"
            )
            changed = copy.deepcopy(done["data"])
            changed["result"] = {"id": "999", "key": "SNTEST1-999"}
            journal.connection.execute(
                "UPDATE events SET data=? WHERE sequence=?",
                (json.dumps(changed), done["sequence"]),
            )

        f = self.scenario(outcome="export", before_stop=contradict_done)
        self.cutover(f)
        checkpoint = f.checkpoints.head()
        before = tuple(f.journal.connection.iterdump())
        with self.assertRaisesRegex(PolicyError, "completed Jira result differs"):
            aggregate_recovery._completed_broker_observations(
                f.context.config,
                f.journal,
                f.http,
                f.profiles,
                f.checkpoints.key,
                f.state / "artifacts",
            )
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertEqual(len(f.jira_issues), 2)
        self.assertEqual(sum(r["method"] == "tools/call" for r in f.requests), 2)

    def test_completed_export_is_rechecked_in_normal_handoff_without_another_issue(self):
        f = self.scenario(outcome="export")
        self.cutover(f)
        claims = [
            tuple(row)
            for row in f.journal.connection.execute(
                "SELECT * FROM aggregate_permit_consumptions ORDER BY kind,identity"
            )
        ]
        writer = ConsumedWorkerCutoverTests.recovery_start(self, f)
        result = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        proof = result["observations"]["broker"]
        self.assertEqual(len(proof), 2)
        self.assertTrue(all(p["evidence"]["kind"] == "original_jira_export" for p in proof))
        epic = next(p for p in proof if p["key"] == "jira:create:epic")
        self.assertEqual(epic["evidence"]["result"], {"id": "1", "key": "SNTEST1-1"})
        checkpoint = f.checkpoints.head()
        repeated = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertTrue(repeated["duplicate"])
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertEqual(len(f.jira_issues), 2)
        self.assertEqual(sum(r["method"] == "tools/call" for r in f.requests), 2)
        journal = Journal(f.state / "journal.sqlite3")
        self.addCleanup(journal.close)
        self.assertEqual(
            [
                tuple(row)
                for row in journal.connection.execute(
                    "SELECT * FROM aggregate_permit_consumptions ORDER BY kind,identity"
                )
            ],
            claims,
        )

        previous = f.http.request.side_effect
        store_path = "/api/automations/" + f.native_registry["recovery_store"]["automation_id"]

        def changed_limits(method, path, *args, **kwargs):
            value, metadata = previous(method, path, *args, **kwargs)
            if method == "GET" and path == store_path:
                value = {**value, "limits": {"attempt_seconds": 1}}
            return value, metadata

        source_pin = {
            "schema_version": "aggregate-source-pin/v1",
            "policy_digest": f.binding["policy_digest"],
            **{k: f.native_registry[k] for k in ("project_id", "automation_id", "approved_digest")},
        }
        with patch.object(f.http.request, "side_effect", new=changed_limits):
            with self.assertRaisesRegex(Denied, "native_state_owner_or_code_differ"):
                bindings.preflight(
                    f.context.config,
                    {
                        bindings.VARIABLE: json.dumps(f.binding),
                        "PIPELINE_AGGREGATE_SOURCE": json.dumps(source_pin),
                    },
                    f.http,
                    require_write_retirement=True,
                )
        self.assertEqual(sum(r["method"] == "tools/call" for r in f.requests), 2)


class ConsumedGithubCutoverTests(unittest.TestCase):
    def github_scenario(self, *, another_root=False):
        fixture = ConsumedJiraCutoverTests()
        self.addCleanup(fixture.doCleanups)

        def github_effects(owner, journal, root, context):
            native, broker = owner.native_broker, owner.broker
            operations = [
                (
                    "commit",
                    {
                        "branch": {
                            "repositoryNameWithOwner": "org/repo",
                            "branchName": "collegium/" + root,
                        },
                        "expectedHeadOid": "a" * 40,
                        "message": {"headline": "Service", "body": "service-marker"},
                        "fileChanges": {
                            "additions": [
                                {"path": "tests/service.py", "contents": "dmFsdWUgPSAxCg=="}
                            ],
                            "deletions": [],
                        },
                    },
                    {
                        "head": "b" * 40,
                        "parent": "a" * 40,
                        "changes_digest": digest({"tests/service.py": "value = 1\n"}),
                    },
                ),
                (
                    "pr",
                    {
                        "head": "collegium/" + root,
                        "base": "main",
                        "title": "Service",
                        "body": "service-marker",
                    },
                    {
                        "number": 1,
                        "node_id": "PR_service",
                        "url": "https://github.com/org/repo/pull/1",
                    },
                ),
            ]
            for kind, payload, expected in operations:
                for _ in range(24):
                    try:
                        result = broker.action(
                            root,
                            kind,
                            kind,
                            payload,
                            lambda expected=expected, kind=kind, payload=payload: (
                                expected
                                if native.visible
                                and mutation_request(context.config["repository"], kind, payload)
                                in native.requests.values()
                                else None
                            ),
                        )
                        self.assertEqual(result, expected)
                        break
                    except AdmissionHeld:
                        continue
                else:
                    self.fail("Original GitHub action stayed held: " + kind)
            self.assertEqual(native.mutations, 2)
            if another_root:
                owner.second_root = journal.admit(
                    Task(
                        "text",
                        "second-migration-root",
                        "org/repo",
                        "Next source root",
                        "Service metadata root",
                    ),
                    journal.get(root)["config_digest"],
                )
            return operations

        f = fixture.scenario(outcome="external", before_stop=github_effects)
        claims = [
            tuple(row)
            for row in f.journal.connection.execute(
                "SELECT * FROM aggregate_permit_consumptions ORDER BY kind,identity"
            )
        ]
        fixture.cutover(f)
        return f, claims

    def test_consumed_commit_and_pr_cold_replay_reuses_original_helper_receipts(self):
        f, claims = self.github_scenario()
        observer = PRBroker(
            f.context.config,
            f.journal,
            ObservationGithub(NativeGithubApp(f.context.config, f.http, f.journal, f.root)),
            observation_only=True,
        )
        before = tuple(f.journal.connection.iterdump())
        submissions = f.sdk_owner.native_broker.submissions
        for _ in range(2):
            for kind, payload, expected in f.extra:
                self.assertEqual(
                    observer.action(
                        f.root, kind, kind, payload, lambda expected=expected: expected
                    ),
                    expected,
                )
        self.assertEqual(f.sdk_owner.native_broker.mutations, 2)
        self.assertEqual(f.sdk_owner.native_broker.submissions, submissions)
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.assertEqual(
            [
                tuple(row)
                for row in f.journal.connection.execute(
                    "SELECT * FROM aggregate_permit_consumptions ORDER BY kind,identity"
                )
            ],
            claims,
        )

    def test_normal_handoff_reobserves_completed_commit_and_pr_without_helper_posts(self):
        f, claims = self.github_scenario()
        writer = ConsumedWorkerCutoverTests.recovery_start(self, f)
        count = f.sdk_owner.native_broker.submissions
        result = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertEqual(len(result["observations"]["broker"]), 2)
        self.assertEqual([o["key"] for o in result["observations"]["broker"]], ["commit", "pr"])
        self.assertEqual(f.sdk_owner.native_broker.submissions, count)
        self.assertEqual(f.sdk_owner.native_broker.mutations, 2)
        checkpoint = f.checkpoints.head()
        repeated = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertTrue(repeated["duplicate"])
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertEqual(f.sdk_owner.native_broker.submissions, count)
        journal = Journal(f.state / "journal.sqlite3")
        self.addCleanup(journal.close)
        self.assertEqual(
            [
                tuple(row)
                for row in journal.connection.execute(
                    "SELECT * FROM aggregate_permit_consumptions ORDER BY kind,identity"
                )
            ],
            claims,
        )


class ConsumedWorkerCutoverTests(unittest.TestCase):
    def worker_scenario(
        self,
        *,
        lost=False,
        continuation=False,
        unstarted=False,
        omit_defaults=False,
        before_prompt=False,
        before_prompt_attempt=False,
        epic=False,
    ):
        before_prompt = before_prompt or before_prompt_attempt
        fixture = ConsumedJiraCutoverTests()
        self.addCleanup(fixture.doCleanups)
        selection = select_model("planner")
        agent = {
            "id": "agent_service",
            "model": "openai/" + selection.model,
            "project_id": "prj_" + "e" * 32,
            "runtime": "aranarium-aws",
            "config": {"effort": selection.effort},
        }
        binding = WorkerBinding(
            agent["id"],
            agent["project_id"],
            agent["runtime"],
            "env_service",
            agent["model"],
            selection,
            agent_digest(agent),
        )

        def worker_effect(owner, journal, root, context):
            posts, native, prompt_keys = [], {}, []
            previous = context.http.request.side_effect

            def http(method, path, payload=None, **kwargs):
                if method == "GET" and path == "/api/agents/" + agent["id"]:
                    return copy.deepcopy(agent), {}
                if (
                    method == "GET"
                    and path == "/session?project_id=" + agent["project_id"] + "&foreign=none"
                ):
                    return ([copy.deepcopy(native["/session/ses_existing"])] if native else []), {}
                if method == "GET" and path == "/api/agents/" + agent["id"] + "/runs?limit=100":
                    return {
                        "runs": [
                            copy.deepcopy(value)
                            for key, value in reversed(list(native.items()))
                            if key.startswith("/session/ses_existing/turns/")
                        ]
                    }, {}
                if method == "GET" and path in native:
                    return copy.deepcopy(native[path]), {}
                if method == "POST" and path == "/session":
                    posts.append((path, copy.deepcopy(payload)))
                    self.assertFalse(native)
                    sid = "ses_existing"
                    native["/session/" + sid] = {
                        **payload,
                        "id": sid,
                        "project_id": agent["project_id"],
                    }
                    native["/session/" + sid + "/runtime_events/list"] = {
                        "has_more": False,
                        "data": [],
                    }
                    return {"id": sid}, {}
                if method == "POST" and path == "/session/ses_existing/prompt_async":
                    posts.append((path, copy.deepcopy(payload)))
                    prompt_keys.append((kwargs.get("headers") or {}).get("Idempotency-Key"))
                    continued = "/session/ses_existing/turns/turn_existing" in native
                    turn = "turn_continued" if continued else "turn_existing"
                    trace = "c" * 32 if continued else "a" * 32
                    previous_events = native.get(
                        "/session/ses_existing/runtime_events/list", {}
                    ).get("data", [])
                    native["/session/ses_existing/turns/" + turn] = {
                        "id": turn,
                        "session_id": "ses_existing",
                        "trace_id": trace,
                        "status": "running",
                    }
                    native["/session/ses_existing/runtime_events/list"] = {
                        "has_more": False,
                        "data": [
                            {
                                "type": "user.message",
                                "content": payload["parts"],
                                "traceparent": "00-" + trace + "-" + "b" * 16 + "-01",
                            }
                        ]
                        + previous_events,
                    }
                    if lost:
                        raise RemoteError("accepted prompt reply lost", unknown_outcome=True)
                    return {"turn_id": turn, "session_id": "ses_existing", "status": "running"}, {}
                return (
                    previous(method, path, payload, **kwargs)
                    if payload is not None
                    else previous(method, path, **kwargs)
                )

            context.http.request.side_effect = http
            self.enterContext(patch.object(worker_http, "JsonHttp", return_value=context.http))
            if epic:
                engine = Epics(context.config, journal, None, context.http, context.artifacts)
                parent = engine.load(root)["nodes"]["A"]["run_id"]
                plan = json.loads(
                    journal.connection.execute(
                        "SELECT document FROM aggregate_admission_roots WHERE root=?", (root,)
                    ).fetchone()[0]
                )
                context.flow.register_root(
                    parent, {**plan["reservation"], "root": parent}, plan["maxima"]
                )
            else:
                parent = root
            job = journal.admit(
                Task("text", parent + ":0:planning:0", "org/repo", "Worker", "Run service task"),
                journal.get(root)["config_digest"],
                purpose="delivery_worker",
            )
            pool = NativeJobs(context.config, journal, context.http, Artifacts(context.artifacts))
            route = pool_route.attach(pool, context.flow)
            args = {
                "binding": binding,
                "selection": selection,
                "prompt": "Service dispatch",
                "execution_enabled": True,
            }
            if unstarted or before_prompt:
                original_checkpoint = journal.before_effect

                def stop_before_session(operation):
                    if operation["kind"] == ("prompt" if before_prompt else "session_create"):
                        raise OSError("storage cut before session HTTP")
                    return original_checkpoint(operation)

                self.enterContext(patch.object(journal, "before_effect", stop_before_session))
            if before_prompt_attempt:
                before_attempt = journal.checkpoint

                def cut_before_attempt(operation):
                    if operation["kind"] == "prompt":
                        raise CheckpointError("controller stopped before recording prompt attempt")
                    return before_attempt(operation)

                self.enterContext(patch.object(journal, "checkpoint", cut_before_attempt))
            for _ in range(24):
                try:
                    result = route.dispatch(journal, job, journal.get(job)["version"], **args)
                except CheckpointError:
                    if not (unstarted or before_prompt):
                        raise
                    result = {
                        "session_id": "ses_existing" if before_prompt else None,
                        "turn_id": None,
                        **(
                            {"prompt_not_started": True} if before_prompt else {"not_started": True}
                        ),
                    }
                    break
                except PlatformRemoteError:
                    if not lost:
                        raise
                    result = {
                        "session_id": "ses_existing",
                        "turn_id": "turn_existing",
                        "intent": journal.get(job)["pending_intent"],
                    }
                    break
                if "turn_id" in result:
                    self.assertFalse(lost)
                    break
            else:
                self.fail("Original worker did not launch")
            self.assertEqual(
                [p[0] for p in posts],
                []
                if unstarted
                else ["/session"]
                if before_prompt
                else ["/session", "/session/ses_existing/prompt_async"],
            )
            if lost:
                self.assertEqual(journal.get(job)["state"], "reconciling")
                self.assertFalse(any(e["kind"] == "launched" for e in journal.events(job)))
            if continuation:
                from scripts.aggregate import job_settlement

                self.enterContext(
                    patch.object(job_settlement, "JsonHttp", return_value=context.http)
                )
                original_job = job
                original = native["/session/ses_existing/turns/turn_existing"]
                original.update(status="completed", finished_at="2026-12-03T03:00:00Z")
                native["/session/ses_existing"].update(status="idle", latest_turn=original)
                native["/session/ses_existing/runtime_events/list"]["data"].extend(
                    [
                        {"type": "session.status_running", "execution_id": "exec_original"},
                        {
                            "type": "session.status_idle",
                            "execution_id": "exec_original",
                            "usage": {
                                "input_tokens": 8,
                                "output_tokens": 4,
                                "cache_read_input_tokens": 3,
                            },
                        },
                    ]
                )
                journal.record(job, "worker_completed", {"artifact_digest": "service-result"})
                for _ in range(16):
                    settled = context.flow.settle_ready(root)
                    if settled["state"] in {"ready", "idle"}:
                        break
                else:
                    self.fail("Original worker usage did not settle")
                job = journal.admit(
                    Task("text", root + ":1:implementing:0", "org/repo", "Next worker", "Continue"),
                    journal.get(root)["config_digest"],
                    purpose="delivery_worker",
                )
                args = {**args, "prompt": "Continue service task"}
                with patch.object(
                    journal, "record_launch", side_effect=OSError("launch record cut")
                ):
                    for _ in range(24):
                        try:
                            route.dispatch(journal, job, journal.get(job)["version"], **args)
                        except OSError:
                            break
                    else:
                        self.fail("Continued worker did not reach its direct receipt")
                self.assertEqual(len(posts), 3)
                self.assertEqual(journal.get(job)["state"], "reconciling")
                self.assertEqual(
                    sum(e["kind"] == "continuation_prompt_receipt" for e in journal.events(job)), 1
                )
                result = {
                    "session_id": "ses_existing",
                    "turn_id": "turn_continued",
                    "intent": journal.get(job)["pending_intent"],
                }
            else:
                original_job = None
            return SimpleNamespace(
                job=job,
                args=args,
                launch=result,
                posts=posts,
                native=native,
                prompt_keys=prompt_keys,
                original_job=original_job,
            )

        worker_profile = asdict(binding)
        if omit_defaults:
            worker_profile.pop("harness")
            worker_profile.pop("model_connection_id")
        f = fixture.scenario(
            outcome="external",
            before_stop=worker_effect,
            workers={"planner": worker_profile},
            reuse_worker_sessions=continuation,
            epic=epic,
        )
        has_claims = f.journal.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='aggregate_permit_consumptions'"
        ).fetchone()
        self.assertTrue(has_claims or unstarted)
        f.claims = (
            [
                tuple(row)
                for row in f.journal.connection.execute(
                    "SELECT * FROM aggregate_permit_consumptions ORDER BY kind,identity"
                )
            ]
            if has_claims
            else []
        )
        fixture.cutover(f)
        return f

    def unchanged_claims(self, f):
        self.assertEqual(
            [
                tuple(row)
                for row in f.journal.connection.execute(
                    "SELECT * FROM aggregate_permit_consumptions ORDER BY kind,identity"
                )
            ],
            f.claims,
        )
        self.assertEqual(len(f.extra.posts), 2)

    def test_confirmed_worker_with_omitted_optional_defaults_recovers_unchanged(self):
        f = self.worker_scenario(omit_defaults=True)
        before = tuple(f.journal.connection.iterdump())
        for _ in range(2):
            observed = aggregate_recovery._worker_observations(
                f.context.config, f.journal, f.http, f.profiles, []
            )
            self.assertEqual(
                [r for r in observed if r["job"] == f.extra.job],
                [{"job": f.extra.job, "session_id": "ses_existing", "turn_id": "turn_existing"}],
            )
            self.assertEqual(tuple(f.journal.connection.iterdump()), before)
            self.unchanged_claims(f)

    def test_created_session_before_prompt_can_finish_migrated_recovery(self):
        self.check_created_session_recovery()

    def test_warm_failed_prompt_checkpoint_retains_its_local_no_call_pair(self):
        self.check_created_session_recovery(resume_refusal=True)

    def test_cancel_created_session_without_prompt_finishes_without_dispatch(self):
        self.check_created_session_recovery(shutdown="cancel")

    def test_drain_created_session_without_prompt_finishes_without_dispatch(self):
        self.check_created_session_recovery(shutdown="drain")

    def check_created_session_recovery(
        self, *, resume_refusal=False, shutdown=None, shutdown_refusal=False, lost=False, epic=False
    ):
        f = self.worker_scenario(before_prompt=not lost, lost=lost, epic=epic)
        expected_posts = (
            ["/session", "/session/ses_existing/prompt_async"] if lost else ["/session"]
        )
        interrupts = []
        if lost:
            turn = f.extra.native["/session/ses_existing/turns/turn_existing"]
            history = f.extra.native["/session/ses_existing/runtime_events/list"]["data"]

            def finish():
                turn.update(status="cancelled", finished_at="2026-12-05T00:00:00Z")
                history.extend(
                    [
                        {"type": "session.status_running", "execution_id": "current"},
                        {
                            "type": "session.status_idle",
                            "execution_id": "current",
                            "usage": {"input_tokens": 8, "output_tokens": 4},
                        },
                    ]
                )

            request = f.http.request.side_effect

            def native_request(method, path, *args, **kwargs):
                if path == "/v1/sessions/ses_existing":
                    return {"status": "running", "turn_id": "turn_existing"}, {}
                if method == "POST" and path == "/session/ses_existing/interrupt":
                    interrupts.append(path)
                    finish()
                    return {}, {}
                return request(method, path, *args, **kwargs)

            f.http.request.side_effect = native_request
            if shutdown == "drain":
                finish()
        before = tuple(f.journal.connection.iterdump())
        for _ in range(2):
            observed = aggregate_recovery._worker_observations(
                f.context.config,
                f.journal,
                f.http,
                f.profiles,
                [],
            )
            aggregate_recovery._observations_settled({"workers": observed})
            self.assertEqual(
                observed,
                [
                    {
                        "job": f.extra.job,
                        "session_id": "ses_existing",
                        "turn_id": "turn_existing" if lost else None,
                        **({} if lost else {"prompt_not_started": True}),
                    }
                ],
            )
            self.assertEqual(tuple(f.journal.connection.iterdump()), before)
            self.assertEqual([row[0] for row in f.extra.posts], expected_posts)
        writer = self.recovery_start(f)
        for _ in range(2):
            result = aggregate_recovery.reconcile_if_migrated(
                f.context.config,
                f.state,
                f.http,
                f.checkpoints.key,
                f.checkpoints,
                f.checkpoints.get(),
                profiles=f.profiles,
                current_identity=writer,
            )
            self.assertEqual(result["mode"], "migration_ancestors_reconciled")
            self.assertEqual(result["observations"]["workers"], observed)
            self.assertEqual([row[0] for row in f.extra.posts], expected_posts)

        from scripts.aggregate import controller

        journal = Journal(f.state / "journal.sqlite3")
        self.addCleanup(journal.close)
        identity = {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")}
        journal.before_effect = WriteAhead(
            f.context.config,
            journal,
            f.state / "artifacts",
            f.checkpoints,
            identity,
            profiles=f.profiles,
        ).save
        source_pin = {
            "schema_version": "aggregate-source-pin/v1",
            "policy_digest": f.binding["policy_digest"],
            **{k: f.native_registry[k] for k in ("project_id", "automation_id", "approved_digest")},
        }
        current = controller.configure(
            f.context.config,
            journal,
            {
                bindings.VARIABLE: json.dumps(f.binding),
                controller.SOURCE_VARIABLE: json.dumps(source_pin),
            },
            f.http,
            identity,
            control_key=f.checkpoints.key,
            artifacts=f.state / "artifacts",
        )
        pool = NativeJobs(f.context.config, journal, f.http, Artifacts(f.state / "artifacts"))
        route = current.initialize(pool)
        intent = journal.get(f.extra.job)["pending_intent"]
        if shutdown:
            from collegium_pipeline.shutdown import run as stop

            engine = (
                Epics(f.context.config, journal, None, f.http, f.state / "artifacts")
                if epic
                else None
            )
            if shutdown_refusal:
                from collegium_pipeline.shutdown import snapshot

                checkpoint_hook = journal.before_effect

                def cut_final(operation):
                    if snapshot(journal, f.root) is not None:
                        if shutdown_refusal == "during":
                            raise ProcessLoss()
                        raise OSError("final shutdown checkpoint not published")
                    return checkpoint_hook(operation)

                from contextlib import contextmanager

                class ProcessLoss(BaseException):
                    pass

                original_checkpoint = journal.checkpoint
                original_transaction = journal.transaction

                def cut_before(operation):
                    if snapshot(journal, f.root) is not None:
                        raise ProcessLoss()
                    return original_checkpoint(operation)

                @contextmanager
                def cut_worker_commit():
                    with original_transaction():
                        yield
                    if not journal.connection.in_transaction and any(
                        e["kind"] == "worker_drained" for e in journal.events(f.extra.job)
                    ):
                        raise ProcessLoss()

                attribute = (
                    "checkpoint"
                    if shutdown_refusal == "before"
                    else "transaction"
                    if shutdown_refusal == "worker"
                    else "before_effect"
                )
                replacement = (
                    cut_before
                    if shutdown_refusal == "before"
                    else cut_worker_commit
                    if shutdown_refusal == "worker"
                    else cut_final
                )
                with patch.object(journal, attribute, replacement):
                    with self.assertRaises(
                        ProcessLoss if isinstance(shutdown_refusal, str) else CheckpointError
                    ):
                        stop(
                            journal,
                            f.context.config,
                            f.http,
                            f.state / "artifacts",
                            f.root,
                            shutdown,
                            profiles=f.profiles,
                            engine=engine,
                        )
                before = tuple(journal.connection.iterdump())
                checkpoint, value = f.checkpoints.get()
                self.assertEqual(value["operation"], {"kind": "tick", "run_id": f.root})
                for _ in range(2):
                    custody = aggregate_recovery.checked_snapshot(
                        journal,
                        f.http,
                        f.context.config,
                        checkpoint,
                        value,
                        profiles=f.profiles,
                        control_key=f.checkpoints.key,
                        artifacts=f.state / "artifacts",
                    )
                    self.assertEqual(custody["pending_observations"], [])
                    self.assertEqual(tuple(journal.connection.iterdump()), before)
                    self.assertEqual([row[0] for row in f.extra.posts], expected_posts)
                forged = Journal(":memory:")
                try:
                    journal.connection.backup(forged.connection)
                    forged.connection.execute(
                        "UPDATE runs SET version=version+1 WHERE id=?", (f.extra.job,)
                    )
                    with self.assertRaises(PolicyError):
                        aggregate_recovery.checked_snapshot(
                            forged,
                            f.http,
                            f.context.config,
                            checkpoint,
                            value,
                            profiles=f.profiles,
                            control_key=f.checkpoints.key,
                            artifacts=f.state / "artifacts",
                        )
                finally:
                    forged.close()
            for _ in range(2):
                result = stop(
                    journal,
                    f.context.config,
                    f.http,
                    f.state / "artifacts",
                    f.root,
                    shutdown,
                    profiles=f.profiles,
                    engine=engine,
                )
                self.assertEqual(
                    result["state"], "cancelled" if shutdown == "cancel" else "drained"
                )
                self.assertEqual(result["pending_jobs"], [])
                self.assertTrue(result["claims_released"])
                self.assertEqual(result["discarded_tokens"], 12 if lost and not epic else 0)
                if epic and lost:
                    self.assertEqual(result["children"]["A"]["discarded_tokens"], 12)
                self.assertIsNone(journal.get(f.extra.job)["pending_intent"])
                self.assertEqual(
                    sum(e["kind"] == "worker_drained" for e in journal.events(f.extra.job)), 1
                )
                self.assertEqual([row[0] for row in f.extra.posts], expected_posts)
            self.assertEqual(len(interrupts), 1 if lost and shutdown == "cancel" else 0)
            return
        if resume_refusal:
            checkpoint_hook = journal.before_effect

            def stop_prompt(operation):
                if operation["kind"] == "prompt":
                    raise OSError("prompt checkpoint not published")
                return checkpoint_hook(operation)

            with patch.object(journal, "before_effect", side_effect=stop_prompt):
                with self.assertRaises(CheckpointError):
                    route.resume_dispatch(journal, f.extra.job, **f.extra.args)
            before = tuple(journal.connection.iterdump())
            checkpoint, value = f.checkpoints.get()
            for _ in range(2):
                custody = aggregate_recovery.checked_snapshot(
                    journal,
                    f.http,
                    f.context.config,
                    checkpoint,
                    value,
                    profiles=f.profiles,
                    control_key=f.checkpoints.key,
                    artifacts=f.state / "artifacts",
                )
                self.assertEqual(custody["pending_observations"], [])
                self.assertEqual(tuple(journal.connection.iterdump()), before)
                self.assertEqual([row[0] for row in f.extra.posts], expected_posts)
        launched = route.resume_dispatch(journal, f.extra.job, **f.extra.args)
        self.assertEqual(launched["session_id"], "ses_existing")
        self.assertEqual(launched["turn_id"], "turn_existing")
        self.assertEqual(f.extra.prompt_keys, [intent])
        for _ in range(2):
            repeated = route.resume_dispatch(journal, f.extra.job, **f.extra.args)
            self.assertEqual(repeated["session_id"], launched["session_id"])
            self.assertEqual(repeated["turn_id"], launched["turn_id"])
        self.assertEqual(
            [row[0] for row in f.extra.posts], ["/session", "/session/ses_existing/prompt_async"]
        )
        self.assertEqual(f.extra.prompt_keys, [intent])

    def test_running_worker_cold_resume_returns_original_session_and_turn(self):
        f = self.worker_scenario()
        before = tuple(f.journal.connection.iterdump())
        for _ in range(2):
            result = Collegium(f.http).resume_dispatch(f.journal, f.extra.job, **f.extra.args)
            self.assertEqual({key: result[key] for key in f.extra.launch}, f.extra.launch)
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.unchanged_claims(f)

    def test_timed_out_confirmed_worker_observes_original_turn_without_relaunch(self):
        f = self.worker_scenario()
        job = f.extra.job
        f.journal.record(job, "job_timeout", {})
        f.journal.unknown_launch(job, f.journal.get(job)["pending_intent"])
        before = tuple(f.journal.connection.iterdump())
        turn = f.extra.native["/session/ses_existing/turns/turn_existing"]
        for status in ("running", "failed"):
            turn["status"] = status
            if status == "failed":
                turn["finished_at"] = "2026-12-05T00:00:00Z"
            observed = aggregate_recovery._worker_observations(
                f.context.config, f.journal, f.http, f.profiles, []
            )
            known = [r for r in observed if r["job"] == job]
            self.assertEqual(
                known, [{"job": job, "session_id": "ses_existing", "turn_id": "turn_existing"}]
            )
            self.assertEqual(tuple(f.journal.connection.iterdump()), before)
            self.unchanged_claims(f)
        self.assertEqual(f.journal.get(job)["state"], "reconciling")

    def test_lost_prompt_reply_is_recovered_by_native_trace_after_cold_cutover(self):
        f = self.worker_scenario(lost=True)
        recovered = reconcile_workers(f.context.config, f.journal, f.http, run_ids=[f.extra.job])
        self.assertEqual(recovered, [{"session_id": "ses_existing", "turn_id": "turn_existing"}])
        before = tuple(f.journal.connection.iterdump())
        self.assertEqual(
            reconcile_workers(f.context.config, f.journal, f.http, run_ids=[f.extra.job]), []
        )
        resumed = Collegium(f.http).resume_dispatch(f.journal, f.extra.job, **f.extra.args)
        self.assertEqual({key: resumed[key] for key in f.extra.launch}, f.extra.launch)
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.unchanged_claims(f)

    def test_cancel_recovers_an_unpublished_final_shutdown_checkpoint(self):
        self.check_created_session_recovery(shutdown="cancel", shutdown_refusal=True)

    def test_drain_recovers_an_unpublished_final_shutdown_checkpoint(self):
        self.check_created_session_recovery(shutdown="drain", shutdown_refusal=True)

    def test_unattempted_prompt_keeps_shutdown_pending_until_shared_absence_is_provable(self):
        from collegium_pipeline.shutdown import run as stop
        from scripts.aggregate import settlements

        f = self.worker_scenario(before_prompt_attempt=True)
        intent = f.journal.get(f.extra.job)["pending_intent"]
        for _ in range(2):
            result = stop(
                f.journal,
                f.context.config,
                f.http,
                f.context.artifacts,
                f.root,
                "cancel",
                profiles=f.profiles,
            )
            self.assertEqual(result["state"], "cancelling")
            self.assertTrue(result["external_pending"])
            self.assertFalse(result["claims_released"])
            self.assertEqual(result["pending_jobs"], [f.extra.job])
            self.assertEqual(f.journal.get(f.extra.job)["pending_intent"], intent)
            self.assertFalse(
                any(e["kind"] == "worker_drained" for e in f.journal.events(f.extra.job))
            )
            barriers = [
                e
                for e in f.journal.events(f.extra.job)
                if e["kind"] in {"effect_attempt", "effect_not_started"}
                and e["data"].get("operation", {}).get("kind") == "prompt"
            ]
            self.assertEqual(barriers, [])
            before = f.journal.connection.execute("SELECT MAX(sequence)+1 FROM events").fetchone()[
                0
            ]
            with self.assertRaisesRegex(Denied, "positive_absence_missing"):
                settlements.absent_job(
                    f.journal.connection, {"arguments": {"job": f.extra.job}}, before
                )
            self.assertEqual([row[0] for row in f.extra.posts], ["/session"])

    def test_shutdown_resumes_after_process_loss_before_final_checkpoint(self):
        self.check_created_session_recovery(shutdown="cancel", shutdown_refusal="before")

    def test_shutdown_resumes_after_process_loss_during_final_checkpoint(self):
        self.check_created_session_recovery(shutdown="cancel", shutdown_refusal="during")

    def test_shutdown_resumes_after_process_loss_after_worker_commit(self):
        self.check_created_session_recovery(shutdown="cancel", shutdown_refusal="worker")

    def test_lost_turn_and_failed_shutdown_checkpoint_recover_together(self):
        self.check_created_session_recovery(shutdown="drain", shutdown_refusal=True, lost=True)

    def test_epic_child_interrupt_and_failed_final_checkpoint_recover_together(self):
        self.check_created_session_recovery(
            shutdown="cancel", shutdown_refusal=True, lost=True, epic=True
        )

    def test_worker_recovery_uses_the_installed_historical_binding(self):
        f = self.worker_scenario(lost=True)
        current = copy.deepcopy(f.context.config)
        for binding in current["workers"].values():
            binding["agent_id"] = "agent_current_other"
        recovered = reconcile_workers(
            current, f.journal, f.http, run_ids=[f.extra.job], profiles=f.profiles
        )
        self.assertEqual(recovered, [{"session_id": "ses_existing", "turn_id": "turn_existing"}])
        self.assertEqual(len(f.extra.posts), 2)

    def test_worker_recovery_requires_explicit_complete_object_history(self):
        f = self.worker_scenario(before_prompt=True)
        before = tuple(f.journal.connection.iterdump())
        for history in (
            {"data": []},
            {"has_more": False, "data": {}},
            {"has_more": False, "data": ""},
            {"has_more": False, "data": [None]},
        ):
            with self.subTest(history=history):
                f.extra.native["/session/ses_existing/runtime_events/list"] = history
                with self.assertRaisesRegex(PolicyError, "incomplete"):
                    reconcile_workers(f.context.config, f.journal, f.http, run_ids=[f.extra.job])
                self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.assertEqual(len(f.extra.posts), 1)

    def test_shutdown_recovers_lost_original_turn_before_interrupt_and_drain(self):
        from collegium_pipeline.shutdown import run as stop

        for mode in ("cancel", "drain"):
            with self.subTest(mode=mode):
                f = self.worker_scenario(lost=True)
                turn = f.extra.native["/session/ses_existing/turns/turn_existing"]
                history = f.extra.native["/session/ses_existing/runtime_events/list"]["data"]
                interrupts = []

                def terminal(turn=turn, history=history):
                    turn.update(status="cancelled", finished_at="2026-12-05T00:00:00Z")
                    history.extend(
                        [
                            {"type": "session.status_running", "execution_id": "exec_original"},
                            {
                                "type": "session.status_idle",
                                "execution_id": "exec_original",
                                "usage": {"input_tokens": 8, "output_tokens": 4},
                            },
                        ]
                    )

                previous = f.http.request.side_effect

                def request(
                    method,
                    path,
                    *args,
                    _interrupts=interrupts,
                    _terminal=terminal,
                    _previous=previous,
                    **kwargs,
                ):
                    if path == "/v1/sessions/ses_existing":
                        return {"status": "running", "turn_id": "turn_existing"}, {}
                    if method == "POST" and path == "/session/ses_existing/interrupt":
                        _interrupts.append(path)
                        _terminal()
                        return {}, {}
                    return _previous(method, path, *args, **kwargs)

                f.http.request.side_effect = request
                if mode == "drain":
                    terminal()
                first = stop(
                    f.journal,
                    f.context.config,
                    f.http,
                    f.context.artifacts,
                    f.root,
                    mode,
                    profiles=f.profiles,
                )
                self.assertEqual(first["state"], "cancelled" if mode == "cancel" else "drained")
                self.assertEqual(first["discarded_tokens"], 12)
                self.assertEqual(
                    stop(
                        f.journal,
                        f.context.config,
                        f.http,
                        f.context.artifacts,
                        f.root,
                        mode,
                        profiles=f.profiles,
                    ),
                    first,
                )
                self.assertEqual(len(interrupts), 1 if mode == "cancel" else 0)
                self.assertEqual(len(f.extra.posts), 2)
                self.assertEqual(
                    sum(e["kind"] == "launched" for e in f.journal.events(f.extra.job)), 1
                )
                self.assertEqual(
                    sum(e["kind"] == "worker_drained" for e in f.journal.events(f.extra.job)), 1
                )

    def test_bad_receipts_cannot_publish_a_recovered_launch(self):
        f = self.worker_scenario(lost=True)
        history = f.extra.native["/session/ses_existing/runtime_events/list"]["data"]
        message = copy.deepcopy(history[0])
        turn = f.extra.native["/session/ses_existing/turns/turn_existing"]
        before = tuple(f.journal.connection.iterdump())
        for field in ("content", "traceparent", "turn_id"):
            with self.subTest(field=field):
                history[0] = {**message, field: None} if field != "turn_id" else message
                turn["id"] = "turn_foreign" if field == "turn_id" else "turn_existing"
                with self.assertRaises(PolicyError):
                    reconcile_workers(f.context.config, f.journal, f.http, run_ids=[f.extra.job])
                self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        history[0], turn["id"] = message, "turn_existing"
        self.assertEqual(
            reconcile_workers(f.context.config, f.journal, f.http, run_ids=[f.extra.job])[0][
                "turn_id"
            ],
            "turn_existing",
        )
        self.assertEqual(len(f.extra.posts), 2)

    def test_shutdown_waits_for_usage_from_its_own_turn(self):
        f = self.worker_scenario(lost=True)
        turn = f.extra.native["/session/ses_existing/turns/turn_existing"]
        turn.update(status="cancelled", finished_at="2026-12-05T00:00:00Z")
        history = f.extra.native["/session/ses_existing/runtime_events/list"]["data"]
        history[:0] = [
            {"type": "session.status_running", "execution_id": "previous"},
            {
                "type": "session.status_idle",
                "execution_id": "previous",
                "usage": {"input_tokens": 30, "output_tokens": 40},
            },
        ]
        pool = NativeJobs(f.context.config, f.journal, f.http, Artifacts(f.context.artifacts))
        first = pool.drain(f.root, profiles=f.profiles)
        self.assertEqual(first["pending"], [f.extra.job])
        self.assertEqual(first["tokens"], 0)
        self.assertIsNotNone(f.journal.get(f.extra.job)["pending_intent"])
        history.extend(
            [
                {"type": "session.status_running", "execution_id": "current"},
                {
                    "type": "session.status_idle",
                    "execution_id": "current",
                    "usage": {"input_tokens": 4, "output_tokens": 2},
                },
            ]
        )
        result = pool.drain(f.root, profiles=f.profiles)
        self.assertEqual(result["pending"], [])
        self.assertEqual(result["tokens"], 6)
        self.assertEqual(pool.drain(f.root, profiles=f.profiles)["tokens"], 6)
        self.assertEqual(len(f.extra.posts), 2)

    def recovery_start(self, f, digit="c"):
        old = f.source_runs[f.writer["run_id"]]
        old["status"] = "succeeded"
        old["attempts"][0].update(status="succeeded", ended_at=120)
        writer = {
            "automation_id": f.writer["automation_id"],
            "run_id": "run_" + digit * 32,
            "attempt_id": "att_" + digit * 32,
        }
        run = copy.deepcopy(old)
        run.update(
            id=writer["run_id"],
            status="running",
            attempts=[{"id": writer["attempt_id"], "n": 1, "status": "running"}],
        )
        run["item"]["event"]["data"] = {"action": "reconcile"}
        f.source_row["running_run_id"] = writer["run_id"]
        f.source_runs[writer["run_id"]] = run
        f.journal.close()
        return writer

    def test_lost_worker_reply_completes_normal_ancestor_reconciliation(self):
        f = self.worker_scenario(lost=True)
        writer = self.recovery_start(f)
        result = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertEqual(result["mode"], "migration_ancestors_reconciled")
        self.assertEqual(result["external_mutations"], 0)
        self.assertEqual(
            result["observations"]["workers"],
            [{"job": f.extra.job, "session_id": "ses_existing", "turn_id": "turn_existing"}],
        )
        f.journal = Journal(f.state / "journal.sqlite3")
        self.addCleanup(f.journal.close)
        resumed = Collegium(f.http).resume_dispatch(f.journal, f.extra.job, **f.extra.args)
        self.assertEqual(resumed["turn_id"], "turn_existing")
        self.unchanged_claims(f)
        checkpoint = f.checkpoints.head()
        f.journal.close()
        repeated = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertTrue(repeated["duplicate"])
        self.assertEqual(f.checkpoints.head(), checkpoint)
        receipts = {p.name: p.read_bytes() for p in (f.state / "reconciled").glob("*.json")}
        self.assertEqual(len(receipts), 2)
        f.extra.native["/session/ses_existing/turns/turn_existing"]["trace_id"] = "c" * 32
        with self.assertRaisesRegex(PolicyError, "prompt trace differs"):
            aggregate_recovery.reconcile_if_migrated(
                f.context.config,
                f.state,
                f.http,
                f.checkpoints.key,
                f.checkpoints,
                f.checkpoints.get(),
                profiles=f.profiles,
                current_identity=writer,
            )
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertEqual(
            {p.name: p.read_bytes() for p in (f.state / "reconciled").glob("*.json")}, receipts
        )

    def test_interrupted_observation_is_rechecked_and_checkpointed_without_replaying_prompt(self):
        class Disconnect(RuntimeError):
            pass

        f = self.worker_scenario(lost=True)
        first = self.recovery_start(f)
        # A normal status checkpoint may belong to a child rather than the
        # migration root. Recovery's failed tick must keep its own identity.
        status = Journal(f.state / "journal.sqlite3")
        try:
            status.before_effect = WriteAhead(
                f.context.config,
                status,
                f.state / "artifacts",
                f.checkpoints,
                first,
                profiles=f.profiles,
            ).save
            status.checkpoint({"kind": "tick", "run_id": f.extra.job})
        finally:
            status.close()
        checkpoint = f.checkpoints.head()
        with patch.object(WriteAhead, "save", side_effect=Disconnect("checkpoint cut")):
            with self.assertRaisesRegex(PolicyError, "checkpoint cut"):
                aggregate_recovery.reconcile_if_migrated(
                    f.context.config,
                    f.state,
                    f.http,
                    f.checkpoints.key,
                    f.checkpoints,
                    f.checkpoints.get(),
                    profiles=f.profiles,
                    current_identity=first,
                )
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertFalse((f.state / "reconciled").exists())
        f.journal = Journal(f.state / "journal.sqlite3")
        self.addCleanup(f.journal.close)
        before = f.journal.get(f.extra.job)
        self.assertEqual(sum(e["kind"] == "launched" for e in f.journal.events(f.extra.job)), 1)
        self.assertEqual(
            sum(e["kind"] == "migration_reconciliation_observed" for e in f.journal.events(f.root)),
            1,
        )
        interrupted = f.source_runs[first["run_id"]]
        interrupted["status"] = "failed"
        interrupted["attempts"][0].update(status="failed", ended_at=130)
        writer = self.recovery_start(f, "b")
        result = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertIn(first["run_id"], result["ancestor_runs"])
        self.assertEqual(len(result["ancestor_runs"]), 3)
        self.assertNotEqual(f.checkpoints.head(), checkpoint)
        f.journal = Journal(f.state / "journal.sqlite3")
        self.addCleanup(f.journal.close)
        self.assertEqual(f.journal.get(f.extra.job), before)
        self.unchanged_claims(f)
        self.assertEqual(sum(e["kind"] == "launched" for e in f.journal.events(f.extra.job)), 1)
        checkpoint = f.checkpoints.head()
        f.journal.close()
        repeated = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertTrue(repeated["duplicate"])
        self.assertEqual(f.checkpoints.head(), checkpoint)


class MigrationObservationSafetyTests(unittest.TestCase):
    worker_scenario = ConsumedWorkerCutoverTests.worker_scenario
    recovery_start = ConsumedWorkerCutoverTests.recovery_start
    unchanged_claims = ConsumedWorkerCutoverTests.unchanged_claims

    def test_lost_non_tick_checkpoint_ack_adopts_once_and_keeps_warm_native_custody(self):
        import base64

        import test_aggregate_broker_write as broker_fixture

        from collegium_pipeline.recovery import adopt_pending_head

        owner = broker_fixture.AggregateBrokerWriteTests()
        self.addCleanup(owner.doCleanups)
        f, journal, root, _, _, native, broker, context = owner.setup_broker()
        store = f.source_checkpoints
        state = f.source_folder / "state"
        profiles = {
            config_digest(f.source_config): f.source_config,
            config_digest(broker.config): broker.config,
        }
        put = store.put
        captured = {}

        def lost(value, parent):
            checkpoint = put(value, parent)
            if value["operation"]["kind"] == "broker" and not captured:
                captured["checkpoint"] = checkpoint
                raise PolicyError("fixture committed non-tick checkpoint acknowledgement lost")
            return checkpoint

        with patch.object(store, "put", side_effect=lost):
            for _ in range(32):
                try:
                    owner.action(broker, root, native)
                except AdmissionHeld:
                    continue
                except CheckpointError:
                    break
            else:
                self.fail("No broker checkpoint acknowledgement cut")
        self.assertTrue(captured)
        self.assertTrue((state / "checkpoint-pending.json").exists())
        downloaded = store.get()
        self.assertEqual(downloaded[0], captured["checkpoint"])
        record = journal.record

        def guard_adoption_record(run, kind, value):
            if kind == "checkpoint_ack_reconciled":
                self.assertTrue((state / "checkpoint-pending.json").exists())
                self.assertNotEqual(
                    json.loads((state / "checkpoint-head.json").read_text()), downloaded[0]
                )
            return record(run, kind, value)

        with patch.object(journal, "record", side_effect=guard_adoption_record):
            self.assertTrue(
                adopt_pending_head(
                    broker.config,
                    journal,
                    state / "artifacts",
                    store,
                    checkpoint_data=downloaded,
                    profiles=profiles,
                )
            )
        self.assertFalse((state / "checkpoint-pending.json").exists())
        before = tuple(journal.connection.iterdump())
        submissions = native.submissions
        data = base64.b64decode(downloaded[1]["journal"])
        actual = bindings._source_journal_custody(
            data, context.flow.client.policy, context.flow.client.binding["authority"]["project_id"]
        )
        tail = journal.connection.execute(
            "SELECT kind FROM events WHERE sequence>? ORDER BY sequence",
            (actual["events"]["last_sequence"],),
        ).fetchall()
        self.assertEqual(
            [r[0] for r in tail],
            ["effect_not_started", "broker_not_started", "checkpoint_ack_reconciled"],
        )
        self.assertEqual(native.mutations, 0)
        for _ in range(2):
            self.assertEqual(
                aggregate_recovery._memory_matches(journal, data, actual, *downloaded, []), []
            )
            self.assertFalse(
                adopt_pending_head(
                    broker.config,
                    journal,
                    state / "artifacts",
                    store,
                    checkpoint_data=downloaded,
                    profiles=profiles,
                )
            )
        for kind, change in (
            ("checkpoint_ack_reconciled", {"checkpoint": "f" * 64}),
            ("broker_not_started", {"descriptor_digest": "f" * 64}),
        ):
            with self.subTest(kind=kind):
                isolated = Journal(":memory:")
                self.addCleanup(isolated.close)
                journal.connection.backup(isolated.connection)
                marker = next(e for e in isolated.events(root) if e["kind"] == kind)
                isolated.connection.execute(
                    "UPDATE events SET data=? WHERE sequence=?",
                    (json.dumps({**marker["data"], **change}), marker["sequence"]),
                )
                with self.assertRaisesRegex(PolicyError, "local state differs"):
                    aggregate_recovery._memory_matches(isolated, data, actual, *downloaded, [])
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(native.submissions, submissions)
        self.assertEqual(native.mutations, 0)
        self.assertEqual(
            sum(e["kind"] == "checkpoint_ack_reconciled" for e in journal.events(root)), 1
        )

    def test_nonobject_historical_native_event_is_skipped_without_a_receipt(self):
        from unittest.mock import Mock

        journal = Journal(":memory:")
        self.addCleanup(journal.close)
        owner, current, other = "aut_" + "1" * 32, "run_" + "2" * 32, "run_" + "3" * 32
        http = Mock()
        http.request.side_effect = [
            ({"runs": [{"id": current}, {"id": other}]}, {}),
            ({"id": other, "automation_id": owner, "item": {"event": {"data": [{}]}}}, {}),
        ]
        before = tuple(journal.connection.iterdump())
        result = aggregate_recovery._controller_ancestors(
            journal,
            SimpleNamespace(writer={"automation_id": owner}),
            [{"document": {"approval": {"code_ref": "v3"}}}],
            http,
            {"run_id": current},
        )
        self.assertEqual(result, {})
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertTrue(all(c.args[0] == "GET" for c in http.request.call_args_list))

    def test_positive_unstarted_session_tail_can_finish_without_creating_a_worker(self):
        from collegium_pipeline import cloud_hooks

        f = self.worker_scenario(unstarted=True)
        writer = self.recovery_start(f)
        journal = Journal(f.state / "journal.sqlite3")
        try:
            observed = reconcile_workers(f.context.config, journal, f.http, run_ids=[f.extra.job])
            self.assertEqual(observed, [{"session_id": None, "turn_id": None, "not_started": True}])
        finally:
            journal.close()
        result = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertEqual(result["mode"], "migration_ancestors_reconciled")
        self.assertEqual(len(f.extra.posts), 0)
        self.assertEqual(result["observations"]["workers"], [{"job": f.extra.job, **observed[0]}])
        self.assertTrue(
            cloud_hooks.recovered_attempts_accounted(
                f.original_source_run, f.state, writer["automation_id"]
            )
        )
        checkpoint = f.checkpoints.head()
        repeated = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertTrue(repeated["duplicate"])
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertEqual(len(f.extra.posts), 0)

    def test_unresolved_native_prompt_cannot_finalize_a_cold_import(self):
        from collegium_pipeline import cloud_hooks
        from collegium_pipeline.recovery import validate_import_receipt

        f = self.worker_scenario(lost=True)
        writer = self.recovery_start(f)
        original_events = copy.deepcopy(
            f.extra.native["/session/ses_existing/runtime_events/list"]["data"]
        )
        f.extra.native["/session/ses_existing/runtime_events/list"]["data"] = []
        checkpoint = f.checkpoints.head()
        cold = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with self.assertRaisesRegex(PolicyError, "External reconciliation remains unresolved"):
            aggregate_recovery.reconcile_if_migrated(
                f.context.config,
                cold,
                f.http,
                f.checkpoints.key,
                f.checkpoints,
                f.checkpoints.get(),
                profiles=f.profiles,
                current_identity=writer,
            )
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertFalse((cold / "reconciled").exists())
        self.assertFalse(
            cloud_hooks.recovered_attempts_accounted(
                f.original_source_run, cold, writer["automation_id"]
            )
        )
        receipts = list((cold / "history-restored").glob("*.json"))
        self.assertEqual(len(receipts), 1)
        receipt = json.loads(receipts[0].read_text())
        self.assertIs(receipt["external_effects_reconciled"], False)
        journal = Journal(cold / "journal.sqlite3")
        self.addCleanup(journal.close)
        with self.assertRaisesRegex(PolicyError, "does not reconcile external effects"):
            validate_import_receipt(journal, receipt)
        self.assertEqual(len(f.extra.posts), 2)

        # A later read sees the exact original prompt/trace; it must finish the
        # same launch, even though the failed observation left a partial tail.
        journal.close()
        with self.assertRaisesRegex(PolicyError, "External reconciliation remains unresolved"):
            aggregate_recovery.reconcile_if_migrated(
                f.context.config,
                cold,
                f.http,
                f.checkpoints.key,
                f.checkpoints,
                f.checkpoints.get(),
                profiles=f.profiles,
                current_identity=writer,
            )
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertFalse((cold / "reconciled").exists())
        f.extra.native["/session/ses_existing/runtime_events/list"]["data"] = original_events
        result = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            cold,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertEqual(result["mode"], "migration_ancestors_reconciled")
        self.assertTrue(
            cloud_hooks.recovered_attempts_accounted(
                f.original_source_run, cold, writer["automation_id"]
            )
        )
        self.assertEqual(len(f.extra.posts), 2)

    def test_non_person_cold_recovery_cannot_import_or_create_receipts(self):
        f = self.worker_scenario(lost=True)
        writer = self.recovery_start(f)
        f.source_runs[writer["run_id"]]["started_by"] = {"kind": "automation"}
        checkpoint = f.checkpoints.head()
        cold = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with self.assertRaises(PolicyError):
            aggregate_recovery.reconcile_if_migrated(
                f.context.config,
                cold,
                f.http,
                f.checkpoints.key,
                f.checkpoints,
                f.checkpoints.get(),
                profiles=f.profiles,
                current_identity=writer,
            )
        self.assertFalse((cold / "journal.sqlite3").exists())
        self.assertFalse((cold / "reconciled").exists())
        self.assertFalse((cold / "history-restored").exists())
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertEqual(len(f.extra.posts), 2)

    def test_later_no_call_cannot_hide_an_earlier_uncertain_prompt(self):
        f = self.worker_scenario(lost=True)
        f.extra.native["/session/ses_existing/runtime_events/list"]["data"] = []
        operation = {
            "kind": "prompt",
            "run_id": f.extra.job,
            "intent": f.journal.get(f.extra.job)["pending_intent"],
        }
        with patch.object(
            f.journal, "before_effect", side_effect=OSError("later checkpoint refused")
        ):
            with self.assertRaises(CheckpointError):
                f.journal.checkpoint(operation)
        before = tuple(f.journal.connection.iterdump())
        observed = aggregate_recovery._worker_observations(
            f.context.config,
            f.journal,
            f.http,
            f.profiles,
            [],
        )
        with self.assertRaisesRegex(PolicyError, "External reconciliation remains unresolved"):
            aggregate_recovery._observations_settled({"workers": observed})
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.assertEqual(len(f.extra.posts), 2)

    def test_existing_unresolved_adapter_verdicts_block_ancestor_accounting(self):
        # These are the current continuation/projection/context recovery contracts,
        # which must not be interpreted as positive evidence by the finalizer.
        cases = [
            {
                "kind": "session_continue",
                "state": "reconciling",
                "reason": "original_response_not_checkpointed",
            },
            {"kind": "jira_projection", "status": "reconciling", "reconciliation_writes": 0},
            {"kind": "jira_projection", "status": "conflict", "reconciliation_writes": 0},
            {"kind": "epic_context", "observed": False, "complete": False},
            {"session_id": "ses_existing", "turn_id": None},
        ]
        for value in cases:
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                    PolicyError, "External reconciliation remains unresolved"
                ):
                    aggregate_recovery._observations_settled({"observations": [value]})


class RepeatedSourceCutoverTests(unittest.TestCase):
    github_scenario = ConsumedGithubCutoverTests.github_scenario
    recovery_start = ConsumedWorkerCutoverTests.recovery_start

    def next_upgrade(self, f):
        """Use actual capture/actor/store protocols for a second approved generation."""
        authority = f.sdk_owner.source_fixture
        source = copy.deepcopy(f.native_registry)
        captured = bindings.capture_source_upgrade(
            source, f.policy, f.binding["authority"]["project_id"], f.http
        )
        plan = bindings.capture_upgrade(
            f.binding, f.policy, f.binding["authority"]["project_id"], f.http
        )
        config = json.loads(f.authority_code["current"]["files"][native_execution.SETTINGS])
        f.source_code["current"] = {
            "version": 3,
            "files": {"source.py": "reviewed SDK successor generation three"},
        }
        successor = copy.deepcopy(source)
        successor.update(
            approved_digest=origin.binding_digest(f.source_row, f.source_code),
            source_upgrade=captured,
        )
        for name in ("write_abandonment_guard", "job_abandonment_guard"):
            if name in successor:
                successor[name]["approved_digest"] = successor["approved_digest"]
        config["sources"] = [successor]
        writer = {
            "project_id": f.binding["authority"]["project_id"],
            "automation_id": f.binding["authority"]["automation_id"],
            "run_id": "run_" + "1" * 32,
            "attempt_id": "att_" + "2" * 32,
        }
        event = {"action": "aggregate", "operation": "upgrade"}
        f.authority_row["running_run_id"] = writer["run_id"]
        f.authority_code["current"] = {
            "version": 5,
            "files": {
                native_execution.SETTINGS: json.dumps(config),
                native_execution.UPGRADE: json.dumps(plan),
            },
        }
        run = {
            "id": writer["run_id"],
            "automation_id": writer["automation_id"],
            "code_ref": "v5",
            "status": "running",
            "started_by": {"kind": "person", "id": "usr_" + "4" * 32},
            "attempts": [
                {
                    "id": writer["attempt_id"],
                    "n": 1,
                    "status": "running",
                    "state_base_version": authority.version,
                }
            ],
            "item": {"source": "manual", "event": {"type": "lap.automation.manual", "data": event}},
        }
        f.authority_runs[run["id"]] = run
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (directory / state_file.NAME).write_bytes(authority.blob)
        actor.upgrade_exchange(directory, config, writer, event, f.http, KEY, plan)
        authority.blob = (directory / state_file.NAME).read_bytes()
        authority.version += 1
        authority.versions.update(
            current=authority.version,
            versions=[
                {
                    "version": authority.version,
                    "committed_at": 200,
                    "written_by_attempt": writer["attempt_id"],
                    "is_current": True,
                }
            ],
        )
        run["status"] = "succeeded"
        run["attempts"][0].update(status="succeeded", ended_at=200)
        f.authority_row["running_run_id"] = None
        binding = copy.deepcopy(f.binding)
        binding["authority"]["approved_digest"] = origin.binding_digest(
            f.authority_row, f.authority_code
        )
        source_writer = {**f.writer, "run_id": "run_" + "9" * 32, "attempt_id": "att_" + "a" * 32}
        source_event = {
            "action": "deliver",
            "operation": "migrate-client",
            "root": f.sdk_owner.second_root,
        }
        f.source_row["running_run_id"] = source_writer["run_id"]
        f.source_runs[source_writer["run_id"]] = {
            "id": source_writer["run_id"],
            "automation_id": source_writer["automation_id"],
            "code_ref": "v3",
            "status": "running",
            "started_by": {"kind": "person", "id": "usr_" + "3" * 32},
            "attempts": [{"id": source_writer["attempt_id"], "n": 1, "status": "running"}],
            "item": {
                "source": "manual",
                "event": {"type": "lap.automation.manual", "data": source_event},
            },
        }
        return binding, source_writer, source_event

    def check_second_cutover(self, *, stale=False, warm=False):
        from collegium_pipeline import cloud_hooks
        from collegium_pipeline.recovery import restore_checkpoint, validate_import_receipt

        f, claims = self.github_scenario(another_root=True)
        stale_state = f.state
        original_migration = copy.deepcopy(f.writer)
        original_frame = json.loads(
            f.journal.connection.execute(
                "SELECT document FROM aggregate_client_binding_migrations"
            ).fetchone()[0]
        )
        first = self.recovery_start(f)
        aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=first,
        )
        old_receipts = {p.name: p.read_bytes() for p in (f.state / "reconciled").glob("*.json")}
        prior = f.source_runs[first["run_id"]]
        prior["status"] = "succeeded"
        prior["attempts"][0].update(status="succeeded", ended_at=160)
        f.source_row["running_run_id"] = None
        binding, writer, event = self.next_upgrade(f)
        cold = f.state if warm else Path(self.enterContext(tempfile.TemporaryDirectory()))
        if not warm:
            receipt = restore_checkpoint(
                f.context.config,
                cold,
                f.checkpoints,
                f.http,
                None,
                profiles=f.profiles,
                migration={
                    "binding": binding,
                    "policy": f.policy,
                    "authority_project": binding["authority"]["project_id"],
                    "writer": writer,
                    "event": event,
                },
            )
            self.assertIs(receipt["external_effects_reconciled"], False)
        f.journal = Journal(cold / "journal.sqlite3")
        self.addCleanup(f.journal.close)
        if warm:
            self.assertTrue(
                any(
                    e["kind"] == "migration_reconciliation_committed"
                    for e in f.journal.events(original_frame["root"])
                )
            )
        f.journal.before_effect = WriteAhead(
            f.context.config,
            f.journal,
            cold / "artifacts",
            f.checkpoints,
            {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")},
            profiles=f.profiles,
        ).save
        if warm:
            probe = Journal(":memory:")
            self.addCleanup(probe.close)
            f.journal.connection.backup(probe.connection)
            marker = next(
                e
                for e in probe.events(original_frame["root"])
                if e["kind"] == "migration_reconciliation_committed"
            )
            probe.connection.execute(
                "UPDATE events SET data=? WHERE sequence=?",
                (json.dumps({**marker["data"], "checkpoint": "f" * 64}), marker["sequence"]),
            )
            before = tuple(f.journal.connection.iterdump())
            with self.assertRaisesRegex(Denied, "client_migration_reconciliation_ack_differ"):
                bindings.migrate_client_binding(
                    probe,
                    binding,
                    f.policy,
                    binding["authority"]["project_id"],
                    writer,
                    event,
                    f.http,
                )
            self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        bindings.migrate_client_binding(
            f.journal,
            binding,
            f.policy,
            binding["authority"]["project_id"],
            writer,
            event,
            f.http,
        )
        self.assertEqual(
            f.journal.connection.execute(
                "SELECT COUNT(*) FROM aggregate_client_binding_migrations"
            ).fetchone()[0],
            2,
        )
        f.writer, f.binding, f.state = writer, binding, cold
        current = self.recovery_start(f, "b")
        if stale:
            f.state = cold = stale_state
        result = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            cold,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=current,
        )
        self.assertIn(f.original_source_run["id"], result["ancestor_runs"])
        self.assertIn(first["run_id"], result["ancestor_runs"])
        self.assertEqual(len(result["ancestor_runs"]), 4)
        old_receipt = json.loads(
            (cold / "reconciled" / (original_migration["run_id"] + ".json")).read_text()
        )
        self.assertEqual(old_receipt["root"], original_frame["root"])
        self.assertTrue(
            cloud_hooks.recovered_attempts_accounted(
                f.original_source_run, cold, current["automation_id"]
            )
        )
        journal = Journal(cold / "journal.sqlite3")
        self.addCleanup(journal.close)
        historical = [
            a
            for e in journal.events(f.sdk_owner.second_root)
            if e["kind"] == "migration_reconciliation_observed"
            for a in e["data"]["ancestors"]
            if a["run_id"] == original_migration["run_id"]
        ]
        self.assertEqual(len(historical), 1)
        for field in ("root", "migration_id", "capture_digest"):
            self.assertEqual(historical[0][field], original_frame[field])
        for p in (cold / "reconciled").glob("*.json"):
            proof = json.loads(p.read_text())
            if (stale or warm) and p.name in old_receipts:
                self.assertEqual(p.read_bytes(), old_receipts[p.name])
            else:
                self.assertEqual(proof["observation_root"], f.sdk_owner.second_root)
            validate_import_receipt(journal, proof)
        if stale:
            reader, _, _, frames = aggregate_recovery._reader(journal, f.http, f.context.config)
            marks = aggregate_recovery._historical_marks(
                journal,
                reader,
                frames,
                journal.connection.execute("SELECT MAX(sequence) FROM events").fetchone()[0],
            )
            invalid = Path(self.enterContext(tempfile.TemporaryDirectory()))
            (invalid / "reconciled").mkdir()
            name, raw = next(iter(old_receipts.items()))
            changed = {**json.loads(raw), "checkpoint": "f" * 64}
            (invalid / "reconciled" / name).write_text(json.dumps(changed))
            before = tuple(journal.connection.iterdump())
            with self.assertRaisesRegex(PolicyError, "no approved captured checkpoint"):
                aggregate_recovery._restore_receipt_commits(
                    journal, invalid, result["ancestor_runs"], marks
                )
            self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(
            [
                tuple(row)
                for row in journal.connection.execute(
                    "SELECT * FROM aggregate_permit_consumptions ORDER BY kind,identity"
                )
            ],
            claims,
        )
        self.assertEqual(f.sdk_owner.native_broker.mutations, 2)

    def test_second_cold_cutover_after_reconcile_keeps_ancestors_from_both_roots(self):
        self.check_second_cutover()

    def test_stale_local_state_recovers_from_a_committed_second_cutover(self):
        self.check_second_cutover(stale=True)

    def test_second_warm_cutover_preserves_reconciliation_ack_and_ancestor_receipts(self):
        self.check_second_cutover(warm=True)


class DerivedEpicCutoverTests(unittest.TestCase):
    recovery_start = ConsumedWorkerCutoverTests.recovery_start

    def scenario(self):
        import test_epic_templates

        from collegium_pipeline.epic_templates import Registry, Template

        declaration = test_epic_templates.EpicTemplateTests()
        declaration.setUp()
        self.addCleanup(declaration.doCleanups)

        def derived_graph(sdk_owner, journal, root, context):
            for _ in range(16):
                settled = context.flow._step(
                    root, "fixture-status", context.flow._command("status")
                )
                if settled["state"] == "ready":
                    break
            else:
                self.fail("Original status exchange did not settle")
            parent = {
                **context.config,
                "execution_enabled": False,
                "broker_enabled": False,
                "required_checks": ["test"],
                "candidate_export": True,
                "validation_commands": [["true"], ["true"], ["true"]],
            }
            definition = copy.deepcopy(declaration.definition)
            definition["delivery"]["repository"] = parent["repository"]
            definition["delivery"]["final_broker"] = parent["native_broker"]
            definition["delivery"]["required_check_apps"] = {
                check: "github-actions" for check in parent["required_checks"]
            }
            template = Template(parent, definition)
            profiles = Registry(
                {
                    config_digest(
                        sdk_owner.source_fixture.source_config
                    ): sdk_owner.source_fixture.source_config,
                    config_digest(context.config): context.config,
                    config_digest(parent): parent,
                },
                templates=[template],
            )
            graph = copy.deepcopy(declaration.fixture.graph)
            graph["epic"]["repository"] = parent["repository"]
            for node in graph["tickets"]:
                node["task"]["repository"] = parent["repository"]
                node["paths"] = ["tests/"]
            engines = []

            def engine(profile):
                result = Epics(
                    profile,
                    journal,
                    lambda _: declaration.f.Repo(),
                    context.http,
                    context.artifacts,
                )
                engines.append(result)
                return result

            _, result = template.admit(journal, graph, engine)
            return SimpleNamespace(
                root=result["run_id"],
                profiles=profiles,
                profile=engines[-1].config,
                native_event={
                    "action": "epic",
                    "operation": "resume",
                    "profile": "epic-template",
                    "run_id": result["run_id"],
                },
            )

        fixture = ConsumedJiraCutoverTests()
        self.addCleanup(fixture.doCleanups)
        return fixture, fixture.scenario(
            outcome="external", before_stop=derived_graph, derived=True
        )

    def test_history_custody_does_not_authorize_another_native_epic_root(self):
        from collegium_pipeline.recovery import restore_checkpoint

        fixture, f = self.scenario()
        fixture.cutover(f)
        writer = self.recovery_start(f)
        run = f.source_runs[writer["run_id"]]
        run["item"]["event"]["data"] = {
            "action": "epic",
            "operation": "resume",
            "profile": "epic-template",
            "run_id": "11111111-1111-4111-8111-111111111111",
        }
        self.assertNotEqual(run["item"]["event"]["data"]["run_id"], f.root)
        snapshot = Journal(f.state / "journal.sqlite3")
        try:
            snapshot.before_effect = WriteAhead(
                f.context.config,
                snapshot,
                f.state / "artifacts",
                f.checkpoints,
                writer,
                profiles=f.profiles,
            ).save
            snapshot.checkpoint({"kind": "tick", "run_id": f.root})
        finally:
            snapshot.close()
        run["status"] = "failed"
        run["attempts"][0].update(status="failed", ended_at=160)
        f.source_row["running_run_id"] = None
        cold = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with self.assertRaisesRegex(PolicyError, "bound to its native epic root"):
            restore_checkpoint(
                f.context.config,
                cold,
                f.checkpoints,
                f.http,
                None,
                profiles=f.profiles,
                source_history=f.context.config,
            )
        self.assertFalse((cold / "journal.sqlite3").exists())
        self.assertFalse((cold / "reconciled").exists())

    def check_cold_history_restore(self, *, selected=False, retry=False, automatic=None):
        fixture, f = self.scenario()
        fixture.cutover(f)
        origins = f.profiles.validate_journal(f.journal)
        writer = self.recovery_start(f)
        if selected:
            f.source_runs[writer["run_id"]]["item"]["event"]["data"] = {
                "action": "reconcile",
                "profile": selected if isinstance(selected, str) else "epic-template",
            }
        if automatic:
            # Native caller provenance for the automatic-recovery boundary, not a Jira/UI pilot.
            f.source_runs[writer["run_id"]]["item"]["event"]["data"] = (
                {"action": "ticket", "operation": "start-jira", "key": "PDF-1"}
                if automatic == "ticket"
                else {
                    "action": "epic",
                    "operation": "tick" if automatic == "epic-tick" else "resume",
                    "profile": "epic-template",
                    "run_id": f.root
                    if automatic == "epic-tick"
                    else "11111111-1111-4111-8111-111111111111",
                }
            )
        cold = Path(self.enterContext(tempfile.TemporaryDirectory()))
        result = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            cold,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertIn(f.original_source_run["id"], result["ancestor_runs"])
        restored = Journal(cold / "journal.sqlite3")
        self.addCleanup(restored.close)
        self.assertEqual(f.profiles.for_run(restored, f.root), f.extra.profile)
        self.assertEqual(f.profiles.validate_journal(restored), origins)
        self.assertEqual(f.sdk_owner.native_broker.mutations, 0)
        self.assertEqual(sum(r["method"] == "tools/call" for r in f.requests), 0)

        if selected or retry or automatic:
            prior = f.source_runs[writer["run_id"]]
            f.journal, f.state = restored, cold
            if retry:
                prior["attempts"][0].update(status="failed", reason="executor_lost", ended_at=180)
                prior["attempts"].append({"id": "att_" + "d" * 32, "n": 2, "status": "running"})
                current = {**writer, "attempt_id": "att_" + "d" * 32}
            else:
                prior["status"] = "succeeded"
                prior["attempts"][0].update(status="succeeded", ended_at=180)
                current = self.recovery_start(f, "d")
            next_state = Path(self.enterContext(tempfile.TemporaryDirectory()))
            recovered = aggregate_recovery.reconcile_if_migrated(
                f.context.config,
                next_state,
                f.http,
                f.checkpoints.key,
                f.checkpoints,
                f.checkpoints.get(),
                profiles=f.profiles,
                current_identity=current,
            )
            self.assertEqual(recovered["external_mutations"], 0)
            if retry:
                head = f.checkpoints.get()
                submissions = f.sdk_owner.native_broker.submissions
                repeated = aggregate_recovery.reconcile_if_migrated(
                    f.context.config,
                    next_state,
                    f.http,
                    f.checkpoints.key,
                    f.checkpoints,
                    head,
                    profiles=f.profiles,
                    current_identity=current,
                )
                self.assertTrue(repeated["duplicate"])
                self.assertEqual(f.checkpoints.get(), head)
                self.assertEqual(f.sdk_owner.native_broker.submissions, submissions)
            else:
                self.assertIn(writer["run_id"], recovered["ancestor_runs"])

    def test_working_reconcile_executor_retry_cold_restores_same_checkpoint(self):
        self.check_cold_history_restore(selected="working", retry=True)

    def test_epic_tick_executor_retry_cold_restores_same_checkpoint(self):
        self.check_cold_history_restore(automatic="epic-tick", retry=True)

    def test_executor_retry_cold_restores_its_committed_reconcile_checkpoint(self):
        self.check_cold_history_restore(selected=True, retry=True)

    def test_cold_history_restore_accepts_actual_migration_custody_for_derived_epic(self):
        self.check_cold_history_restore()

    def test_profile_selected_reconcile_checkpoint_supports_cold_restore(self):
        self.check_cold_history_restore(selected=True)

    def test_ticket_start_reconciliation_checkpoint_cold_restores_its_original_derived_root(self):
        self.check_cold_history_restore(automatic="ticket")

    def test_other_epic_reconciliation_checkpoint_cold_restores_its_original_derived_root(self):
        self.check_cold_history_restore(automatic="epic")

    def test_second_cold_migration_imports_derived_metadata_checkpoint(self):
        from collegium_pipeline.recovery import restore_checkpoint

        fixture, f = self.scenario()
        fixture.cutover(f)
        origins = f.profiles.validate_journal(f.journal)
        prior = f.source_runs[f.writer["run_id"]]
        prior["status"] = "succeeded"
        prior["attempts"][0].update(status="succeeded", ended_at=160)
        f.source_row["running_run_id"] = None
        f.sdk_owner.second_root = f.root
        binding, writer, event = RepeatedSourceCutoverTests.next_upgrade(self, f)
        cold = Path(self.enterContext(tempfile.TemporaryDirectory()))
        arguments = {
            "binding": binding,
            "policy": f.policy,
            "authority_project": binding["authority"]["project_id"],
            "writer": writer,
            "event": event,
        }
        receipt = restore_checkpoint(
            f.context.config,
            cold,
            f.checkpoints,
            f.http,
            None,
            profiles=f.profiles,
            migration=arguments,
        )
        self.assertIs(receipt["external_effects_reconciled"], False)
        repeated = restore_checkpoint(
            f.context.config,
            cold,
            f.checkpoints,
            f.http,
            None,
            profiles=f.profiles,
            migration=arguments,
        )
        self.assertIs(repeated["already_imported"], True)
        restored = Journal(cold / "journal.sqlite3")
        self.addCleanup(restored.close)
        self.assertEqual(f.profiles.for_run(restored, f.root), f.extra.profile)
        self.assertEqual(f.profiles.validate_journal(restored), origins)
        self.assertEqual(f.sdk_owner.native_broker.mutations, 0)
        self.assertEqual(sum(r["method"] == "tools/call" for r in f.requests), 0)


class PendingBrokerRecoveryTests(unittest.TestCase):
    recovery_start = ConsumedWorkerCutoverTests.recovery_start

    def scenario(self):
        fixture = ConsumedJiraCutoverTests()
        self.addCleanup(fixture.doCleanups)

        def pending_branch(owner, journal, root, context):
            native = owner.native_broker
            payload = {"ref": "refs/heads/collegium/" + root, "sha": "a" * 40}

            def observe():
                request = mutation_request(context.config["repository"], "branch", payload)
                if request in native.requests.values():
                    raise PlatformRemoteError("original branch readback interrupted")
                return None

            for _ in range(24):
                try:
                    owner.broker.action(root, "branch", "branch", payload, observe)
                except AdmissionHeld:
                    continue
                except PlatformRemoteError:
                    break
            else:
                self.fail("Original branch mutation did not reach readback")
            self.assertEqual(native.mutations, 1)
            self.assertFalse(any(e["kind"] == "broker_done" for e in journal.events(root)))

        f = fixture.scenario(outcome="external", before_stop=pending_branch)
        claims = [
            tuple(row)
            for row in f.journal.connection.execute(
                "SELECT * FROM aggregate_permit_consumptions ORDER BY kind,identity"
            )
        ]
        fixture.cutover(f)
        return f, claims

    def recover(self, f, writer):
        return aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )

    def assert_repeated(self, f, writer, claims):
        checkpoint = f.checkpoints.head()
        repeated = self.recover(f, writer)
        self.assertTrue(repeated["duplicate"])
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertEqual(len(repeated["observations"]["broker"]), 1)
        journal = Journal(f.state / "journal.sqlite3")
        self.addCleanup(journal.close)
        self.assertEqual(sum(e["kind"] == "broker_done" for e in journal.events(f.root)), 1)
        self.assertEqual(
            [
                tuple(row)
                for row in journal.connection.execute(
                    "SELECT * FROM aggregate_permit_consumptions ORDER BY kind,identity"
                )
            ],
            claims,
        )
        self.assertEqual(f.sdk_owner.native_broker.mutations, 1)

    def test_newly_completed_branch_has_stable_observation_on_repeat(self):
        f, claims = self.scenario()
        writer = self.recovery_start(f)
        result = self.recover(f, writer)
        self.assertEqual(len(result["observations"]["broker"]), 1)
        self.assert_repeated(f, writer, claims)

    def test_interrupted_branch_recovery_reuses_verified_done_tail(self):
        f, claims = self.scenario()
        first = self.recovery_start(f)
        checkpoint = f.checkpoints.head()
        with patch.object(WriteAhead, "save", side_effect=RuntimeError("checkpoint cut")):
            with self.assertRaisesRegex(PolicyError, "checkpoint cut"):
                self.recover(f, first)
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertFalse((f.state / "reconciled").exists())
        f.journal = Journal(f.state / "journal.sqlite3")
        self.addCleanup(f.journal.close)
        interrupted = f.source_runs[first["run_id"]]
        interrupted["status"] = "failed"
        interrupted["attempts"][0].update(status="failed", ended_at=130)
        writer = self.recovery_start(f, "b")
        self.recover(f, writer)
        self.assert_repeated(f, writer, claims)


class ContinuedWorkerRecoveryTests(unittest.TestCase):
    worker_scenario = ConsumedWorkerCutoverTests.worker_scenario
    recovery_start = ConsumedWorkerCutoverTests.recovery_start

    def recover(self, f, writer):
        return aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )

    def test_partial_continuation_observation_keeps_transport_and_profiles(self):
        f = self.worker_scenario(continuation=True)
        with patch.object(f.journal, "record_launch", side_effect=OSError("launch record cut")):
            with self.assertRaisesRegex(OSError, "launch record cut"):
                reconcile_workers(
                    f.context.config, f.journal, f.http, run_ids=[f.extra.job], profiles=f.profiles
                )
        self.assertTrue(
            any(e["kind"] == "launch_reconciled" for e in f.journal.events(f.extra.job))
        )
        before = tuple(f.journal.connection.iterdump())
        for _ in range(2):
            with patch(
                "collegium_pipeline.recovery.reconcile_workers", wraps=reconcile_workers
            ) as call:
                observed = aggregate_recovery._worker_observations(
                    f.context.config, f.journal, f.http, f.profiles, []
                )
            self.assertIs(call.call_args.kwargs["profiles"], f.profiles)
            continued = [r for r in observed if r["job"] == f.extra.job]
            self.assertEqual(len(continued), 1)
            self.assertEqual(continued[0]["session_id"], "ses_existing")
            self.assertEqual(continued[0]["turn_id"], "turn_continued")
            self.assertEqual(tuple(f.journal.connection.iterdump()), before)
            self.assertEqual(len(f.extra.posts), 3)

    def test_interrupted_continuation_recovery_reuses_original_receipt_session_and_turn(self):
        f = self.worker_scenario(continuation=True)
        first = self.recovery_start(f)
        checkpoint = f.checkpoints.head()
        with patch.object(WriteAhead, "save", side_effect=RuntimeError("checkpoint cut")):
            with self.assertRaisesRegex(PolicyError, "checkpoint cut"):
                self.recover(f, first)
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertFalse((f.state / "reconciled").exists())
        f.journal = Journal(f.state / "journal.sqlite3")
        self.addCleanup(f.journal.close)
        interrupted = f.source_runs[first["run_id"]]
        interrupted["status"] = "failed"
        interrupted["attempts"][0].update(status="failed", ended_at=130)
        writer = self.recovery_start(f, "b")
        result = self.recover(f, writer)
        self.assertEqual(len(result["observations"]["workers"]), 2)
        checkpoint = f.checkpoints.head()
        self.assertTrue(self.recover(f, writer)["duplicate"])
        self.assertEqual(f.checkpoints.head(), checkpoint)
        restored = Journal(f.state / "journal.sqlite3")
        self.addCleanup(restored.close)
        resumed = Collegium(f.http).resume_dispatch(restored, f.extra.job, **f.extra.args)
        self.assertEqual(resumed["session_id"], "ses_existing")
        self.assertEqual(resumed["turn_id"], "turn_continued")
        self.assertEqual(sum(e["kind"] == "launched" for e in restored.events(f.extra.job)), 1)
        self.assertEqual(
            [
                tuple(row)
                for row in restored.connection.execute(
                    "SELECT * FROM aggregate_permit_consumptions ORDER BY kind,identity"
                )
            ],
            f.claims,
        )
        self.assertEqual(len(f.extra.posts), 3)


class LaterDeliveryRecoveryTests(unittest.TestCase):
    worker_scenario = ConsumedWorkerCutoverTests.worker_scenario
    recovery_start = ConsumedWorkerCutoverTests.recovery_start

    def scenario(self, *, cold, stale=False):
        f = self.worker_scenario()
        older_checkpoint, older_value = f.checkpoints.get()
        task = json.loads(f.journal.get(f.root)["task"])
        business = self.recovery_start(f, "c")
        lost = f.source_runs[business["run_id"]]
        lost["item"]["event"]["data"] = {
            "action": "ticket",
            "operation": "start",
            "task": task,
        }
        journal = Journal(f.state / "journal.sqlite3")
        try:
            journal.before_effect = WriteAhead(
                f.context.config,
                journal,
                f.state / "artifacts",
                f.checkpoints,
                business,
                profiles=f.profiles,
            ).save
            journal.checkpoint({"kind": "tick", "run_id": f.root})
        finally:
            journal.close()
        lost["status"] = "failed"
        lost["attempts"][0].update(status="failed", ended_at=160)
        f.journal = Journal(f.state / "journal.sqlite3")
        self.addCleanup(f.journal.close)
        writer = self.recovery_start(f, "b")
        state = Path(self.enterContext(tempfile.TemporaryDirectory())) if cold else f.state
        if stale:
            import base64

            (state / "journal.sqlite3").write_bytes(base64.b64decode(older_value["journal"]))
            (state / "checkpoint-head.json").write_text(json.dumps(older_checkpoint))
        return f, lost, writer, state

    def check_recovery(self, *, cold, stale=False):
        from collegium_pipeline import cloud_hooks

        f, lost, writer, state = self.scenario(cold=cold, stale=stale)
        result = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertIn(lost["id"], result["ancestor_runs"])
        self.assertTrue(
            cloud_hooks.recovered_attempts_accounted(lost, state, writer["automation_id"])
        )
        self.assertEqual(len(f.extra.posts), 2)
        checkpoint = f.checkpoints.head()
        repeated = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertTrue(repeated["duplicate"])
        self.assertIn(lost["id"], repeated["ancestor_runs"])
        self.assertEqual(f.checkpoints.head(), checkpoint)
        completed = f.source_runs[writer["run_id"]]
        completed["status"] = "succeeded"
        completed["attempts"][0].update(status="succeeded", ended_at=180)
        f.journal = Journal(state / "journal.sqlite3")
        self.addCleanup(f.journal.close)
        current = self.recovery_start(f, "d")
        cold_state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        reconstructed = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            cold_state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=current,
        )
        self.assertIn(lost["id"], reconstructed["ancestor_runs"])
        self.assertTrue(
            cloud_hooks.recovered_attempts_accounted(
                lost,
                cold_state,
                current["automation_id"],
            )
        )
        self.assertEqual(len(f.extra.posts), 2)
        restored = Journal(cold_state / "journal.sqlite3")
        self.addCleanup(restored.close)
        self.assertEqual(
            [
                tuple(row)
                for row in restored.connection.execute(
                    "SELECT * FROM aggregate_permit_consumptions ORDER BY kind,identity"
                )
            ],
            f.claims,
        )

    def test_cold_recovery_accounts_for_later_lost_ticket_start(self):
        self.check_recovery(cold=True)

    def test_warm_recovery_accounts_for_later_lost_ticket_start(self):
        self.check_recovery(cold=False)

    def test_older_local_snapshot_restores_newer_native_ticket_checkpoint(self):
        self.check_recovery(cold=False, stale=True)

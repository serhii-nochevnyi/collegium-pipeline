"""Original signed target requests are reconstructed without a live controller."""

import copy
import json
import unittest

import test_target_client
import test_target_probe_client
import test_target_repo_probe_client
import test_target_repo_witness

from collegium_pipeline import (
    aggregate_targets,
    target_probe_client,
    target_repo_client,
    target_revision,
)
from collegium_pipeline import target_repo_probe_client as repository_probe
from collegium_pipeline.domain import PolicyError


class AggregateTargetTests(unittest.TestCase):
    def test_four_typed_original_requests_keep_one_small_witness_and_readonly_recovery(self):
        for kind in ("literal", "repository", "probe", "repository_probe"):
            with self.subTest(kind=kind):
                if kind == "literal":
                    f = test_target_client.TargetClientTests()
                    f.setUp()
                    self.addCleanup(f.doCleanups)
                    action = f.prepare()
                    native = f.identity
                elif kind == "repository":
                    f = test_target_repo_witness.RepositoryWitnessTests()
                    f.setUp()
                    self.addCleanup(f.doCleanups)
                    f.f.journal.record(f.f.root, "epic_target_prepared", f.proof)
                    action = target_repo_client.Actions(
                        f.f.engine.config,
                        f.f.journal,
                        f.f.http,
                        f.f.root,
                        f.f.rpc.key,
                        observation_only=False,
                    )
                    native = f.f.identity
                elif kind == "probe":
                    f = test_target_probe_client.TargetProbeClientTests()
                    f.setUp()
                    self.addCleanup(f.doCleanups)
                    f.prepare()
                    f.patch.stop()
                    action = target_probe_client.Actions(
                        f.engine.config,
                        f.engine.journal,
                        f.engine.http,
                        f.root,
                        f.key,
                        observation_only=False,
                    )
                    native = f.s.f.identity
                else:
                    f = test_target_repo_probe_client.RepositoryProbeClientTests()
                    f.setUp()
                    self.addCleanup(f.doCleanups)
                    f.prepare()
                    f.transport_patch.stop()
                    action = repository_probe.Actions(
                        f.engine.config,
                        f.engine.journal,
                        f.engine.http,
                        f.root,
                        f.key,
                        observation_only=False,
                    )
                    native = f.w.f.identity
                config, journal, operation = action.config, action.journal, action.descriptor()
                first, writer = aggregate_targets.request(
                    config, journal, operation, action, native=native, prepare=True
                )
                self.assertEqual(writer, native)
                self.assertEqual(
                    first,
                    {
                        "method": action.METHOD,
                        "path": action.path,
                        "payload": action.payload("write"),
                    },
                )
                self.assertEqual(
                    aggregate_targets.request(
                        config, journal, operation, action, native=native, prepare=True
                    ),
                    (first, writer),
                )
                saved = [
                    e
                    for e in journal.events(action.root)
                    if e["kind"] == "aggregate_target_witness"
                ]
                self.assertEqual(len(saved), 1)
                self.assertLess(len(json.dumps(saved[0]["data"])), 1500)
                self.assertNotIn("payload", saved[0]["data"])
                observer = type(action)(config, journal, action.http, action.root, action.key)
                before = copy.deepcopy(journal.events(action.root))
                self.assertEqual(
                    aggregate_targets.request(config, journal, operation, observer), (first, writer)
                )
                self.assertEqual(journal.events(action.root), before)
                with self.assertRaises(PolicyError):
                    aggregate_targets.request(
                        config, journal, operation, observer, native=native, prepare=True
                    )
                if action.OPERATION == "epic_target_probe_close":
                    body = {
                        "sha": action.prepared["core"]["head"],
                        "ref": action.revision_policy["integration_branch"],
                        "state": "closed",
                        "pr": action.policy["probe"],
                    }
                else:
                    core = action.prepared["core"]
                    body = {
                        "sha": target_revision.commit_identity(
                            core, action.policy, action.key, tree="5" * 40
                        ),
                        "ref": action.policy["integration_branch"],
                        "receipt": target_revision.receipt(
                            core, action.policy, action.key, tree="5" * 40
                        ),
                        "already_observed": False,
                    }
                self.assertEqual(aggregate_targets.result(observer, body)["sha"], body["sha"])
                with self.assertRaises(PolicyError):
                    aggregate_targets.result(observer, {**body, "sha": "0" * 40})
                journal.record(action.root, "manual_shutdown", {"mode": "cancel"})
                before = copy.deepcopy(journal.events(action.root))
                with self.assertRaises(PolicyError):
                    aggregate_targets.current(action, native)
                with self.assertRaises(PolicyError):
                    aggregate_targets.request(config, journal, operation, action, native=native)
                self.assertEqual(journal.events(action.root), before)
                # Cancellation never removes the original observation authority.
                self.assertEqual(
                    aggregate_targets.request(config, journal, operation, observer), (first, writer)
                )

    def test_checkpoint_failure_renews_witness_but_preserves_submitted_or_consumed_wire(self):
        from unittest.mock import patch

        from collegium_pipeline import target_client
        from collegium_pipeline.domain import digest
        from collegium_pipeline.store import CheckpointError

        for boundary in ("uncertain", "consumed"):
            with self.subTest(boundary=boundary):
                f = test_target_client.TargetClientTests()
                f.setUp()
                self.addCleanup(f.doCleanups)
                action = f.prepare()
                config, journal, operation = action.config, action.journal, action.descriptor()
                first, _ = aggregate_targets.request(
                    config, journal, operation, action, native=f.identity, prepare=True
                )
                initial = copy.deepcopy(
                    [e for e in journal.events(f.root) if e["kind"] == "aggregate_target_witness"][
                        0
                    ]
                )

                def failed_checkpoint(op, expected=operation):
                    self.assertEqual(op, expected)
                    raise RuntimeError("fixture checkpoint unavailable before effect")

                journal.before_effect = failed_checkpoint
                with (
                    patch.object(action.transport, "scope", return_value={"kind": "github_app"}),
                    patch.object(
                        action.transport, "request", return_value=({"observed": False}, {})
                    ) as rpc,
                    self.assertRaisesRegex(CheckpointError, "fixture checkpoint unavailable"),
                ):
                    action.perform()
                self.assertTrue(all(call.args[0] == "GET" for call in rpc.call_args_list))
                journal.before_effect = None

                def renew(timestamp, f=f):
                    return target_client.Actions.prepare(
                        f.engine,
                        f.root,
                        f.policy,
                        f.binding,
                        f.identity,
                        f.rpc.key,
                        clock=lambda: timestamp,
                    )

                second = renew(200)
                wire, _ = aggregate_targets.request(
                    config, journal, operation, second, native=f.identity, prepare=True
                )
                self.assertNotEqual(wire, first)
                records = [
                    e for e in journal.events(f.root) if e["kind"] == "aggregate_target_witness"
                ]
                self.assertEqual(records[0], initial)
                self.assertEqual(len(records), 2)
                self.assertEqual(
                    records[1]["data"]["seal"]["body"]["previous"], digest(initial["data"]["seal"])
                )
                self.assertFalse(
                    any(e["kind"] == "aggregate_permit_consumed" for e in journal.events(f.root))
                )
                third = renew(300)
                if boundary == "uncertain":
                    journal.record(f.root, "broker_rpc_intent", {"key": digest(wire)})
                else:
                    journal.record(f.root, "effect_attempt", {"operation": operation})
                    attempt = journal.events(f.root)[-1]["sequence"]
                    journal.connection.execute(
                        "CREATE TABLE aggregate_permit_consumptions("
                        "kind TEXT,identity TEXT,document TEXT NOT NULL,PRIMARY KEY(kind,identity))"
                    )
                    # Explicit consumed-boundary fixture, not a native permit claim.
                    journal.connection.execute(
                        "INSERT INTO aggregate_permit_consumptions VALUES(?,?,?)",
                        (
                            "submit_write",
                            "fixture-consumed",
                            json.dumps(
                                {
                                    "binding": {
                                        "root": f.root,
                                        "operation_digest": digest(operation),
                                    },
                                    "attempt_sequence": attempt,
                                }
                            ),
                        ),
                    )
                before = copy.deepcopy(journal.events(f.root))
                observer = target_client.Actions(config, journal, f.http, f.root, f.rpc.key)
                self.assertEqual(
                    aggregate_targets.request(config, journal, operation, observer)[0], wire
                )
                with self.assertRaisesRegex(PolicyError, "submission|Consumed"):
                    aggregate_targets.request(
                        config, journal, operation, third, native=f.identity, prepare=True
                    )
                self.assertEqual(journal.events(f.root), before)

    def test_first_witness_accepts_validated_authority_renewed_before_admission(self):
        from collegium_pipeline import target_client

        f = test_target_client.TargetClientTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        first = f.prepare()
        action = target_client.Actions.prepare(
            f.engine,
            f.root,
            f.policy,
            f.binding,
            f.identity,
            f.rpc.key,
            clock=lambda: 200,
        )
        self.assertNotEqual(first.payload("write"), action.payload("write"))
        wire, _ = aggregate_targets.request(
            action.config,
            action.journal,
            action.descriptor(),
            action,
            native=f.identity,
            prepare=True,
        )
        self.assertEqual(wire["payload"], action.payload("write"))


class AggregateTargetGitTests(unittest.TestCase):
    """Real Git effects; platform, quality and settled worker evidence are fixtures."""

    def test_target_and_probe_recover_original_effects_through_green_final_pr(self):
        import time
        from pathlib import Path
        from unittest.mock import patch

        import test_aggregate_final_publication as final_fx
        import test_namespace_client as namespace_fx

        from collegium_pipeline import epic_integration_contract as contract
        from collegium_pipeline import target_repo, target_repo_package
        from collegium_pipeline.config import config_digest
        from collegium_pipeline.domain import Task
        from collegium_pipeline.epic_final_pr import publish
        from collegium_pipeline.epic_profile import publication_policy
        from collegium_pipeline.epic_templates import VALIDATION_ROOT
        from collegium_pipeline.native_broker import MARKER, NativeGithubApp, binding_digest
        from collegium_pipeline.transport import RemoteError

        # Reuse the production bootstrap/child/integration fixture, but freeze the
        # separate target capability before admission and source binding.
        f = final_fx.FinalPublicationTests()
        self.addCleanup(f.doCleanups)
        target_id = "aut_" + "5" * 32
        helper = {}
        original_template, original_gateway = namespace_fx.Template, namespace_fx.Gateway

        def template(parent, definition):
            definition = copy.deepcopy(definition)
            ceiling = target_repo.policy_for_config(
                original_template(parent, definition).profile(VALIDATION_ROOT)
            )
            body = target_repo_package.automation(
                Path(__file__).resolve().parents[1],
                ceiling,
                parent["github_connection_id"],
                "fixture-target-helper",
            )
            row = {
                "id": target_id,
                "project_id": parent["project_id"],
                "status": "paused",
                "running_run_id": None,
                "triggers": body["triggers"],
                "target": {
                    "kind": "script",
                    **{
                        k: body[k]
                        for k in (
                            "command",
                            "secrets",
                            "repositories",
                        )
                    },
                    "variables": [],
                    "mcp_servers": [],
                },
            }
            code = {"current": {"version": 1, "files": body["code"]["files"]}}
            helper.update(policy=ceiling, row=row, code=code)
            definition["execution"]["target_policy"] = {
                "schema_version": "epic-target-grant/v1",
                "mode": "disjoint_once",
                "max_advances": 1,
                "ceiling_digest": contract.identity(ceiling),
                "helper_binding": {
                    "automation_id": target_id,
                    "approved_digest": binding_digest(row, code),
                },
            }
            return original_template(parent, definition)

        def gateway(config, directory, store):
            value = original_gateway(config, directory, store)
            original = value.request
            prefix = "/api/automations/" + target_id

            def request(method, path, payload=None):
                # Actual metadata shapes; no journal identity is repaired later.
                if path == prefix:
                    return helper["row"], {}
                if path == prefix + "/code" or path.startswith(prefix + "/code?"):
                    return helper["code"], {}
                if path.startswith(prefix + "/runs/"):
                    return value.rows[path.rsplit("/", 1)[1]], {}
                if path == prefix + "/run" and method == "POST":
                    import epic_target_repo_entry as entry

                    rid = "run_" + format(len(value.rows) + 1, "032x")
                    attempt = "att_" + format(len(value.rows) + 1, "032x")
                    identity = {"automation_id": target_id, "run_id": rid, "attempt_id": attempt}
                    row = {
                        "id": rid,
                        "automation_id": target_id,
                        "code_ref": "v1",
                        "status": "running",
                        "attempts": [{"id": attempt, "status": "running"}],
                        "item": {
                            "source": "manual",
                            "event": {"type": "lap.automation.manual", "data": payload["data"]},
                        },
                    }
                    value.rows[rid] = row
                    helper["row"]["running_run_id"] = rid
                    decoded = namespace_fx.broker.native.decode_request(payload["data"])
                    status, result = entry.handle(
                        helper["policy"],
                        decoded,
                        directory / "target",
                        store.key,
                        value,
                        identity,
                        read=f.git.read,
                        write=namespace_fx.broker.native.http_request,
                        remote=str(f.git.remote),
                        now=time.time,
                    )
                    row.update(
                        status="succeeded",
                        ended_at=10,
                        output_cut=False,
                        output_tail=MARKER
                        + json.dumps(
                            {
                                "request_digest": namespace_fx.broker.native.identity(decoded),
                                "status": status,
                                "body": result,
                            }
                        ),
                    )
                    helper["row"]["running_run_id"] = None
                    if decoded["method"] != "GET":
                        value.effects.append(("target", decoded["method"], decoded["payload"]))
                    return {"run": {"id": rid}}, {}
                if path.startswith("/session/") or path.startswith("/v1/sessions/"):
                    sid = "ses_" + "6" * 32
                    tid = "run_" + "7" * 32
                    if path == "/session/" + sid:
                        return {
                            "id": sid,
                            "project_id": config["project_id"],
                            "agent_id": "agent_" + "8" * 32,
                        }, {}
                    if path == "/session/" + sid + "/turns/" + tid:
                        return {
                            "id": tid,
                            "session_id": sid,
                            "status": "completed",
                            "finished_at": "2026-12-03T00:00:00Z",
                        }, {}
                    if path == "/v1/sessions/" + sid:
                        return {"status": "idle"}, {}
                    raise AssertionError(path)
                if "/runs/" in path:
                    rid = path.rsplit("/", 1)[1]
                    if rid in value.rows and value.rows[rid]["automation_id"] != path.split("/")[3]:
                        raise RemoteError("Fixture helper has no such run", status=404)
                result, headers = original(method, path, payload)
                if method == "POST" and (result.get("run") or {}).get("id") in value.rows:
                    old = result["run"]["id"]
                    row = value.rows.pop(old)
                    rid = "run_" + format(len(value.rows) + 1, "032x")
                    row.update(id=rid, ended_at=10)
                    value.rows[rid] = row
                    result = {**result, "run": {**result["run"], "id": rid}}
                if (
                    method == "GET"
                    and path == "/api/automations/" + value.identity["automation_id"]
                ):
                    result = {**result, "id": value.identity["automation_id"]}
                if method == "GET" and path.endswith("/runs/" + value.identity["run_id"]):
                    result = {**result, "started_by": {"kind": "person", "id": "usr_" + "9" * 32}}
                if method == "GET" and path in {"/api/automations/" + aid for aid in value.helpers}:
                    result = {**result, "id": path.rsplit("/", 1)[1], "running_run_id": None}
                return result, headers

            value.request = request
            return value

        with (
            patch.object(namespace_fx, "Template", side_effect=template),
            patch.object(namespace_fx, "Gateway", side_effect=gateway),
        ):
            f.scenario(bootstrap=True, write_slots=7, write_capacity=16, final_publication=True)
        root, engine, journal = f.case.root, f.engine, f.case.journal

        def check_read_tail(read):
            from collegium_pipeline.aggregate_recovery import _read_helper_tails

            sequence = journal.connection.execute("SELECT MAX(sequence) FROM events").fetchone()[0]
            self.assertIsNotNone(read())
            before = tuple(journal.connection.iterdump())
            effects, jobs = copy.deepcopy(engine.http.effects), len(engine.http.rows)
            for _ in range(2):
                helpers, contexts = _read_helper_tails(
                    engine.config,
                    journal,
                    engine.http,
                    f.case.f.registry,
                    sequence,
                    engine.control_key,
                    engine.artifacts,
                )
                self.assertEqual(len(helpers), 1)
                self.assertEqual(contexts, {})
            self.assertEqual(tuple(journal.connection.iterdump()), before)
            self.assertEqual(engine.http.effects, effects)
            self.assertEqual(len(engine.http.rows), jobs)

        def check_completed_target(operation, cached):
            from collegium_pipeline.aggregate_recovery import _completed_broker_observations
            from collegium_pipeline.store import Journal

            before = tuple(journal.connection.iterdump())
            effects, jobs = copy.deepcopy(engine.http.effects), len(engine.http.rows)
            observed = _completed_broker_observations(
                engine.config,
                journal,
                engine.http,
                f.case.f.registry,
                engine.control_key,
                engine.artifacts,
            )
            self.assertTrue(any(v["key"] == operation["key"] for v in observed))
            isolated = Journal(":memory:")
            self.addCleanup(isolated.close)
            journal.connection.backup(isolated.connection)
            done = next(
                e
                for e in journal.events(root)
                if e["kind"] == "broker_done" and e["data"]["key"] == operation["key"]
            )
            # A restored queue-only checkpoint can authenticate its finished helper
            # and record broker_done without manufacturing broker_rpc_started.
            from collegium_pipeline.aggregate_recovery_reads import completed_target, target_actions
            from collegium_pipeline.domain import digest

            actions = target_actions(
                engine.config, isolated, engine.http, operation, engine.control_key
            )
            requests = {digest(r) for r in actions.write_requests()}
            saved = {}
            for event in isolated.events(root):
                data = event["data"]
                if (
                    event["kind"] == "broker_rpc_started"
                    and data.get("mutation") is True
                    and data.get("key") in requests
                ):
                    row = engine.http.rows[data["remote_run"]]
                    saved[data["remote_run"]] = copy.deepcopy(row)
                    item = "itm_target_" + str(event["sequence"])
                    row["item_id"] = row["item"]["id"] = item
                    isolated.connection.execute(
                        "UPDATE events SET kind='broker_rpc_queued',data=? WHERE sequence=?",
                        (
                            json.dumps(
                                {"key": data["key"], "item_id": item, "causal_receipt": True}
                            ),
                            event["sequence"],
                        ),
                    )
            self.assertTrue(saved)
            request_http = engine.http.request

            def queued_http(method, path, payload=None, **kwargs):
                if method == "GET" and path == actions.transport.path + "/runs?limit=100":
                    return {"runs": [engine.http.rows[rid] for rid in saved]}, {}
                return request_http(method, path, payload, **kwargs)

            engine.http.request = queued_http
            queued_before = tuple(isolated.connection.iterdump())
            try:
                for _ in range(2):
                    proof = completed_target(
                        engine.config, isolated, engine.http, operation, done, engine.control_key
                    )
                    self.assertEqual(proof["result"], cached)
                self.assertEqual(tuple(isolated.connection.iterdump()), queued_before)
            finally:
                engine.http.request = request_http
                engine.http.rows.update(saved)
            # Keep the independent cached-result corruption check on its original
            # direct-run journal shape.
            isolated.close()
            isolated = Journal(":memory:")
            self.addCleanup(isolated.close)
            journal.connection.backup(isolated.connection)
            changed = copy.deepcopy(done["data"])
            if operation["operation"] == "epic_target_revision":
                changed["result"]["target_current"] = not cached["target_current"]
            else:
                changed["result"]["unproven_readback"] = True
            isolated.connection.execute(
                "UPDATE events SET data=? WHERE sequence=?", (json.dumps(changed), done["sequence"])
            )
            with self.assertRaisesRegex(PolicyError, "completed target|Probe close receipt"):
                _completed_broker_observations(
                    engine.config,
                    isolated,
                    engine.http,
                    f.case.f.registry,
                    engine.control_key,
                    engine.artifacts,
                )
            self.assertEqual(tuple(journal.connection.iterdump()), before)
            self.assertEqual(engine.http.effects, effects)
            self.assertEqual(len(engine.http.rows), jobs)

        for aid, original_helper in f.case.f.gateway.helpers.items():
            original_helper["row"].update(id=aid, running_run_id=None)
        f.settle(root)
        engine.http = f.case.f.gateway
        engine.github_factory = lambda run: NativeGithubApp(
            engine.config, engine.http, journal, run
        )
        engine.native_identity, engine.control_key = engine.http.identity, f.case.f.store.key
        engine.native_actions = f.integration
        node, child, driver, child_doc = f.publish_child(0)
        merged = f.finish(lambda: f.integration.merge(node["key"]))
        f.settle(root)
        f.integration.synchronize(engine)
        proof = engine.merged(child, child_doc, merged["sha"])
        self.assertIsNotNone(proof)
        doc = engine.load(root)
        doc["nodes"][node["key"]].update(state="merged", merged=proof)
        doc["integration_head"] = merged["sha"]
        # The synthetic combined-quality phase starts from the same original
        # target base that Epics.step freezes before admitting those workers.
        doc["base"] = f.git.seed
        task = Task(**json.loads(journal.get(root)["task"]))
        revision = {
            "head": merged["sha"],
            "base": f.git.seed,
            "config_digest": config_digest(engine.config),
            "acceptance_digest": task.acceptance_digest,
        }
        for stage in ("validation", "review"):
            doc[stage] = {"verdict": "pass", "revision": revision, "session_id": "ses_" + stage}
        engine.save(root, doc)
        f.finish(lambda: f.integration.probe(engine))
        f.settle(root)
        # External actor advances main on a disjoint path; the real publication
        # guard must produce the hold before the target capability can be used.
        (f.git.work / "external.txt").write_text("External change\n")
        f.git.git("add", "external.txt")
        f.git.git("commit", "-m", "external disjoint change")
        f.git.git("push", "origin", "main")
        target = f.git.git("rev-parse", "HEAD")
        policy = publication_policy(
            engine.config, root, engine.load(root), journal=journal, control_key=engine.control_key
        )
        f.finish(lambda: publish(engine, root, policy))
        self.assertEqual(engine.load(root)["state"], "waiting_final_target_refresh")
        # Known terminal worker evidence is an explicit platform precondition;
        # this case exercises Git/aggregate authority, not paid worker admission.
        job = f.case.f.f.worker(engine.config, child, json.loads(journal.get(child)["task"]))
        journal.record(
            job,
            "dispatch_request",
            {
                "request": {
                    "binding": {
                        "agent_id": "agent_" + "8" * 32,
                        "project_id": engine.config["project_id"],
                    }
                }
            },
        )
        journal.record(
            job, "launched", {"session_id": "ses_" + "6" * 32, "turn_id": "run_" + "7" * 32}
        )
        journal.connection.execute("UPDATE runs SET state='worker_completed' WHERE id=?", (job,))
        action = target_repo_client.Actions.prepare(
            engine, root, engine.native_identity, engine.http.event, engine.control_key
        )
        from collegium_pipeline.store import CheckpointError
        from scripts.aggregate import broker_observation

        original_checkpoint = journal.before_effect
        checkpoint_failed = []

        def fail_target_checkpoint(operation):
            if operation == action.descriptor() and not checkpoint_failed:
                checkpoint_failed.append(True)
                raise RuntimeError("fixture target checkpoint unavailable before submission")
            return original_checkpoint(operation)

        with patch.object(journal, "before_effect", new=fail_target_checkpoint):
            with self.assertRaisesRegex(CheckpointError, "before submission"):
                f.finish(lambda: action.perform())
        action = target_repo_client.Actions.prepare(
            engine,
            root,
            engine.native_identity,
            engine.http.event,
            engine.control_key,
            clock=lambda: time.time() + 1,
        )
        original_observe = broker_observation.verify
        interrupted = []

        def observe(config, journal, transport, operation, found=None, **authorities):
            if authorities.get("target_actions") is not None and not interrupted:
                interrupted.append(copy.deepcopy(operation))
                raise RuntimeError("fixture interrupted after target receipt")
            return original_observe(config, journal, transport, operation, found, **authorities)

        with patch.object(broker_observation, "verify", side_effect=observe):
            with self.assertRaisesRegex(RuntimeError, "after target receipt"):
                f.finish(lambda: action.perform())
        head = f.git.git(
            "ls-remote", "origin", "refs/heads/" + engine.config["base_branch"]
        ).split()[0]
        effects = len(engine.http.effects)
        consumed = sum(e["kind"] == "aggregate_permit_consumed" for e in journal.events(root))
        journal.aggregate_native_controller = None
        result = target_repo_client.reconcile(
            engine.config, journal, engine.http, interrupted[0], control_key=engine.control_key
        )
        self.assertEqual(result["sha"], head)
        check_read_tail(
            target_repo_client.Actions(
                engine.config, journal, engine.http, root, engine.control_key
            ).observe
        )
        self.assertEqual(len(engine.http.effects), effects)
        self.assertEqual(
            sum(e["kind"] == "aggregate_permit_consumed" for e in journal.events(root)), consumed
        )
        self.assertEqual(f.git.git("ls-remote", "origin", "refs/heads/main").split()[0], target)
        journal.aggregate_native_controller = f.context
        repeated = f.finish(lambda: action.perform())
        self.assertEqual(repeated["sha"], head)
        self.assertEqual(len(engine.http.effects), effects)
        f.settle(root)
        check_completed_target(action.descriptor(), repeated)

        from collegium_pipeline import target_probe_client, target_repo_registry, target_state

        target_state.adopt(engine, root, repeated, continue_revalidation=True)
        doc = engine.load(root)
        self.assertIsNone(doc["validation"])
        self.assertIsNone(doc["review"])
        self.assertEqual(doc["base"], target)
        revision.update(head=head, base=target)
        # Fresh independent quality fixtures bind the adopted revision, not the
        # old child merge. Provider CI is generated by the existing Git fixture.
        for stage in ("validation", "review"):
            doc[stage] = {
                "verdict": "pass",
                "revision": revision,
                "session_id": "ses_revalidated_" + stage,
            }
        doc["state"] = "publishing_final_pr"
        engine.save(root, doc)
        policy = publication_policy(
            engine.config, root, doc, journal=journal, control_key=engine.control_key
        )
        final = f.finish(lambda: publish(engine, root, policy))
        f.settle(root)
        self.assertEqual(final["final_pr"]["head"], head)
        self.assertEqual(final["final_pr"]["ci"]["state"], "green")
        final_number = final["final_pr"]["pr"]["number"]
        engine.target_registry = target_repo_registry.Registry(None, engine.http.event)
        probe_interrupted = []

        def observe_close(config, journal, transport, operation, found=None, **authorities):
            if operation["operation"] == "epic_target_probe_close" and not probe_interrupted:
                probe_interrupted.append(copy.deepcopy(operation))
                raise RuntimeError("fixture interrupted after probe-close receipt")
            return original_observe(config, journal, transport, operation, found, **authorities)

        with patch.object(broker_observation, "verify", side_effect=observe_close):
            with self.assertRaisesRegex(RuntimeError, "after probe-close receipt"):
                f.finish(lambda: f.integration.probe(engine, close=True))
        effects = len(engine.http.effects)
        consumed = sum(e["kind"] == "aggregate_permit_consumed" for e in journal.events(root))
        journal.aggregate_native_controller = None
        closed = target_probe_client.reconcile(
            engine.config,
            journal,
            engine.http,
            probe_interrupted[0],
            control_key=engine.control_key,
        )
        self.assertEqual(closed["state"], "closed")
        check_read_tail(
            target_probe_client.action_for(
                engine.config, journal, engine.http, root, engine.control_key
            ).observe
        )
        self.assertEqual(len(engine.http.effects), effects)
        self.assertEqual(
            sum(e["kind"] == "aggregate_permit_consumed" for e in journal.events(root)), consumed
        )
        journal.aggregate_native_controller = f.context
        f.finish(lambda: f.integration.probe(engine, close=True))
        f.settle(root)
        check_completed_target(probe_interrupted[0], closed)
        self.assertEqual(engine.load(root)["state"], "ready_for_acceptance")
        self.assertEqual(engine.load(root)["ci_probe"]["state"], "closed")
        self.assertEqual(f.prs[final_number]["state"], "open")
        self.assertFalse(f.prs[final_number]["merged"])
        self.assertEqual(len(f.prs), 3)
        self.assertEqual(len(engine.http.effects), effects)
        self.assertEqual(consumed, 7)  # Root actions; the child has three separate writes.
        self.assertEqual(
            sum(
                e["kind"] == "aggregate_permit_consumed"
                for owner in (root, child)
                for e in journal.events(owner)
            ),
            10,
        )
        self.assertEqual(f.git.git("ls-remote", "origin", "refs/heads/main").split()[0], target)

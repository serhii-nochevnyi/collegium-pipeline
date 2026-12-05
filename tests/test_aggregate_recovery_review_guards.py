"""Review fixes use actual SDK/custody fixtures; no native grants are stubbed."""

import copy
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import test_aggregate_consumed_cutover as cutover_fx
import test_aggregate_source_upgrade as source_fx

from collegium_pipeline import aggregate_recovery, investigation_cloud
from collegium_pipeline.domain import PolicyError
from scripts.aggregate import bindings, native_execution, native_reply, origin, state_file
from scripts.aggregate.ledger import Denied


class RecoveryReviewGuardTests(unittest.TestCase):
    def test_migrated_recovery_cannot_infer_another_executors_identity(self):
        fixture = cutover_fx.ConsumedWorkerCutoverTests()
        self.addCleanup(fixture.doCleanups)
        f = fixture.worker_scenario()
        writer = fixture.recovery_start(f)
        from collegium_pipeline.store import Journal

        f.journal = Journal(f.state / "journal.sqlite3")
        self.addCleanup(f.journal.close)
        reader, _, _, _ = aggregate_recovery._reader(f.journal, f.http, f.context.config)
        head = f.checkpoints.head()
        before = tuple(f.journal.connection.iterdump())
        with self.assertRaisesRegex(PolicyError, "calling executor identity"):
            aggregate_recovery._writer(f.http, reader, None)
        with self.assertRaisesRegex(PolicyError, "native attempt differs"):
            aggregate_recovery._writer(f.http, reader, {**writer, "attempt_id": "att_foreign"})
        self.assertEqual(aggregate_recovery._writer(f.http, reader, writer), writer)
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.assertEqual(f.checkpoints.head(), head)
        self.assertEqual(len(f.extra.posts), 2)

    def test_ticket_and_epic_cancel_drain_can_reconcile_active_workers(self):
        for action in ("ticket", "epic"):
            for operation in ("cancel", "drain"):
                with self.subTest(action=action, operation=operation):
                    fixture = cutover_fx.ConsumedWorkerCutoverTests()
                    self.addCleanup(fixture.doCleanups)
                    f = fixture.worker_scenario()
                    writer = fixture.recovery_start(f)
                    run = f.source_runs[writer["run_id"]]
                    run["item"]["event"]["data"] = {
                        "action": action,
                        "operation": operation,
                        "run_id": f.root,
                    }
                    head = f.checkpoints.head()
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
                    self.assertEqual(len(result["observations"]["workers"]), 1)
                    self.assertEqual(len(f.extra.posts), 2)
                    recovered_head = f.checkpoints.head()
                    self.assertEqual(recovered_head["parent"], head["checkpoint"])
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
                    self.assertEqual(f.checkpoints.head(), recovered_head)
                    self.assertEqual(len(f.extra.posts), 2)
                    from collegium_pipeline.store import Journal

                    restored = Journal(f.state / "journal.sqlite3")
                    self.addCleanup(restored.close)
                    reader, _, _, _ = aggregate_recovery._reader(restored, f.http, f.context.config)
                    run["started_by"]["kind"] = "agent"
                    with self.assertRaises(PolicyError):
                        aggregate_recovery._writer(f.http, reader, writer)

    def test_investigation_tick_recovers_migrated_custody_with_original_person_scope(self):
        fixture = cutover_fx.ConsumedWorkerCutoverTests()
        self.addCleanup(fixture.doCleanups)
        f = fixture.worker_scenario()
        reader, _, _, _ = aggregate_recovery._reader(f.journal, f.http, f.context.config)
        writer = fixture.recovery_start(f)
        run = f.source_runs[writer["run_id"]]
        event = {"action": "investigate", "operation": "tick", "run_id": f.root, "live": True}
        run["item"]["event"]["data"] = event
        self.assertEqual(aggregate_recovery._writer(f.http, reader, writer), writer)
        recovered = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=writer,
        )
        self.assertEqual(recovered["mode"], "migration_ancestors_reconciled")
        self.assertEqual(len(f.extra.posts), 2)
        run["started_by"]["kind"] = "agent"
        with self.assertRaises(PolicyError):
            aggregate_recovery._writer(f.http, reader, writer)
        run["started_by"]["kind"] = "person"
        event["live"] = False
        with self.assertRaisesRegex(PolicyError, "normal reconcile/start event"):
            aggregate_recovery._writer(f.http, reader, writer)
        event.update(operation="unknown", live=True)
        with self.assertRaisesRegex(PolicyError, "normal reconcile/start event"):
            aggregate_recovery._writer(f.http, reader, writer)

    def test_migrated_successor_recovers_an_original_unsubmitted_close_phase(self):
        self.check_unsubmitted_close_phase()

    def test_migrated_successor_recovers_an_epic_child_close_phase(self):
        self.check_unsubmitted_close_phase(epic=True)

    def test_migrated_successor_recovers_a_close_generation_after_second_loss(self):
        self.check_unsubmitted_close_phase(second_loss=True)

    def test_migrated_successor_recovers_an_uncheckpointed_retirement(self):
        self.check_unsubmitted_close_phase(second_loss=True, retirement_cut=True)

    def check_unsubmitted_close_phase(self, *, epic=False, second_loss=False, retirement_cut=False):
        from collegium_pipeline.artifacts import Artifacts
        from collegium_pipeline.delivery_workers import NativeJobs
        from collegium_pipeline.epics import Epics
        from collegium_pipeline.recovery import WriteAhead
        from collegium_pipeline.shutdown import record_request
        from collegium_pipeline.shutdown import run as stop
        from collegium_pipeline.store import Journal
        from scripts.aggregate import controller, job_settlement

        fixture = cutover_fx.ConsumedWorkerCutoverTests()
        self.addCleanup(fixture.doCleanups)
        f = fixture.worker_scenario(lost=True, epic=epic)
        target = f.journal.get(f.extra.job)["source_id"].split(":", 1)[0]
        turn = f.extra.native["/session/ses_existing/turns/turn_existing"]
        turn.update(status="completed", finished_at="2026-12-05T00:00:00Z")
        f.extra.native["/session/ses_existing/runtime_events/list"]["data"].extend(
            [
                {"type": "session.status_running", "execution_id": "paid"},
                {
                    "type": "session.status_idle",
                    "execution_id": "paid",
                    "usage": {"input_tokens": 8, "output_tokens": 4},
                },
            ]
        )
        writer = fixture.recovery_start(f)
        event = {"action": "epic" if epic else "ticket", "operation": "drain", "run_id": f.root}
        f.source_runs[writer["run_id"]]["item"]["event"]["data"] = event
        authority = f.sdk_owner.source_fixture
        from scripts.aggregate import client_rpc

        transport = client_rpc.JsonHttp(f.context.config["server"], "fixture-key")
        request = transport.request

        def executed_rpc(method, path, *args, **kwargs):
            if method == "POST":
                # Declare the next execution's installed code before running it.
                authority.run["code_ref"] = "v" + str(f.authority_code["current"]["version"])
                result = request(method, path, *args, **kwargs)
                executed = copy.deepcopy(authority.run)
                self.assertEqual(result[0]["run"]["id"], executed["id"])
                f.authority_runs[executed["id"]] = executed
                return result
            return request(method, path, *args, **kwargs)

        self.enterContext(patch.object(transport, "request", side_effect=executed_rpc))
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

        def current(identity):
            journal = Journal(f.state / "journal.sqlite3")
            self.addCleanup(journal.close)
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
                **{
                    k: f.native_registry[k]
                    for k in ("project_id", "automation_id", "approved_digest")
                },
            }
            context = controller.configure(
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
            return journal, context.initialize(pool)

        journal, route = current(writer)
        record_request(journal, f.root, "drain", writer, event)
        self.assertEqual(
            stop(
                journal,
                f.context.config,
                f.http,
                f.state / "artifacts",
                f.root,
                "drain",
                profiles=f.profiles,
                engine=Epics(f.context.config, journal, None, f.http, f.state / "artifacts")
                if epic
                else None,
            )["state"],
            "drained",
        )
        durable = bindings.durable_tick

        class ProcessLoss(BaseException):
            pass

        def cut_before_close(journal, root, identity):
            if journal.connection.execute(
                "SELECT 1 FROM aggregate_admission_steps WHERE root=? AND key='finish-root'",
                (root,),
            ).fetchone():
                raise ProcessLoss()
            return durable(journal, root, identity)

        with patch.object(job_settlement, "JsonHttp", return_value=f.http):
            with patch.object(bindings, "durable_tick", cut_before_close):
                for _ in range(24):
                    try:
                        pending_close = route.finish_root(target)
                    except ProcessLoss:
                        break
                else:
                    self.fail(
                        "Did not reach original unsubmitted close phase: " + str(pending_close)
                    )
        phase = json.loads(
            journal.connection.execute(
                "SELECT document FROM aggregate_admission_steps WHERE root=? AND key='finish-root'",
                (target,),
            ).fetchone()[0]
        )
        self.assertIsNone(
            journal.connection.execute(
                "SELECT 1 FROM aggregate_client_requests WHERE request_digest=?",
                (phase["request_digest"],),
            ).fetchone()
        )
        creator = f.source_runs[writer["run_id"]]
        creator.update(status="failed")
        creator["attempts"][0].update(status="failed", reason="executor_lost", ended_at=180)
        successor = fixture.recovery_start(f, "d")
        resumed = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            f.state,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=successor,
        )
        self.assertEqual(resumed["mode"], "migration_ancestors_reconciled")
        journal.close()
        journal, route = current(successor)
        preserved = json.loads(
            journal.connection.execute(
                "SELECT document FROM aggregate_admission_steps WHERE root=? AND key='finish-root'",
                (target,),
            ).fetchone()[0]
        )
        self.assertEqual(preserved, phase)
        if second_loss:

            def cut_generation(journal, root, identity):
                cut_kind = (
                    "aggregate_request_permanently_unsubmitted"
                    if retirement_cut
                    else "aggregate_admission_generation"
                )
                if any(e["kind"] == cut_kind for e in journal.events(target)):
                    raise ProcessLoss()
                return durable(journal, root, identity)

            with (
                patch.object(job_settlement, "JsonHttp", return_value=f.http),
                patch.object(bindings, "durable_tick", cut_generation),
            ):
                with self.assertRaises(ProcessLoss):
                    route.finish_root(target)
            following = json.loads(
                journal.connection.execute(
                    "SELECT document FROM aggregate_admission_steps "
                    "WHERE root=? AND key='finish-root'",
                    (target,),
                ).fetchone()[0]
            )
            if not retirement_cut:
                self.assertEqual(following["generation"], 1)
            else:
                self.assertEqual(following, phase)
            prior = f.source_runs[successor["run_id"]]
            prior.update(status="failed")
            prior["attempts"][0].update(status="failed", reason="executor_lost", ended_at=210)
            successor = fixture.recovery_start(f, "9")
            aggregate_recovery.reconcile_if_migrated(
                f.context.config,
                f.state,
                f.http,
                f.checkpoints.key,
                f.checkpoints,
                f.checkpoints.get(),
                profiles=f.profiles,
                current_identity=successor,
            )
            journal.close()
            journal, route = current(successor)
            self.assertEqual(
                json.loads(
                    journal.connection.execute(
                        "SELECT document FROM aggregate_admission_steps "
                        "WHERE root=? AND key='finish-root'",
                        (target,),
                    ).fetchone()[0]
                ),
                following,
            )
        with patch.object(job_settlement, "JsonHttp", return_value=f.http):
            for _ in range(24):
                result = route.finish_root(target)
                if result.get("root_closed"):
                    break
            else:
                self.fail(result)
        self.assertEqual(len(f.extra.posts), 2)
        self.assertEqual(
            sum(
                e["kind"] == "aggregate_command_intent"
                and e["data"]["request"]["command"]["operation"] == "close"
                for e in journal.events(target)
            ),
            1,
        )

    def test_native_ticket_review_findings_can_reconcile_without_relaxing_person_scope(self):
        self.check_ticket_review_findings()

    def test_ticket_review_findings_executor_retry_restores_its_own_checkpoint(self):
        self.check_ticket_review_findings(retry=True)

    def check_ticket_review_findings(self, *, retry=False):
        fixture = cutover_fx.ConsumedWorkerCutoverTests()
        self.addCleanup(fixture.doCleanups)
        f = fixture.worker_scenario()
        reader, _, _, _ = aggregate_recovery._reader(f.journal, f.http, f.context.config)
        writer = fixture.recovery_start(f)
        run = f.source_runs[writer["run_id"]]
        run["item"]["event"]["data"] = {
            "action": "ticket",
            "operation": "review-findings",
            "run_id": f.root,
            "head": "a" * 40,
            "check": "quality",
            "report": {"findings": []},
            "accepted_ids": [],
        }
        self.assertEqual(aggregate_recovery._writer(f.http, reader, writer), writer)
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
        self.assertEqual(len(result["observations"]["workers"]), 1)
        self.assertEqual(len(f.extra.posts), 2)
        if retry:
            run["attempts"][0].update(status="failed", reason="executor_lost", ended_at=180)
            current = {**writer, "attempt_id": "att_" + "d" * 32}
            run["attempts"].append({"id": current["attempt_id"], "n": 2, "status": "running"})
            cold = Path(self.enterContext(tempfile.TemporaryDirectory()))
            head = f.checkpoints.head()
            for _ in range(2):
                recovered = aggregate_recovery.reconcile_if_migrated(
                    f.context.config,
                    cold,
                    f.http,
                    f.checkpoints.key,
                    f.checkpoints,
                    f.checkpoints.get(),
                    profiles=f.profiles,
                    current_identity=current,
                )
                self.assertEqual(recovered["mode"], "migration_ancestors_reconciled")
                self.assertEqual(len(recovered["observations"]["workers"]), 1)
                self.assertEqual(f.checkpoints.head(), head)
                self.assertEqual(len(f.extra.posts), 2)
            return
        event = copy.deepcopy(run["item"]["event"]["data"])
        run["started_by"]["kind"] = "agent"
        with self.assertRaises(PolicyError):
            aggregate_recovery._writer(f.http, reader, writer)
        run["started_by"]["kind"] = "person"
        run["item"]["event"]["data"]["action"] = "epic"
        with self.assertRaisesRegex(PolicyError, "normal reconcile/start event"):
            aggregate_recovery._writer(f.http, reader, writer)
        run["item"]["event"]["data"] = event
        run["status"] = "succeeded"
        run["attempts"][0].update(status="succeeded", ended_at=180)
        current = fixture.recovery_start(f, "d")
        cold = Path(self.enterContext(tempfile.TemporaryDirectory()))
        recovered = aggregate_recovery.reconcile_if_migrated(
            f.context.config,
            cold,
            f.http,
            f.checkpoints.key,
            f.checkpoints,
            f.checkpoints.get(),
            profiles=f.profiles,
            current_identity=current,
        )
        self.assertIn(writer["run_id"], recovered["ancestor_runs"])
        self.assertEqual(len(f.extra.posts), 2)

    def test_failed_migration_for_another_root_does_not_poison_valid_recovery(self):
        self.check_failed_migration_recovery()

    def test_malformed_native_migration_reason_is_a_policy_error(self):
        self.check_failed_migration_recovery(malformed=True)

    def test_rejected_migration_saves_no_dispatch_once(self):
        self.check_failed_migration_recovery(reject_duplicate=True)

    def check_failed_migration_recovery(self, *, malformed=False, reject_duplicate=False):
        from collegium_pipeline import cloud_hooks

        fixture = cutover_fx.ConsumedWorkerCutoverTests()
        self.addCleanup(fixture.doCleanups)
        f = fixture.worker_scenario()
        bad = {**f.writer, "run_id": "run_" + "b" * 32, "attempt_id": "att_" + "b" * 32}
        self.assertNotIn(bad["run_id"], f.source_runs)
        run = copy.deepcopy(f.source_runs[f.writer["run_id"]])
        event = {
            "action": "deliver",
            "operation": "migrate-client",
            "root": "11111111-1111-4111-8111-111111111111",
        }
        run.update(
            id=bad["run_id"], attempts=[{"id": bad["attempt_id"], "n": 1, "status": "running"}]
        )
        run["item"]["event"]["data"] = event
        f.source_runs[bad["run_id"]] = run
        f.source_row["running_run_id"] = bad["run_id"]
        before = tuple(f.journal.connection.iterdump())
        head = f.checkpoints.head()
        env = {
            "PIPELINE_CONTROL_KEY": f.checkpoints.key,
            bindings.VARIABLE: json.dumps(f.binding),
            **{"LAP_" + k.upper(): v for k, v in bad.items() if k != "project_id"},
        }
        output = io.StringIO()
        saves = []
        original_save = cloud_hooks.save_receipt

        def save_once(path, value):
            saves.append(path)
            if reject_duplicate and len(saves) > 1:
                raise OSError("duplicate no-dispatch save")
            return original_save(path, value)

        with (
            redirect_stdout(output),
            patch.object(cloud_hooks, "save_receipt", side_effect=save_once),
            patch("collegium_pipeline.recovery.Checkpoints", return_value=f.checkpoints) as store,
            self.assertRaisesRegex(Denied, "root_not_admitted"),
        ):
            cloud_hooks.cloud_delivery(event, f.state, f.context.config, None, env, f.http, Mock())
        store.assert_not_called()
        if reject_duplicate:
            self.assertEqual(len(saves), 1)
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)
        self.assertEqual(f.checkpoints.head(), head)
        run["output_tail"] = output.getvalue()
        run["status"] = "failed"
        run["attempts"][0].update(status="failed", ended_at=140)
        self.assertTrue(cloud_hooks.no_dispatch_accounted(run, f.state, bad["automation_id"]))
        from collegium_pipeline.aggregate_migration import rejection

        _, _, _, frames = aggregate_recovery._reader(f.journal, f.http, f.context.config)
        frame = frames[0]["document"]
        if malformed:
            from collegium_pipeline.aggregate_migration import MARKER

            self.assertEqual(rejection(run, event, frame)["requested_root"], event["root"])
            original = next(
                json.loads(line[len(MARKER) :])
                for line in run["output_tail"].splitlines()
                if line.startswith(MARKER)
            )
            for reason in ([], {}):
                with (
                    self.subTest(reason=reason),
                    self.assertRaisesRegex(PolicyError, "receipt differs"),
                ):
                    rejection(
                        {**run, "output_tail": MARKER + json.dumps({**original, "reason": reason})},
                        event,
                        frame,
                    )
        with self.assertRaisesRegex(PolicyError, "lacks native pre-write receipts"):
            rejection({**run, "output_tail": ""}, event, frame)
        with self.assertRaisesRegex(PolicyError, "receipt differs"):
            rejection(run, {**event, "root": f.root}, frame)
        writer = fixture.recovery_start(f)
        f.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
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
        self.assertIn(bad["run_id"], result["ancestor_runs"])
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
        self.assertTrue(
            cloud_hooks.recovered_attempts_accounted(run, f.state, writer["automation_id"])
        )
        self.assertEqual(len(f.extra.posts), 2)

    def test_public_migration_executor_loss_retry_cold_restores_same_transition(self):
        fixture = source_fx.PublicMigrationTests()
        self.addCleanup(fixture.doCleanups)
        f, g, binding, _, writer, event, run = fixture.manual()
        first_state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        first = fixture.invoke(f, g, binding, writer, event, first_state)
        checkpoint = f.checkpoints.head()
        run["attempts"][0].update(status="failed", reason="executor_lost", ended_at=180)
        retry = {**writer, "attempt_id": "att_" + "d" * 32}
        run["attempts"].append({"id": retry["attempt_id"], "n": 2, "status": "running"})
        cold = Path(self.enterContext(tempfile.TemporaryDirectory()))
        run["attempts"][0]["reason"] = "other_failure"
        with self.assertRaises((PolicyError, Denied)):
            fixture.invoke(f, g, binding, retry, event, cold)
        self.assertFalse((cold / "journal.sqlite3").exists())
        self.assertEqual(f.checkpoints.head(), checkpoint)
        run["attempts"][0]["reason"] = "executor_lost"
        repeated = fixture.invoke(f, g, binding, retry, event, cold)
        self.assertTrue(repeated["duplicate"])
        self.assertEqual(repeated["migration_id"], first["migration_id"])
        self.assertEqual(f.checkpoints.head(), checkpoint)
        self.assertFalse(repeated["external_effects_reconciled"])

    def test_nonaggregate_migration_is_denied_without_importing_dev_runtime(self):
        from collegium_pipeline import cloud_hooks

        event = {
            "action": "deliver",
            "operation": "migrate-client",
            "root": "11111111-1111-4111-8111-111111111111",
        }
        http = Mock(side_effect=AssertionError("no platform calls"))
        for config in (
            {"server": "https://agentic-platform.infrateam.xyz"},
            {"server": origin.DEV},
        ):
            with (
                self.subTest(config=config),
                patch.dict(sys.modules, {"scripts.aggregate.controller": None}),
            ):
                with self.assertRaisesRegex(PolicyError, "configured DEV aggregate"):
                    cloud_hooks.cloud_delivery(event, None, config, None, {}, http, Mock())
        http.request.assert_not_called()

    def test_aggregate_legacy_reply_cut_is_refused_before_any_native_call(self):
        import test_aggregate_controller as controller_fx

        _, config, _, root, http, env, _ = controller_fx.AggregateControllerTests.fixture(self)
        config = {**config, "broker_enabled": False, "execution_enabled": False}
        with self.assertRaisesRegex(PolicyError, "legacy reply-cut is unsupported"):
            investigation_cloud.dispatch(
                {
                    "action": "investigate",
                    "operation": "recovery-hold",
                    "run_id": root,
                    "live": True,
                },
                None,
                config,
                env,
                http,
                {},
            )
        http.request.assert_not_called()

    def test_invalid_aggregate_investigation_is_rejected_before_recovery_hooks(self):
        recovery = Mock()
        with self.assertRaisesRegex(Denied, "aggregate_native_settings_differ"):
            investigation_cloud.dispatch(
                {"action": "investigate", "operation": "tick", "run_id": "unused", "live": True},
                None,
                {"aggregate_admission": {}},
                {},
                None,
                {"reconcile_controller": recovery},
            )
        recovery.assert_not_called()

    def test_rejected_migration_before_journal_records_exact_no_dispatch_attempt(self):
        from collegium_pipeline import cloud_hooks

        event = {
            "action": "deliver",
            "operation": "migrate-client",
            "root": "11111111-1111-4111-8111-111111111111",
        }
        environ = {
            "LAP_AUTOMATION_ID": "aut_" + "a" * 32,
            "LAP_RUN_ID": "run_" + "b" * 32,
            "LAP_ATTEMPT_ID": "att_" + "c" * 32,
        }
        prior = {
            "id": environ["LAP_RUN_ID"],
            "status": "failed",
            "attempts": [{"id": environ["LAP_ATTEMPT_ID"], "status": "failed"}],
        }
        for config in ({"server": origin.DEV}, {"server": origin.DEV, "aggregate_admission": {}}):
            with self.subTest(config=config):
                state = Path(self.enterContext(tempfile.TemporaryDirectory()))
                http, controller = Mock(), Mock()
                with self.assertRaises((PolicyError, Denied)):
                    cloud_hooks.cloud_delivery(
                        event, state, config, None, environ, http, controller
                    )
                self.assertTrue(
                    cloud_hooks.no_dispatch_accounted(prior, state, environ["LAP_AUTOMATION_ID"])
                )
                self.assertFalse((state / "journal.sqlite3").exists())
                controller.assert_not_called()
                http.request.assert_not_called()

    def test_malformed_source_status_is_a_typed_denial(self):
        fixture = source_fx.SourceUpgradeTests()
        self.addCleanup(fixture.doCleanups)
        f = fixture.fixture()
        capture = fixture.capture(f)
        successor = copy.deepcopy(f.source)
        successor["approved_digest"] = "f" * 64
        before = tuple(f.journal.connection.iterdump())
        for status in ([], {}):
            with self.subTest(status=status):
                changed = copy.deepcopy(capture)
                changed["producer"]["status"] = status
                with self.assertRaises(Denied):
                    bindings.source_upgrade_checked(changed, successor)
        self.assertEqual(tuple(f.journal.connection.iterdump()), before)

    def test_malformed_reviewed_code_ref_is_a_typed_denial(self):
        fixture = source_fx.SourceUpgradeTests()
        self.addCleanup(fixture.doCleanups)
        f, g, binding, _, _, _ = fixture.committed_successor()
        path = "/api/automations/" + binding["authority"]["automation_id"]
        original = g.http.request.side_effect
        state_path = g.authority_directory / state_file.NAME
        before = state_path.read_bytes()
        for code_ref in ([], {}):

            def malformed(method, url, code_ref=code_ref):
                row, headers = original(method, url)
                if url == path + "/code":
                    plan = json.loads(row["current"]["files"][native_execution.UPGRADE])
                    plan["native"]["code_ref"] = code_ref
                    row["current"]["files"][native_execution.UPGRADE] = json.dumps(plan)
                return row, headers

            g.http.request.side_effect = malformed
            row, _ = malformed("GET", path)
            code, _ = malformed("GET", path + "/code")
            changed = copy.deepcopy(binding)
            changed["authority"]["approved_digest"] = origin.binding_digest(row, code)
            with self.subTest(code_ref=code_ref), self.assertRaises(Denied):
                native_reply._upgrade_plan(
                    changed,
                    f.policy,
                    g.http,
                    {"version": g.versions["current"], "code_ref": "v4"},
                )
        g.http.request.side_effect = original
        self.assertEqual(state_path.read_bytes(), before)

    def test_malformed_upgrade_schema_is_a_typed_denial(self):
        from test_aggregate_custody import KEY

        fixture = source_fx.SourceUpgradeTests()
        self.addCleanup(fixture.doCleanups)
        f, g, binding, _, _, _ = fixture.committed_successor()
        path = "/api/automations/" + binding["authority"]["automation_id"]
        code, _ = g.http.request("GET", path + "/code")
        plan = json.loads(code["current"]["files"][native_execution.UPGRADE])
        plan.pop("receipt_producers")
        before = (g.authority_directory / state_file.NAME).read_bytes()
        execution = {
            "binding": binding["authority"],
            "writer": {
                "project_id": binding["authority"]["project_id"],
                "automation_id": g.run["automation_id"],
                "run_id": g.run["id"],
                "attempt_id": g.run["attempts"][-1]["id"],
            },
            "code_ref": "v" + str(code["current"]["version"]),
            "base_version": g.versions["current"],
        }
        for schema in ([], {}):
            with self.subTest(schema=schema), self.assertRaises(Denied):
                native_execution.upgrade_base(
                    g.http, execution, before, f.policy, KEY, {**plan, "schema_version": schema}
                )
        self.assertEqual((g.authority_directory / state_file.NAME).read_bytes(), before)

    def test_missing_upgrade_fields_are_denied_by_the_history_reader(self):
        fixture = source_fx.SourceUpgradeTests()
        self.addCleanup(fixture.doCleanups)
        f, g, binding, _, _, _ = fixture.committed_successor()
        path = "/api/automations/" + binding["authority"]["automation_id"]
        original = g.http.request.side_effect
        before = (g.authority_directory / state_file.NAME).read_bytes()
        for field in (
            "binding",
            "native",
            "policy_digest",
            "server",
            "native_grant",
            "executable_migration",
            "receipt_producers",
        ):

            def malformed(method, url, field=field):
                row, headers = original(method, url)
                if url == path + "/code":
                    row = copy.deepcopy(row)
                    plan = json.loads(row["current"]["files"][native_execution.UPGRADE])
                    del plan[field]
                    row["current"]["files"][native_execution.UPGRADE] = json.dumps(plan)
                return row, headers

            row, _ = malformed("GET", path)
            code, _ = malformed("GET", path + "/code")
            changed = copy.deepcopy(binding)
            changed["authority"]["approved_digest"] = origin.binding_digest(row, code)
            g.http.request.side_effect = malformed
            try:
                with self.subTest(field=field), self.assertRaises(Denied):
                    native_reply._upgrade_plan(
                        changed,
                        f.policy,
                        g.http,
                        {
                            "version": g.versions["current"],
                            "code_ref": "v" + str(code["current"]["version"]),
                        },
                    )
            finally:
                g.http.request.side_effect = original
        self.assertEqual((g.authority_directory / state_file.NAME).read_bytes(), before)

    def test_null_native_upgrade_metadata_is_denied_by_both_readers(self):
        from test_aggregate_custody import KEY

        fixture = source_fx.SourceUpgradeTests()
        self.addCleanup(fixture.doCleanups)
        f, g, binding, _, _, _ = fixture.committed_successor()
        path = "/api/automations/" + binding["authority"]["automation_id"]
        original = g.http.request.side_effect
        before = (g.authority_directory / state_file.NAME).read_bytes()

        def malformed(method, url):
            row, headers = original(method, url)
            if url == path + "/code":
                plan = json.loads(row["current"]["files"][native_execution.UPGRADE])
                plan["native"] = None
                row["current"]["files"][native_execution.UPGRADE] = json.dumps(plan)
            return row, headers

        g.http.request.side_effect = malformed
        row, _ = malformed("GET", path)
        code, _ = malformed("GET", path + "/code")
        changed = copy.deepcopy(binding)
        changed["authority"]["approved_digest"] = origin.binding_digest(row, code)
        plan = json.loads(code["current"]["files"][native_execution.UPGRADE])
        execution = {
            "binding": changed["authority"],
            "writer": {
                "project_id": changed["authority"]["project_id"],
                "automation_id": g.run["automation_id"],
                "run_id": g.run["id"],
                "attempt_id": g.run["attempts"][-1]["id"],
            },
            "code_ref": "v" + str(code["current"]["version"]),
            "base_version": g.versions["current"],
        }
        for reader in ("reply", "execution"):
            with self.subTest(reader=reader), self.assertRaises(Denied):
                if reader == "reply":
                    native_reply._upgrade_plan(
                        changed,
                        f.policy,
                        g.http,
                        {"version": g.versions["current"], "code_ref": execution["code_ref"]},
                    )
                else:
                    native_execution.upgrade_base(g.http, execution, before, f.policy, KEY, plan)
        self.assertEqual((g.authority_directory / state_file.NAME).read_bytes(), before)

    def test_incomplete_predecessor_metadata_is_denied_before_state_observation(self):
        from test_aggregate_custody import KEY

        from scripts.aggregate import native_state

        fixture = source_fx.SourceUpgradeTests()
        self.addCleanup(fixture.doCleanups)
        f, g, binding, _, _, _ = fixture.committed_successor()
        path = "/api/automations/" + binding["authority"]["automation_id"]
        original = g.http.request.side_effect
        before = (g.authority_directory / state_file.NAME).read_bytes()
        for field, value in (
            ("producer_run", None),
            ("producer_run", []),
            ("producer_attempt", None),
            ("producer_attempt", {}),
            ("committed_at", None),
            ("committed_at", "not-a-time"),
        ):

            def malformed(method, url, field=field, value=value):
                row, headers = original(method, url)
                if url == path + "/code":
                    row = copy.deepcopy(row)
                    plan = json.loads(row["current"]["files"][native_execution.UPGRADE])
                    if value is None:
                        plan["native"].pop(field)
                    else:
                        plan["native"][field] = value
                    row["current"]["files"][native_execution.UPGRADE] = json.dumps(plan)
                return row, headers

            row, _ = malformed("GET", path)
            code, _ = malformed("GET", path + "/code")
            owner = {**binding["authority"], "approved_digest": origin.binding_digest(row, code)}
            execution = {
                "binding": owner,
                "writer": {
                    "project_id": owner["project_id"],
                    "automation_id": g.run["automation_id"],
                    "run_id": g.run["id"],
                    "attempt_id": g.run["attempts"][-1]["id"],
                },
                "code_ref": "v" + str(code["current"]["version"]),
                "base_version": g.versions["current"],
            }
            with (
                self.subTest(field=field, value=value),
                patch.object(g.http, "request", side_effect=malformed),
                patch.object(
                    native_state,
                    "current_version",
                    side_effect=AssertionError("invalid predecessor reached state lookup"),
                ),
                self.assertRaisesRegex(Denied, "authority_upgrade_predecessor_differ"),
            ):
                native_execution.upgrade_base(
                    g.http,
                    execution,
                    before,
                    f.policy,
                    KEY,
                    json.loads(code["current"]["files"][native_execution.UPGRADE]),
                )
        self.assertEqual((g.authority_directory / state_file.NAME).read_bytes(), before)


class MigrationStoreGuardTests(unittest.TestCase):
    def test_warm_public_migration_rejects_another_real_store_with_the_same_head(self):
        from collegium_pipeline.store import Journal
        from scripts.aggregate import controller

        fixture = source_fx.PublicMigrationTests()
        fixture.registered_store_separate = True
        self.addCleanup(fixture.doCleanups)
        f, g, binding, _, writer, event, _ = fixture.manual()
        config, environ, profiles = fixture.public_config(f, binding, writer)
        registered_head = f.registered_checkpoints.head()
        configured_head = f.checkpoints.head()
        self.assertEqual(f.checkpoints.get(), f.registered_checkpoints.get())
        self.assertEqual(configured_head["checkpoint"], registered_head["checkpoint"])
        self.assertNotEqual(
            config["recovery_store"]["automation_id"], f.source["recovery_store"]["automation_id"]
        )
        database = Path(f.journal.connection.execute("PRAGMA database_list").fetchone()[2])
        original_journal = tuple(f.journal.connection.iterdump())
        f.journal.close()
        before_calls = list(f.checkpoints.http.calls)
        previous = g.http.request.side_effect
        alternate_path = "/api/automations/" + config["recovery_store"]["automation_id"]

        def transport(method, path, *args, **kwargs):
            if path.startswith(alternate_path):
                return f.checkpoints.http.request(method, path, *args, **kwargs)
            return previous(method, path, *args, **kwargs)

        g.http.request.side_effect = transport
        with self.assertRaisesRegex(Denied, "migration_recovery_store_differ"):
            controller.migrate_cloud(
                event, database.parent, config, environ, g.http, profiles=profiles
            )
        self.assertEqual(f.checkpoints.http.calls, before_calls)
        self.assertEqual(f.registered_checkpoints.head(), registered_head)
        self.assertEqual(f.checkpoints.head(), configured_head)
        restored = Journal(database)
        self.addCleanup(restored.close)
        self.assertEqual(tuple(restored.connection.iterdump()), original_journal)

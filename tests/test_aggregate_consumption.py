"""Current permit + durable one-time source claim; all native transport is a fixture."""

import copy
import unittest
from unittest.mock import patch

import test_aggregate_client_hold as source_fx
import test_aggregate_native_reply as native_fx
from test_aggregate_accounting import request as reservation
from test_aggregate_custody import KEY

from collegium_pipeline.domain import Task
from scripts.aggregate import acks, bindings, client_hold, native_reply, origin, sources, state_file
from scripts.aggregate.ledger import Denied, digest


class AggregateConsumptionTests(unittest.TestCase):
    fixture = native_fx.AggregateNativeReplyTests.fixture

    def permit(self, kind="job", *, prior_branch=False, defer_dispatch=False, unadmitted=False):
        defer_dispatch = defer_dispatch or unadmitted
        f = self.fixture()
        source_folder, journal, root, _, _, checkpoints, config, p, _ = (
            source_fx.AggregateClientHoldTests.fixture(self)
        )
        f.source_folder, f.source_checkpoints, f.source_config = source_folder, checkpoints, config
        writer = {
            "project_id": "prj_" + "e" * 32,
            "automation_id": "aut_" + "d" * 32,
            "run_id": "run_" + "e" * 32,
            "attempt_id": "att_" + "f" * 32,
        }
        p["ceilings"]["project:" + writer["project_id"]] = p["ceilings"]["project:A"].copy()
        p["ceilings"]["repository:123"] = p["ceilings"]["repository:R"].copy()
        f.policy = p
        f.binding.update(epoch=p["epoch"], policy_digest=digest(p))
        held = client_hold.Holds(
            journal, f.binding, p, f.binding["authority"]["project_id"], writer
        )
        f.version, f.blob = 1, None
        owner = {k: f.writer[k] for k in ("project_id", "automation_id")}

        def publish(command, request=None, verified_acks=(), denial_code=None):
            f.version += 1
            native = {
                **owner,
                "run_id": "run_" + f"{f.version:032x}",
                "attempt_id": "att_" + f"{f.version + 100:032x}",
            }
            f.blob = state_file.prepare(
                f.blob,
                p,
                owner,
                native,
                KEY,
                command,
                request=request,
                verified_acks=verified_acks,
                denial_code=denial_code,
            )
            f.run["id"] = native["run_id"]
            f.run["attempts"][0]["id"] = native["attempt_id"]
            f.run["item_id"] = f.run["item"]["id"] = (
                "itm_1796253264547" + f"{f.version:06d}_" + f"{f.version:012x}"
            )
            f.run["item"]["event"]["data"] = {
                "action": "aggregate",
                "operation": "command",
                "request": request,
            }
            f.versions["current"] = f.version
            f.versions["versions"][0].update(
                version=f.version, written_by_attempt=native["attempt_id"]
            )

        def cmd(operation, **arguments):
            return {"operation": operation, "arguments": arguments, "origin": writer}

        budget = reservation()
        budget.update(
            root=root, domains=["global", "project:" + writer["project_id"], "repository:123"]
        )
        if not unadmitted:
            publish(cmd("reserve", request=budget))
        if kind == "job":
            identity = journal.admit(
                Task("text", root + ":0:planning:0", "org/repo", "job", "job"),
                journal.get(root)["config_digest"],
                purpose="delivery_worker",
            )
            dispatch = {"config": journal.get(root)["config_digest"], "prompt": "service fixture"}
            intent = (
                None
                if defer_dispatch
                else journal.begin_dispatch(
                    identity, journal.get(identity)["version"], {}, digest(dispatch)
                )
            )
            if not defer_dispatch:
                journal.record(
                    identity,
                    "dispatch_request",
                    {
                        "intent": intent,
                        "stage": "planning",
                        "request": dispatch,
                    },
                )
            operation = {"kind": "session_create", "run_id": identity, "intent": intent}
            if not unadmitted:
                publish(cmd("prepare_job", root=root, job=identity, stage="work", maximum=20))
            action_digest = None
        else:
            operation = {
                "kind": "broker",
                "run_id": root,
                "key": "commit0",
                "operation": "commit",
                "payload": {"branch": "service", "changes": {"README.md": "fixture"}},
            }
            action_digest = digest(
                {
                    "run": root,
                    "key": operation["key"],
                    "operation": operation["operation"],
                    "payload": operation["payload"],
                }
            )
            identity = origin.budget_action(p["epoch"], root, action_digest)
            journal.record(
                root,
                "broker_intent",
                {
                    "key": operation["key"],
                    "identity": action_digest,
                    "operation": operation["operation"],
                },
            )
            publish(cmd("prepare_write", root=root, action=identity))
        old_download = f.download

        def download(argv, **kwargs):
            self.assertIn("/state?version=" + str(f.version), kwargs["input"])
            return old_download(
                argv,
                **{
                    **kwargs,
                    "input": kwargs["input"].replace(
                        "/state?version=" + str(f.version), "/state?version=2"
                    ),
                },
            )

        self.enterContext(patch.object(sources.subprocess, "run", side_effect=download))
        if unadmitted:
            return f, journal, root, held, identity, budget, publish, cmd
        request = cmd("submit_job" if kind == "job" else "submit_write", identity=identity)
        wanted = held.begin(root, request, action_digest=action_digest)["request_digest"]
        wire = held.prepare_submission(root, wanted)["payload"]["data"]["request"]
        publish(request, wire)
        held.observe(root, wanted, f.http)
        ack = held.prepare_ack(root, wanted)["payload"]["data"]["ack"]
        publish(cmd("status"), verified_acks=[acks.removal(ack)])
        held.confirm_ack(root, wanted, f.http)
        if prior_branch:
            previous = {
                "kind": "broker",
                "run_id": root,
                "key": "branch",
                "operation": "branch",
                "payload": {"name": "service", "base": "a" * 40},
            }
            previous_identity = digest(
                {
                    "run": root,
                    "key": previous["key"],
                    "operation": previous["operation"],
                    "payload": previous["payload"],
                }
            )
            journal.record(
                root,
                "broker_intent",
                {
                    "key": previous["key"],
                    "identity": previous_identity,
                    "operation": previous["operation"],
                },
            )
            journal.record(root, "effect_attempt", {"operation": previous})
            if prior_branch == "ambiguous":
                journal.record(root, "effect_attempt", {"operation": previous})
            journal.record(
                root,
                "broker_done",
                {
                    "key": previous["key"],
                    "identity": previous_identity,
                    "result": {} if prior_branch == "empty" else {"branch": "service"},
                },
            )
        if not defer_dispatch:
            journal.record(operation["run_id"], "effect_attempt", {"operation": operation})
        return f, journal, root, held, wanted, operation, publish, cmd

    def test_job_and_broker_claim_once_after_ack_from_current_unresolved_registry(self):
        for kind in ("job", "write"):
            with self.subTest(kind=kind):
                f, journal, root, held, wanted, operation, _, _ = self.permit(kind)
                result = held.consume_permit(root, wanted, operation, f.http)
                self.assertTrue(result["claimed"])
                self.assertFalse(result["native_grant"])
                self.assertEqual(result["checkpoint"], journal.durable_checkpoint["checkpoint"])
                again = held.consume_permit(root, wanted, operation, f.http)
                self.assertFalse(again["claimed"])
                self.assertTrue(again["must_reconcile"])
                self.assertEqual(
                    journal.connection.execute(
                        "SELECT COUNT(*) FROM aggregate_permit_consumptions"
                    ).fetchone()[0],
                    1,
                )

    def test_settled_or_stopped_current_state_cannot_use_cached_original_permission(self):
        for state in ("settled", "stopped", "cancelled", "drained", "shutdown_request"):
            with self.subTest(state=state):
                f, journal, root, held, wanted, operation, publish, cmd = self.permit()
                if state == "stopped":
                    publish(cmd("stop"))
                elif state == "shutdown_request":
                    journal.record(
                        root, "manual_shutdown_request", {"mode": "cancel", "root": root}
                    )
                elif state in {"cancelled", "drained"}:
                    journal.record(
                        root,
                        "manual_shutdown",
                        {
                            "mode": "cancel" if state == "cancelled" else "drain",
                            "scope_root": root,
                        },
                    )
                else:
                    publish(
                        cmd("usage", root=root, job=operation["run_id"], stage="work", tokens=5)
                    )
                with self.assertRaises(Denied):
                    held.consume_permit(root, wanted, operation, f.http)

    def test_changed_operation_and_ambiguous_prior_attempt_cannot_borrow_a_permit(self):
        f, journal, root, held, wanted, operation, _, _ = self.permit("write")
        changed = copy.deepcopy(operation)
        changed["payload"]["branch"] = "other"
        with self.assertRaisesRegex(Denied, "identity_differ"):
            held.consume_permit(root, wanted, changed, f.http)
        journal.record(operation["run_id"], "effect_attempt", {"operation": operation})
        with self.assertRaisesRegex(Denied, "prior_effect_unresolved"):
            held.consume_permit(root, wanted, operation, f.http)

    def test_failed_claim_checkpoint_does_not_return_first_use_on_retry(self):
        f, journal, root, held, wanted, operation, _, _ = self.permit()
        with patch.object(bindings, "durable_tick", side_effect=RuntimeError("fixture checkpoint")):
            with self.assertRaisesRegex(RuntimeError, "checkpoint"):
                held.consume_permit(root, wanted, operation, f.http)
        result = held.consume_permit(root, wanted, operation, f.http)
        self.assertFalse(result["claimed"])
        self.assertTrue(result["must_reconcile"])
        self.assertEqual(result["checkpoint"], journal.durable_checkpoint["checkpoint"])

    def test_completed_branch_allows_next_commit_and_later_postcheckpoint_attempt_is_refused(self):
        f, _, root, held, wanted, operation, _, _ = self.permit("write", prior_branch=True)
        self.assertTrue(held.consume_permit(root, wanted, operation, f.http)["claimed"])
        for invalid in ("ambiguous", "empty"):
            with self.subTest(prior=invalid):
                f, _, root, held, wanted, operation, _, _ = self.permit(
                    "write", prior_branch=invalid
                )
                with self.assertRaisesRegex(Denied, "prior_effect_unresolved"):
                    held.consume_permit(root, wanted, operation, f.http)

        for conflict in ("attempt", "session"):
            with self.subTest(conflict=conflict):
                f, journal, root, held, wanted, operation, _, _ = self.permit()
                real_read = native_reply.current_permit
                count = 0

                def read(
                    *args,
                    real_read=real_read,
                    conflict=conflict,
                    journal=journal,
                    operation=operation,
                ):
                    nonlocal count
                    proof = real_read(*args)
                    count += 1
                    if count == 2:
                        if conflict == "attempt":
                            journal.record(
                                operation["run_id"], "effect_attempt", {"operation": operation}
                            )
                        else:
                            journal.record(
                                operation["run_id"],
                                "session_created",
                                {
                                    "intent": operation["intent"],
                                    "session_id": "ses_" + "1" * 32,
                                },
                            )
                    return proof

                with patch.object(native_reply, "current_permit", side_effect=read):
                    with self.assertRaises(Denied):
                        held.consume_permit(root, wanted, operation, f.http)
                self.assertFalse(held.consume_permit(root, wanted, operation, f.http)["claimed"])

    def test_final_source_scope_uses_a_single_locked_current_attempt_view(self):
        from scripts.aggregate import consumption

        f, journal, root, held, wanted, operation, _, _ = self.permit()
        real_scope = consumption._scope
        calls = 0

        def scope(*args, **kwargs):
            nonlocal calls
            result = real_scope(*args, **kwargs)
            calls += 1
            if calls == 3:
                journal.record(operation["run_id"], "effect_attempt", {"operation": operation})
            return result

        with patch.object(consumption, "_scope", side_effect=scope):
            with self.assertRaisesRegex(Denied, "effect_attempt_changed"):
                held.consume_permit(root, wanted, operation, f.http)
        self.assertFalse(held.consume_permit(root, wanted, operation, f.http)["claimed"])

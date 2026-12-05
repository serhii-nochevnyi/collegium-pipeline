"""Exercise the actual coordinator dispatch through an opt-in guarded transport."""

import copy
import unittest
from unittest.mock import patch

import test_aggregate_consumption as base

from collegium_pipeline.domain import PolicyError, select_model
from collegium_pipeline.platform import Collegium, WorkerBinding, agent_digest
from collegium_pipeline.transport import RemoteError as PlatformRemoteError
from scripts.aggregate import worker_http
from scripts.aggregate.ledger import Denied
from scripts.aggregate.transport import RemoteError


class AggregateWorkerHttpTests(unittest.TestCase):
    fixture = base.AggregateConsumptionTests.fixture
    permit = base.AggregateConsumptionTests.permit

    def worker(self, *, fault=None):
        f, journal, root, held, wanted, operation, publish, cmd = self.permit(defer_dispatch=True)
        selection = select_model("planner")
        agent = {
            "id": "agent_service",
            "model": "openai/" + selection.model,
            "project_id": held.writer["project_id"],
            "runtime": "aranarium-aws",
            "config": {"effort": selection.effort},
        }
        binding = WorkerBinding(
            agent["id"],
            agent["project_id"],
            agent["runtime"],
            "environment_service",
            agent["model"],
            selection,
            agent_digest(agent),
        )
        posts, sessions = [], []

        class Backend:
            origin = f.http.origin
            headers = dict(f.http.headers)
            stopped = False

            def request(self, method, path, payload=None, *, headers=None):
                if method == "GET" and path == "/api/agents/" + agent["id"]:
                    if fault == "stop" and not self.stopped:
                        publish(cmd("stop"))
                        self.stopped = True
                    if (
                        fault == "agent_drift"
                        and journal.connection.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='aggregate_permit_consumptions'"
                        ).fetchone()
                    ):
                        return {**agent, "config": {"changed": True}}, {}
                    return copy.deepcopy(agent), {}
                if method == "GET" and sessions and path == "/session/" + sessions[0]["id"]:
                    if (
                        fault == "session_drift"
                        and journal.connection.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='aggregate_first_prompts'"
                        ).fetchone()
                    ):
                        return {**sessions[0], "project_id": "foreign"}, {}
                    return copy.deepcopy(sessions[0]), {}
                if method != "POST":
                    raise AssertionError((method, path))
                posts.append((path, copy.deepcopy(payload)))
                if path == "/session":
                    sessions.append(
                        {**payload, "id": "ses_service", "project_id": binding.project_id}
                    )
                    if fault == "foreign_session":
                        sessions[0]["project_id"] = "foreign"
                    if fault == "lost_session":
                        raise RemoteError("fixture lost response", unknown_outcome=True)
                    return {"id": sessions[0]["id"]}, {}
                if fault == "lost_prompt":
                    raise RemoteError("fixture lost response", unknown_outcome=True)
                return {"turn_id": "turn_service"}, {}

        self.enterContext(patch.object(worker_http, "JsonHttp", return_value=Backend()))
        http = worker_http.WorkerHttp(held, root, wanted, f.http)
        platform = Collegium(http)
        args = {
            "binding": binding,
            "selection": selection,
            "prompt": "Service dispatch",
            "execution_enabled": True,
        }
        return journal, operation["run_id"], platform, args, posts, sessions

    def test_real_dispatch_session_prompt_then_resume_has_no_extra_posts(self):
        journal, job, platform, args, posts, _ = self.worker()
        result = platform.dispatch(journal, job, journal.get(job)["version"], **args)
        self.assertEqual(result["turn_id"], "turn_service")
        self.assertEqual([p[0] for p in posts], ["/session", "/session/ses_service/prompt_async"])
        resumed = platform.resume_dispatch(journal, job, **args)
        self.assertEqual(resumed["turn_id"], result["turn_id"])
        self.assertEqual(len(posts), 2)

    def test_lost_session_or_prompt_response_never_reposts_consumed_effect(self):
        for fault in ("lost_session", "lost_prompt"):
            with self.subTest(fault=fault):
                journal, job, platform, args, posts, _ = self.worker(fault=fault)
                with self.assertRaises(PlatformRemoteError):
                    platform.dispatch(journal, job, journal.get(job)["version"], **args)
                self.assertEqual(journal.get(job)["state"], "reconciling")
                count = len(posts)
                with self.assertRaisesRegex(PolicyError, "Reconcile the launch"):
                    platform.resume_dispatch(journal, job, **args)
                self.assertEqual(len(posts), count)
                with self.assertRaises(PolicyError):
                    platform.dispatch(journal, job, journal.get(job)["version"], **args)
                path, payload = posts[-1]
                headers = (
                    {}
                    if fault == "lost_session"
                    else {"Idempotency-Key": journal.get(job)["pending_intent"]}
                )
                with self.assertRaisesRegex(Denied, "requires_reconciliation"):
                    platform.http.request("POST", path, payload, headers=headers)
                self.assertEqual(len(posts), count)
                operation = {
                    "kind": "session_create" if fault == "lost_session" else "prompt",
                    "run_id": job,
                    "intent": journal.get(job)["pending_intent"],
                }
                self.assertFalse(journal.effect_not_started(operation))

    def test_actual_foreign_session_cannot_receive_prompt(self):
        journal, job, platform, args, posts, _ = self.worker(fault="foreign_session")
        with self.assertRaisesRegex(Denied, "native_session_differ"):
            platform.dispatch(journal, job, journal.get(job)["version"], **args)
        self.assertEqual(len(posts), 1)
        self.assertTrue(
            journal.effect_not_started(
                {"kind": "prompt", "run_id": job, "intent": journal.get(job)["pending_intent"]}
            )
        )

    def test_changed_outgoing_prompt_is_refused_before_post(self):
        journal, job, platform, args, posts, _ = self.worker(fault="lost_prompt")
        with self.assertRaises(PlatformRemoteError):
            platform.dispatch(journal, job, journal.get(job)["version"], **args)
        path, payload = copy.deepcopy(posts[-1])
        payload["parts"][0]["text"] = "Other task"
        with self.assertRaisesRegex(Denied, "prompt_payload_differ"):
            platform.http.request(
                "POST",
                path,
                payload,
                headers={"Idempotency-Key": journal.get(job)["pending_intent"]},
            )
        self.assertEqual(len(posts), 2)

    def test_global_stop_blocks_actual_session_post(self):
        journal, job, platform, args, posts, _ = self.worker(fault="stop")
        with self.assertRaises(Denied):
            platform.dispatch(journal, job, journal.get(job)["version"], **args)
        self.assertEqual(posts, [])

    def test_native_agent_and_session_drift_after_claim_are_fenced_before_post(self):
        for fault in ("agent_drift", "session_drift"):
            with self.subTest(fault=fault):
                journal, job, platform, args, posts, _ = self.worker(fault=fault)
                with self.assertRaises(Denied):
                    platform.dispatch(journal, job, journal.get(job)["version"], **args)
                self.assertEqual(len(posts), 0 if fault == "agent_drift" else 1)
                operation = {
                    "kind": "session_create" if fault == "agent_drift" else "prompt",
                    "run_id": job,
                    "intent": journal.get(job)["pending_intent"],
                }
                self.assertTrue(journal.effect_not_started(operation))

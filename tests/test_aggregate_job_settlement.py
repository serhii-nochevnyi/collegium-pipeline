"""Terminal native facts -> settlement RPC/ACK -> next real worker dispatch."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import test_aggregate_admission as base
from test_aggregate_accounting import request

from collegium_pipeline.artifacts import Artifacts
from collegium_pipeline.delivery_workers import NativeJobs
from collegium_pipeline.domain import Task, select_model
from collegium_pipeline.platform import Collegium, WorkerBinding, agent_digest
from collegium_pipeline.store import CheckpointError
from scripts.aggregate import job_settlement, pool_route, state_file, worker_http
from scripts.aggregate.ledger import Denied


class AggregateJobSettlementTests(unittest.TestCase):
    fixture = base.AggregateAdmissionTests.fixture
    permit = base.AggregateAdmissionTests.permit
    setup_flow = base.AggregateAdmissionTests.setup_flow
    finish = base.AggregateAdmissionTests.finish

    def worker(self, *, refuse=False):
        f, journal, root, held, job, flow, posts = self.setup_flow(job_abandonment=refuse)
        ready = self.finish(flow, root, job, posts)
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
            "env_service",
            agent["model"],
            selection,
            agent_digest(agent),
        )
        native, worker_posts = {}, []
        previous = f.http.request.side_effect

        def http(method, path, payload=None, *, headers=None):
            if method == "GET" and path == "/api/agents/" + agent["id"]:
                if (
                    refuse
                    and journal.connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='aggregate_permit_consumptions'"
                    ).fetchone()
                ):
                    return {**agent, "config": {"changed": True}}, {}
                return copy.deepcopy(agent), {}
            if method == "POST":
                worker_posts.append(path)
                if path == "/session":
                    identity = "ses_service_" + str(len(worker_posts))
                    native["/session/" + identity] = {
                        **payload,
                        "id": identity,
                        "project_id": binding.project_id,
                    }
                    return {"id": identity}, {}
                if path.endswith("/prompt_async"):
                    session = path.removesuffix("/prompt_async")
                    turn = "turn_service_" + str(len(worker_posts))
                    native[session + "/turns/" + turn] = {
                        "id": turn,
                        "session_id": session.split("/")[-1],
                        "status": "running",
                        "finished_at": None,
                        "trace_id": "a" * 32,
                    }
                    native[session + "/runtime_events/list"] = {
                        "has_more": False,
                        "data": [
                            {
                                "type": "user.message",
                                "traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01",
                            },
                            {"type": "session.status_running", "execution_id": "exec_service"},
                            {
                                "type": "session.status_idle",
                                "execution_id": "exec_service",
                                "usage": {
                                    "input_tokens": 8,
                                    "output_tokens": 4,
                                    "cache_read_input_tokens": 3,
                                },
                            },
                        ],
                    }
                    return {"turn_id": turn}, {}
                raise AssertionError(path)
            if method == "GET" and path in native:
                return copy.deepcopy(native[path]), {}
            return previous(method, path)

        f.http.request.side_effect = http
        self.enterContext(patch.object(worker_http, "JsonHttp", return_value=f.http))
        self.enterContext(patch.object(job_settlement, "JsonHttp", return_value=f.http))
        platform = Collegium(worker_http.WorkerHttp(held, root, ready["request_digest"], f.http))
        args = {
            "binding": binding,
            "selection": selection,
            "prompt": "Service dispatch",
            "execution_enabled": True,
        }
        if refuse:
            with self.assertRaises(Denied):
                platform.dispatch(journal, job, journal.get(job)["version"], **args)
            launch = None
        else:
            launch = platform.dispatch(journal, job, journal.get(job)["version"], **args)
        return f, journal, root, job, flow, posts, worker_posts, native, launch, args

    def jobs(self, f):
        _, parts = state_file._frame(f.blob)
        return json.loads(parts["checkpoint"])["body"]["snapshot"]["authority_jobs"]

    def settle(self, flow, root):
        for _ in range(5):
            result = flow.settle_ready(root)
            if result["state"] in {"ready", "idle", "denied"}:
                return result
        self.fail(result)

    def test_terminal_usage_frees_one_slot_and_next_stage_dispatches_without_double_charge(self):
        f, journal, root, first, flow, posts, workers, native, launch, args = self.worker()
        other = request()
        other["domains"] = [
            "global",
            "project:" + flow.client.writer["project_id"],
            "repository:123",
        ]
        f.publish(f.command("reserve", request=other))
        f.publish(
            f.command("prepare_job", root=other["root"], job=str(uuid4()), stage="work", maximum=20)
        )
        native["/session/" + launch["session_id"] + "/turns/" + launch["turn_id"]].update(
            status="completed", finished_at="2026-12-03T03:00:00Z"
        )
        second = journal.admit(
            Task("text", root + ":1:implementing:0", "org/repo", "Next", "Implement"),
            journal.get(root)["config_digest"],
            purpose="delivery_worker",
        )
        folder = self.enterContext(tempfile.TemporaryDirectory())
        pool = NativeJobs({"repository": "org/repo"}, journal, f.http, Artifacts(Path(folder)))
        route = pool_route.attach(pool, flow)
        for _ in range(12):
            before = len(posts)
            route.dispatch(journal, second, journal.get(second)["version"], **args)
            self.assertLessEqual(len(posts) - before, 1)
            if len(workers) == 4:
                break
        self.assertEqual(len(workers), 4)
        first_row = next(row for row in self.jobs(f) if row[2] == first)
        self.assertEqual((int(first_row[5]), first_row[6]), (15, 3))
        before = len(posts)
        self.assertEqual(flow.settle_job(root, first)["state"], "ready")
        self.assertEqual(len(posts), before)
        usages = [
            p
            for p in posts
            if p["data"]["operation"] == "command"
            and p["data"]["request"]["command"]["operation"] == "usage"
        ]
        self.assertEqual(len(usages), 1)
        self.assertEqual(usages[0]["data"]["request"]["command"]["arguments"]["tokens"], 15)

    def test_running_turn_or_unknown_usage_retains_reservation_without_rpc(self):
        f, _, root, job, flow, posts, _, _, _, _ = self.worker()
        before = len(posts)
        result = flow.settle_ready(root)
        self.assertEqual(result["state"], "idle")
        self.assertEqual(result["waiting"][0]["job"], job)
        self.assertEqual(len(posts), before)
        self.assertEqual(next(row[6] for row in self.jobs(f) if row[2] == job), 2)

    def test_usage_read_timeout_keeps_reservation_and_allows_independent_admission(self):
        f, journal, root, first, flow, posts, workers, _, _, args = self.worker()
        previous = f.http.request.side_effect

        def timeout(method, path, *values, **kwargs):
            if method == "GET" and "/turns/" in path:
                raise job_settlement.RemoteError("fixture read timeout", unknown_outcome=True)
            return previous(method, path, *values, **kwargs)

        f.http.request.side_effect = timeout
        second = journal.admit(
            Task("text", root + ":1:implementing:0", "org/repo", "Next", "Implement"),
            journal.get(root)["config_digest"],
            purpose="delivery_worker",
        )
        folder = self.enterContext(tempfile.TemporaryDirectory())
        pool = NativeJobs({"repository": "org/repo"}, journal, f.http, Artifacts(Path(folder)))
        route = pool_route.attach(pool, flow)
        count = len(posts)
        self.assertEqual(
            route.dispatch(journal, second, journal.get(second)["version"], **args)["state"], "held"
        )
        self.assertEqual(len(posts), count + 1)
        self.assertEqual(len(workers), 2)
        self.assertEqual(next(row[6] for row in self.jobs(f) if row[2] == first), 2)

    def test_positive_before_post_refusal_settles_absent_without_worker_post(self):
        f, journal, root, job, flow, posts, workers, _, _, _ = self.worker(refuse=True)
        self.assertEqual(workers, [])
        self.assertEqual(self.settle(flow, root)["state"], "ready")
        self.assertEqual(next(row[6] for row in self.jobs(f) if row[2] == job), 4)
        absent = [
            p
            for p in posts
            if p["data"]["operation"] == "command"
            and p["data"]["request"]["command"]["operation"] == "absent_job"
        ]
        self.assertEqual(len(absent), 1)
        with self.assertRaisesRegex(CheckpointError, "permanently_abandoned"):
            journal.checkpoint(
                {
                    "kind": "session_create",
                    "run_id": job,
                    "intent": journal.get(job)["pending_intent"],
                }
            )
        self.assertEqual(workers, [])

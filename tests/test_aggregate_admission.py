"""Bounded real SDK RPC phases and opt-in core worker-pool route; no live calls."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_aggregate_consumption as base

from collegium_pipeline.artifacts import Artifacts
from collegium_pipeline.delivery import EvidenceOnly
from collegium_pipeline.delivery_workers import NativeJobs
from collegium_pipeline.domain import Task, select_model
from collegium_pipeline.platform import WorkerBinding, agent_digest
from collegium_pipeline.recovery import WriteAhead
from collegium_pipeline.store import Journal
from scripts.aggregate import (
    acks,
    admission,
    client_hold,
    client_rpc,
    pool_route,
    unsubmitted,
    worker_http,
)
from scripts.aggregate.ledger import Denied
from scripts.aggregate.transport import RemoteError


class AggregateAdmissionTests(unittest.TestCase):
    fixture = base.AggregateConsumptionTests.fixture
    permit = base.AggregateConsumptionTests.permit

    def test_ineligible_legacy_root_is_rejected_before_binding_or_checkpoint(self):
        f, journal, root, client, _, budget, _, _ = self.permit(unadmitted=True)
        journal.record(
            root, "broker_intent", {"key": "legacy", "identity": "a" * 64, "operation": "commit"}
        )
        before = tuple(journal.connection.iterdump())
        head = f.source_checkpoints.head()
        self.assertIsNone(
            journal.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='aggregate_client_binding'"
            ).fetchone()
        )
        with self.assertRaisesRegex(Denied, "legacy_root_requires_migration"):
            admission.WorkerAdmissions(client, f.http).register_root(
                root,
                budget,
                {"work": 20, "validation": 20, "review": 20},
            )
        self.assertEqual(tuple(journal.connection.iterdump()), before)
        self.assertEqual(f.source_checkpoints.head(), head)

    def setup_flow(
        self,
        *,
        lost_first=False,
        maximum=20,
        unapplied_ack=False,
        job_abandonment=False,
        first_denial=None,
    ):
        f, journal, root, held, job, budget, publish, cmd = self.permit(unadmitted=True)
        rpc_posts = []

        class Rpc:
            origin, headers = f.http.origin, dict(f.http.headers)

            def request(self, method, path, payload=None):
                if method == "GET":
                    return f.http.request(method, path)
                rpc_posts.append(copy.deepcopy(payload))
                event = payload["data"]
                if event["operation"] == "command":
                    wire = event["request"]
                    publish(
                        wire["command"],
                        wire,
                        denial_code=first_denial if len(rpc_posts) == 1 else None,
                    )
                    f.original = copy.deepcopy(f.run)
                else:
                    publish(
                        cmd("status"),
                        verified_acks=[]
                        if unapplied_ack and len(rpc_posts) == 2
                        else [acks.removal(event["ack"])],
                    )
                f.run["item"]["event"]["data"] = copy.deepcopy(event)
                f.run["ended_at"] = 30
                f.run["attempts"][-1]["ended_at"] = 30
                if lost_first and len(rpc_posts) == 1:
                    raise RemoteError("fixture committed but response lost", unknown_outcome=True)
                return {
                    "item": {**copy.deepcopy(f.run["item"]), "status": "consumed"},
                    "run": copy.deepcopy(f.run),
                }, {}

        self.enterContext(patch.object(client_rpc, "JsonHttp", return_value=Rpc()))
        flow = admission.WorkerAdmissions(held, f.http)
        flow.register_root(
            root,
            budget,
            {"work": maximum, "validation": 20, "review": 20},
            allow_job_abandonment=job_abandonment,
        )
        f.publish, f.command = publish, cmd
        return f, journal, root, held, job, flow, rpc_posts

    def finish(self, flow, root, job, posts):
        result = None
        for _ in range(12):
            before = len(posts)
            result = flow.ensure_job(root, job, "work")
            self.assertLessEqual(len(posts) - before, 1)
            if result["state"] != "held":
                return result
        self.fail(result)

    def test_reserve_prepare_submit_ack_and_repeated_ready_keep_same_identities(self):
        _, journal, root, _, job, flow, posts = self.setup_flow()
        result = self.finish(flow, root, job, posts)
        self.assertEqual(result["state"], "ready")
        self.assertFalse(result["native_grant"])
        self.assertEqual(len(posts), 6)
        before = journal.connection.execute(
            "SELECT document FROM aggregate_admission_steps ORDER BY key"
        ).fetchall()
        self.assertEqual(
            flow.ensure_job(root, job, "work")["request_digest"], result["request_digest"]
        )
        self.assertEqual(len(posts), 6)
        self.assertEqual(
            before,
            journal.connection.execute(
                "SELECT document FROM aggregate_admission_steps ORDER BY key"
            ).fetchall(),
        )

    def test_lost_rpc_response_recovers_original_request_without_repost(self):
        f, _, root, held, job, flow, posts = self.setup_flow(lost_first=True)
        self.assertEqual(flow.ensure_job(root, job, "work")["state"], "held")
        self.assertEqual(len(posts), 1)
        with self.assertRaisesRegex(Denied, "outcome_not_positive"):
            unsubmitted.retire(held, root, posts[0]["data"]["request"])
        restored = admission.WorkerAdmissions(held, f.http)
        self.assertEqual(self.finish(restored, root, job, posts)["state"], "ready")
        self.assertEqual(len(posts), 6)
        ids = [p["data"]["request"]["id"] for p in posts if p["data"]["operation"] == "command"]
        self.assertEqual(len(ids), len(set(ids)))

    def test_authority_denial_never_becomes_worker_readiness(self):
        _, _, root, _, job, flow, posts = self.setup_flow(maximum=61)
        result = self.finish(flow, root, job, posts)
        self.assertEqual(result["state"], "denied")
        self.assertEqual(len(posts), 4)
        self.assertEqual(flow.ensure_job(root, job, "work")["state"], "denied")
        self.assertEqual(len(posts), 4)

    def test_actual_pool_waits_for_admission_then_dispatches_once(self):
        f, journal, root, _, _, flow, rpc_posts = self.setup_flow()
        selection = select_model("planner")
        agent = {
            "id": "agent_service",
            "model": "openai/" + selection.model,
            "project_id": flow.client.writer["project_id"],
            "runtime": "aranarium-aws",
            "config": {
                "effort": selection.effort,
                "repositories": [{"url": "https://github.com/org/repo", "access": "read"}],
            },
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
        worker_posts, sessions = [], []

        class Workers:
            origin, headers = f.http.origin, dict(f.http.headers)

            def request(self, method, path, payload=None, *, headers=None):
                if method == "GET" and path == "/api/agents/" + agent["id"]:
                    return copy.deepcopy(agent), {}
                if method == "GET" and sessions and path == "/session/" + sessions[0]["id"]:
                    return copy.deepcopy(sessions[0]), {}
                worker_posts.append(path)
                if path == "/session":
                    sessions.append(
                        {**payload, "project_id": agent["project_id"], "id": "ses_service"}
                    )
                    return {"id": "ses_service"}, {}
                return {"turn_id": "turn_service"}, {}

        transport = Workers()
        self.enterContext(patch.object(worker_http, "JsonHttp", return_value=transport))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        pool = NativeJobs(
            {"repository": "org/repo", "execution_enabled": True},
            journal,
            transport,
            Artifacts(Path(folder)),
        )
        route = pool_route.attach(pool, flow)
        self.assertIs(pool_route.attach(pool, flow), route)
        for _ in range(10):
            before = len(rpc_posts)
            pool.execute_packet(
                root,
                "1:planning:0",
                "planning",
                "a" * 40,
                "b" * 40,
                {"service": "plan"},
                binding,
                selection,
                None,
            )
            self.assertLessEqual(len(rpc_posts) - before, 1)
            if worker_posts:
                break
        self.assertEqual(worker_posts, ["/session", "/session/ses_service/prompt_async"])
        self.assertEqual(len(rpc_posts), 6)
        job = journal.connection.execute(
            "SELECT id FROM runs WHERE source_id=?", (root + ":1:planning:0",)
        ).fetchone()[0]
        resumed = route.resume_dispatch(
            journal,
            job,
            binding=binding,
            selection=selection,
            prompt='{"service": "plan"}',
            execution_enabled=True,
        )
        self.assertEqual(resumed["turn_id"], "turn_service")
        self.assertEqual(len(worker_posts), 2)

    def test_root_policy_and_stage_changes_are_rejected(self):
        _, _, root, _, job, flow, _ = self.setup_flow()
        with self.assertRaisesRegex(Denied, "job_policy_differ"):
            flow.ensure_job(root, job, "review")

    def test_pool_rejects_prod_and_evidence_only_mode_blocks_all_admission_writes(self):
        f, journal, _, _, job, flow, posts = self.setup_flow()
        folder = self.enterContext(tempfile.TemporaryDirectory())
        artifacts = Artifacts(Path(folder))
        bad = NativeJobs(
            {"repository": "org/repo"},
            journal,
            SimpleNamespace(
                origin="https://agentic-platform.infrateam.xyz", headers=f.http.headers
            ),
            artifacts,
        )
        with self.assertRaisesRegex(Denied, "dev_access_differ"):
            pool_route.attach(bad, flow)
        pool = NativeJobs({"repository": "org/repo"}, journal, f.http, artifacts)
        route = pool_route.attach(pool, flow)
        before = route.http
        route.http = EvidenceOnly(before)
        with self.assertRaisesRegex(Denied, "evidence_only_no_dispatch"):
            route.dispatch(journal, job, journal.get(job)["version"])
        self.assertEqual(posts, [])
        route.http = before

    def test_terminal_unapplied_ack_rearms_once_then_completes(self):
        _, _, root, _, job, flow, posts = self.setup_flow(unapplied_ack=True)
        self.assertEqual(self.finish(flow, root, job, posts)["state"], "ready")
        self.assertEqual(len(posts), 7)
        self.assertNotEqual(posts[1]["data"]["ack"]["id"], posts[2]["data"]["ack"]["id"])

    def test_source_restart_retires_only_positively_unsubmitted_old_phase(self):
        f, journal, root, held, job, flow, posts = self.setup_flow()
        with patch.object(held, "submit", side_effect=RuntimeError("before preparation")):
            with self.assertRaises(RuntimeError):
                flow.ensure_job(root, job, "work")
        old = json.loads(
            journal.connection.execute(
                "SELECT document FROM aggregate_admission_steps WHERE key='reserve'"
            ).fetchone()[0]
        )
        self.assertEqual(len(posts), 0)
        journal.close()
        restarted = Journal(f.source_folder / "state/journal.sqlite3")
        self.addCleanup(restarted.close)
        writer = {**held.writer, "run_id": "run_" + "1" * 32, "attempt_id": "att_" + "2" * 32}
        native = {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")}
        restarted.before_effect = WriteAhead(
            f.source_config,
            restarted,
            f.source_folder / "state/artifacts",
            f.source_checkpoints,
            native,
        ).save
        current = client_hold.Holds(
            restarted, held.binding, held.policy, held.binding["authority"]["project_id"], writer
        )
        resumed = admission.WorkerAdmissions(current, f.http)
        self.assertEqual(self.finish(resumed, root, job, posts)["state"], "ready")
        state = restarted.connection.execute(
            "SELECT state FROM aggregate_client_requests WHERE request_digest=?",
            (old["request_digest"],),
        ).fetchone()[0]
        self.assertEqual(state, 3)
        self.assertEqual(len(posts), 6)
        with self.assertRaisesRegex(Denied, "permanently_unsubmitted"):
            current.begin(root, {**old["command"], "origin": writer}, request_id=old["request_id"])

    def test_capacity_denial_retries_bounded_new_uuid_after_verified_ack(self):
        f, _, root, _, job, flow, posts = self.setup_flow()
        flow.ensure_job(root, job, "work")
        from uuid import uuid4

        from test_aggregate_accounting import request

        other = request()
        other["domains"] = [
            "global",
            "project:" + flow.client.writer["project_id"],
            "repository:123",
        ]
        f.publish(f.command("reserve", request=other))
        occupied = [str(uuid4()), str(uuid4())]
        for identity in occupied:
            f.publish(
                f.command("prepare_job", root=other["root"], job=identity, stage="work", maximum=20)
            )
        for _ in range(8):
            result = flow.ensure_job(root, job, "work")
            if result.get("reason") == "admission_next_generation_prepared":
                break
        else:
            self.fail(result)
        f.publish(f.command("absent_job", job=occupied[0]))
        self.assertEqual(self.finish(flow, root, job, posts)["state"], "ready")
        prepares = [
            p["data"]["request"]["id"]
            for p in posts
            if p["data"]["operation"] == "command"
            and p["data"]["request"]["command"]["operation"] == "prepare_job"
        ]
        self.assertEqual(len(set(prepares)), 2)

    def test_two_independent_jobs_share_reservation_and_keep_separate_permits(self):
        _, journal, root, _, first, flow, posts = self.setup_flow()
        second = journal.admit(
            Task("text", root + ":1:planning:0", "org/repo", "job B", "plan B"),
            journal.get(root)["config_digest"],
            purpose="delivery_worker",
        )
        ready = {}
        for _ in range(16):
            for job in (first, second):
                before = len(posts)
                result = flow.ensure_job(root, job, "work")
                self.assertLessEqual(len(posts) - before, 1)
                if result["state"] == "ready":
                    ready[job] = result["request_digest"]
            if len(ready) == 2:
                break
        self.assertEqual(len(set(ready.values())), 2)
        commands = [
            p["data"]["request"]["command"]["operation"]
            for p in posts
            if p["data"]["operation"] == "command"
        ]
        self.assertEqual(commands.count("reserve"), 1)
        self.assertEqual(commands.count("prepare_job"), 2)
        self.assertEqual(commands.count("submit_job"), 2)

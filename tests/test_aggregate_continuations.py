"""Distinct paid jobs retain one session, with actual SDK receipts and turn usage."""

import copy
import json
import shlex
import tempfile
import unittest
from pathlib import Path

import test_aggregate_job_settlement as base

from collegium_pipeline.artifacts import Artifacts
from collegium_pipeline.delivery_workers import NativeJobs
from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.effort import MARKER, PROBE_COMMAND
from collegium_pipeline.platform import confirmed_pending_launch
from collegium_pipeline.store import CheckpointError
from collegium_pipeline.transport import RemoteError as PlatformRemoteError
from scripts.aggregate import pool_route
from scripts.aggregate.transport import RemoteError


class AggregateContinuationTests(unittest.TestCase):
    fixture = base.AggregateJobSettlementTests.fixture
    permit = base.AggregateJobSettlementTests.permit
    setup_flow = base.AggregateJobSettlementTests.setup_flow
    finish = base.AggregateJobSettlementTests.finish
    worker = base.AggregateJobSettlementTests.worker
    jobs = base.AggregateJobSettlementTests.jobs
    settle = base.AggregateJobSettlementTests.settle

    def prepared(self, *, lost=False, packet_factory=None):
        f, journal, root, first, flow, posts, workers, native, launch, args = self.worker()
        flow.client.continuations_enabled = True
        path = "/session/" + launch["session_id"]
        native[path]["status"] = "idle"
        native[path + "/turns/" + launch["turn_id"]].update(
            status="completed", finished_at="2026-12-03T03:00:00Z"
        )
        journal.record(first, "worker_completed", {"artifact_digest": "service-result"})
        self.assertIn(self.settle(flow, root)["state"], {"ready", "idle"})
        previous_events = copy.deepcopy(native[path + "/runtime_events/list"]["data"])
        old = f.http.request.side_effect

        def http(method, url, payload=None, *, headers=None):
            if method == "GET" and url.endswith("/runs?limit=100"):
                return {
                    "runs": [
                        copy.deepcopy(v)
                        for k, v in reversed(list(native.items()))
                        if "/turns/" in k
                    ]
                }, {}
            if method == "POST" and url.endswith("/prompt_async"):
                result, metadata = old(method, url, payload, headers=headers)
                target = url.removesuffix("/prompt_async")
                native[target + "/turns/" + result["turn_id"]]["trace_id"] = "c" * 32
                native[target + "/turns/" + result["turn_id"]]["agent_id"] = args[
                    "binding"
                ].agent_id
                events = native[target + "/runtime_events/list"]["data"]
                events[0]["traceparent"] = "00-" + "c" * 32 + "-" + "b" * 16 + "-01"
                native[target + "/runtime_events/list"]["data"] = (
                    previous_events + events if target == path else events
                )
                if lost:
                    raise RemoteError("service lost continued prompt reply", unknown_outcome=True)
                result.update(session_id=target.split("/")[-1], status="running")
                return result, metadata
            return old(method, url, payload, headers=headers)

        f.http.request.side_effect = http
        packet = packet_factory(root) if packet_factory else None
        second = journal.admit(
            Task(
                "text",
                root + ":1:implementing:0",
                "org/repo",
                "Delivery worker" if packet else "Next",
                json.dumps(packet, sort_keys=True) if packet else "Continue",
            ),
            journal.get(root)["config_digest"],
            purpose="delivery_worker",
        )
        if packet:
            journal.record(second, "job_started", {"at": 0})
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pool = NativeJobs(
            {"repository": "org/repo", "reuse_worker_sessions": True},
            journal,
            f.http,
            Artifacts(folder),
        )
        route = pool_route.attach(pool, flow)
        return (
            f,
            journal,
            root,
            first,
            second,
            flow,
            posts,
            workers,
            native,
            launch,
            route,
            {**args, "prompt": json.dumps(packet) if packet else "Continue service"},
        )

    def start(self, journal, job, route, args):
        for _ in range(16):
            result = route.dispatch(journal, job, journal.get(job)["version"], **args)
            if "turn_id" in result:
                return result
        self.fail("Continued worker never launched")

    def test_pool_continues_one_session_and_accounts_both_turns_once(self):
        f, journal, root, first, second, flow, posts, workers, native, original, route, args = (
            self.prepared()
        )
        result = self.start(journal, second, route, args)
        self.assertEqual(result["session_id"], original["session_id"])
        self.assertNotEqual(result["turn_id"], original["turn_id"])
        self.assertEqual(workers.count("/session"), 1)
        self.assertEqual(len(workers), 3)
        before = len(posts)
        sent = [
            call
            for call in f.http.request.call_args_list
            if call.args[0] == "POST" and call.args[1].endswith("/prompt_async")
        ]
        self.assertEqual(
            sent[-1].kwargs["headers"], {"Idempotency-Key": result["intent"], "Lap-Busy": "refuse"}
        )
        self.assertEqual(
            route.resume_dispatch(journal, second, **args)["turn_id"], result["turn_id"]
        )
        self.assertEqual(len(posts), before)
        self.assertEqual(len(workers), 3)
        native["/session/" + result["session_id"] + "/turns/" + result["turn_id"]].update(
            status="completed", finished_at="2026-12-03T03:01:00Z"
        )
        self.assertIn(self.settle(flow, root)["state"], {"ready", "idle"})
        rows = [r for r in self.jobs(f) if r[2] in {first, second}]
        self.assertEqual(len(rows), 2)
        self.assertEqual([(int(r[5]), r[6]) for r in rows], [(15, 3), (15, 3)])
        self.assertEqual(
            len([e for e in journal.events(root) if e["kind"] == "aggregate_permit_consumed"]), 2
        )
        self.assertFalse(any(e["kind"] == "session_created" for e in journal.events(second)))
        request = next(
            e["data"]["request"] for e in journal.events(second) if e["kind"] == "dispatch_request"
        )
        self.assertEqual(request["continuation"]["source_job"], first)

    def test_confirmed_continuation_checkpoint_failure_does_not_quarantine_or_relaunch(self):
        _, journal, _, _, second, _, _, workers, _, original, route, args = self.prepared()
        previous = journal.before_effect

        def fail_saved_launch(operation):
            if operation == {"kind": "tick", "run_id": second} and confirmed_pending_launch(
                journal, second
            ):
                raise OSError("service checkpoint unavailable after confirmed launch")
            if callable(previous):
                previous(operation)

        journal.before_effect = fail_saved_launch
        with self.assertRaises(CheckpointError):
            self.start(journal, second, route, args)
        launch = confirmed_pending_launch(journal, second)
        self.assertEqual(launch["session_id"], original["session_id"])
        self.assertNotEqual(journal.get(second)["state"], "reconciling")
        count = len(workers)
        journal.before_effect = previous
        self.assertEqual(
            route.resume_dispatch(journal, second, **args)["turn_id"], launch["turn_id"]
        )
        self.assertEqual(len(workers), count)

    def test_reused_worker_completes_from_only_its_current_prompt_and_execution(self):
        head = "a" * 40

        def packet_for(root):
            return {
                "result_schema": {
                    "schema_version": "delivery-result/v1",
                    "run_id": root,
                    "job_key": "1:implementing:0",
                    "stage": "implementing",
                    "revision": {"head": head, "base": head},
                },
                "checkout_command": "service checked checkout",
            }

        _, journal, root, _, second, _, _, workers, native, original, route, args = self.prepared(
            packet_factory=packet_for
        )
        launch = self.start(journal, second, route, args)
        self.assertEqual(launch["session_id"], original["session_id"])
        packet = json.loads(args["prompt"])
        path = "/session/" + launch["session_id"]
        result = {
            **packet["result_schema"],
            "verdict": "pass",
            "blocking_findings": [],
            "payload": {"changes": {"src/app.py": "value = 1\n"}},
        }
        native[path].update(harness_release="codex-service", harness="codex")
        native[path + "/turns/" + launch["turn_id"]].update(
            status="completed", cut_off=False, error=None, answer=json.dumps(result)
        )
        events = native[path + "/runtime_events/list"]["data"]
        user = next(
            n for n, e in enumerate(events) if e.get("traceparent", "").startswith("00-" + "c" * 32)
        )
        events[user]["content"] = [{"type": "text", "text": args["prompt"]}]
        events[user + 1]["execution_id"] = events[-1]["execution_id"] = "exec_current"
        tools = []
        probe = MARKER + json.dumps(
            [
                {
                    "pid": 1,
                    "harness": "codex",
                    "model": args["binding"].api_model,
                    "effort": args["selection"].effort,
                }
            ]
        )
        for i, (command, output) in enumerate(
            [
                (PROBE_COMMAND, probe),
                (packet["checkout_command"], "COLLEGIUM_CHECKOUT=" + json.dumps({"head": head})),
            ]
        ):
            tools.extend(
                [
                    {
                        "type": "agent.tool_use",
                        "tool_use_id": str(i),
                        "input": {"command": "/bin/bash -c " + shlex.quote(command)},
                    },
                    {
                        "type": "agent.tool_result",
                        "id": "result" + str(i),
                        "tool_use_id": str(i),
                        "is_error": False,
                        "exit_code": 0,
                        "output": output,
                    },
                ]
            )
        events[-1:-1] = tools
        count = len(workers)
        completed = route.pool.execute_packet(
            root,
            "1:implementing:0",
            "implementing",
            head,
            head,
            packet,
            args["binding"],
            args["selection"],
            packet["checkout_command"],
        )
        self.assertEqual(completed["verdict"], "pass")
        self.assertEqual(journal.get(second)["state"], "worker_completed")
        self.assertEqual(completed["runtime_evidence"]["turn_id"], launch["turn_id"])
        self.assertEqual(len(workers), count)
        self.assertEqual(
            route.pool.execute_packet(
                root,
                "1:implementing:0",
                "implementing",
                head,
                head,
                packet,
                args["binding"],
                args["selection"],
                packet["checkout_command"],
            ),
            completed,
        )
        self.assertEqual(len(workers), count)

    def test_unknown_continued_prompt_never_replaces_session_or_reposts(self):
        _, journal, _, _, second, _, _, workers, _, _, route, args = self.prepared(lost=True)
        with self.assertRaises(PlatformRemoteError):
            self.start(journal, second, route, args)
        self.assertEqual(workers.count("/session"), 1)
        self.assertEqual(len(workers), 3)
        with self.assertRaises(PolicyError):
            route.resume_dispatch(journal, second, **args)
        self.assertEqual(len(workers), 3)

    def test_busy_previous_session_uses_fresh_capacity_for_the_new_job(self):
        f, journal, root, first, second, flow, posts, workers, native, original, route, args = (
            self.prepared()
        )
        native["/session/" + original["session_id"]]["status"] = "running"
        result = self.start(journal, second, route, args)
        self.assertNotEqual(result["session_id"], original["session_id"])
        self.assertEqual(workers.count("/session"), 2)
        self.assertEqual(len(workers), 4)
        request = next(
            e["data"]["request"] for e in journal.events(second) if e["kind"] == "dispatch_request"
        )
        self.assertNotIn("continuation", request)
        sent = [
            call
            for call in f.http.request.call_args_list
            if call.args[0] == "POST" and call.args[1].endswith("/prompt_async")
        ]
        self.assertNotIn("Lap-Busy", sent[-1].kwargs["headers"])
        self.assertEqual(next(int(r[5]) for r in self.jobs(f) if r[2] == first), 15)
        self.assertEqual(
            len([e for e in journal.events(root) if e["kind"] == "aggregate_permit_consumed"]), 2
        )

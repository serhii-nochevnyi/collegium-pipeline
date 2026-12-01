"""Pinned DEV-only three-cut recovery fixture; never a product fault switch."""

import json
import os
import signal
import time
from dataclasses import asdict

from .domain import Task
from .recovery import mac

PROJECT = "prj_9b04bbed49c94de99377ca21d628799f"
REPOSITORY = "serhii-nochevnyi/collegium-pipeline"
SOURCE = "automatic-start-recovery-v1"
EXPIRES = 1796199686
FILE = "tests/test_automatic_recovery_service.py"
CONTENT = '''"""PR-only automatic controller recovery service fixture."""

import unittest


class AutomaticRecoveryServiceTests(unittest.TestCase):
    def test_service(self):
        self.assertEqual("same task".split(), ["same", "task"])
'''


def task():
    return Task(
        "text",
        SOURCE,
        REPOSITORY,
        "[Service diagnostic] Automatic start recovery without duplicate effects",
        "Authorized DEV service only. Create exactly one file "
        + FILE
        + " with exactly these contents:\n"
        + CONTENT
        + "\nNo other file may change. Plan, independent review, repository validation, "
        "one commit and one open green PR are required. "
        "The installed fixture may deliberately kill the controller child after a worker launch, "
        "commit and PR reply, before local acknowledgement. "
        "The native supervisor alone recovers. Never merge, deploy, write Jira, run PDF-review, "
        "change credentials or start other work. "
        "Do not simulate failures yourself; return the normal delivery result for your role.",
    )


def allowed(event, scope):
    return (
        time.time() < EXPIRES
        and scope["project_id"] == PROJECT
        and scope["owner"] == "aut_cd5c949c35584609b8b286ef01da9946"
        and event
        == {"action": "ticket", "operation": "start", "profile": "working", "task": asdict(task())}
    )


def install(driver, journal, root, control):
    if (
        control is None
        or driver.config.get("project_id") != PROJECT
        or driver.config.get("repository") != REPOSITORY
        or time.time() >= EXPIRES
        or json.loads(journal.get(root)["task"]) != asdict(task())
    ):
        return lambda: None

    def cut(point):
        result = control.call(
            "fault", run_id=root, native_run=control.identity["run_id"], point=point
        )
        if not result.get("first"):
            return
        value = {**control.identity, "point": point, "root": root}
        path = driver.artifacts.directory.parent / "automatic-service-loss.json"
        path.write_text(json.dumps({**value, "mac": mac(value, control.key)}))
        print("COLLEGIUM_SERVICE_LOSS=" + json.dumps(value), flush=True)
        os.kill(os.getpid(), signal.SIGKILL)

    original = driver.github.mutate

    def mutate(operation, payload):
        result = original(operation, payload)
        if operation in {"commit", "pr"}:
            cut(operation)
        return result

    driver.github.mutate = mutate

    def after_step():
        if workers_started(journal, root):
            cut("worker")

    return after_step


def workers_started(journal, root):
    return bool(
        journal.connection.execute(
            "SELECT 1 FROM events e JOIN runs r ON e.run_id=r.id "
            "WHERE r.source_id LIKE ? AND e.kind='launched' LIMIT 1",
            (root + ":%",),
        ).fetchone()
    )

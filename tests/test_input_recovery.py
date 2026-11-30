import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from collegium_pipeline.config import config_digest
from collegium_pipeline.delivery import Delivery
from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.input_recovery import recover
from collegium_pipeline.store import Journal


class InputRecoveryTests(unittest.TestCase):
    def test_empty_transport_recovery_retains_reviewed_plan_head_and_usage(self):
        c = {
            "repository": "pdffiller/qa-pdffiller-tests",
            "project_id": "p",
            "base_branch": "epic",
            "allowed_paths": ["a"],
            "recovery_store": {"owner": "aut_owner"},
        }
        task = Task("jira", "1", c["repository"], "Task", "Source context")
        with tempfile.TemporaryDirectory() as name:
            j = Journal(Path(name) / "journal.sqlite3")
            try:
                root = j.admit(task, config_digest(c))
                child = j.admit(
                    Task("text", root + ":worker", c["repository"], "Job", "Input"),
                    config_digest(c),
                    purpose="delivery_worker",
                )
                j.connection.execute("UPDATE runs SET pending_intent='intent' WHERE id=?", (child,))
                j.record(child, "launched", {"session_id": "ses_old", "turn_id": "run_old"})
                failed = {
                    "schema_version": "delivery-result/v1",
                    "job_key": "3:implementing:1",
                    "stage": "implementing",
                    "verdict": "fail",
                    "payload": {},
                }
                observation = {
                    "turn": {"status": "completed", "answer": json.dumps(failed)},
                    "session": {"status": "idle", "project_id": "p"},
                    "events": [
                        {"type": "agent.tool_use", "input": {"command": "COLLEGIUM_RUNTIME_PROBE"}},
                        {
                            "type": "session.status_idle",
                            "usage": {"input_tokens": 9, "output_tokens": 1},
                        },
                        {
                            "type": "session.status_idle",
                            "usage": {"input_tokens": 18, "output_tokens": 2},
                        },
                    ],
                }
                http = Mock()
                http.request.return_value = ({"status": "failed"}, {})
                g = Mock()
                g.ref.side_effect = lambda branch: "a" * 40 if branch == "epic" else "b" * 40
                d = Delivery(c, j, g, http, Path(name) / "artifacts", clock=lambda: 100)
                d.workers.platform.observations = Mock(return_value=observation)
                doc = {
                    "state": "implementing",
                    "cycle": 3,
                    "head": "b" * 40,
                    "base": "a" * 40,
                    "branch": "collegium/" + root,
                    "plan": {"verdict": "pass", "payload": {"plan": "reviewed"}},
                    "candidate": None,
                    "pr": None,
                    "tokens": 100,
                    "plan_attempt": 1,
                }
                d._save(root, doc)
                policy = {
                    "task_digest": task.acceptance_digest,
                    "replan": {"previous_head": "b" * 40},
                    "input_recovery": {
                        "native_run": "run_failed",
                        "session_id": "ses_old",
                        "job_key": "3:implementing:1",
                        "diagnostic_turn": "run_diag",
                    },
                }
                bad = dict(doc, candidate={"published": True})
                d._save(root, bad)
                with self.assertRaises(PolicyError):
                    recover(d, root, policy, {"run_id": "run_resume"})
                d._save(root, doc)
                recover(d, root, policy, {"run_id": "run_resume"})
                value = d._load(root)
                self.assertEqual(value["tokens"], 130)
                self.assertEqual(value["plan"], doc["plan"])
                self.assertEqual(value["head"], doc["head"])
                self.assertEqual(value["plan_attempt"], 2)
                self.assertIsNone(j.get(child)["pending_intent"])
                recover(d, root, policy, {"run_id": "run_repeat"})
                self.assertEqual(d._load(root), value)
            finally:
                j.close()

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from collegium_pipeline.broker import PRBroker
from collegium_pipeline.config import load_config
from collegium_pipeline.delivery import task_pr_description
from collegium_pipeline.domain import PolicyError, Task


class PRDescriptionTests(unittest.TestCase):
    def test_generated_context_is_bounded_and_preserves_profile_notes(self):
        task = Task("text", "fixture", "owner/repo", "<title>", "private requirement")
        doc = {
            "head": "a" * 40,
            "candidate": {
                "payload": {"changes": {"src/" + str(i): "private body" for i in range(25)}}
            },
        }
        config = {
            "validation_commands": [["python3", "-m", "unittest"]],
            "pr_description": "Owner UI verification pending",
        }
        body = task_pr_description(task, doc, config)
        self.assertIn("&lt;title&gt;", body)
        self.assertIn("5 additional paths", body)
        self.assertIn(config["pr_description"], body)
        self.assertNotIn(task.requirements, body)
        self.assertNotIn("private body", body)
        doc["candidate"]["payload"]["changes"] = {
            "src/" + str(i) + '"' * 200: "private body" for i in range(20)
        }
        config["validation_commands"] = [["printf", '"' * 500] for _ in range(20)]
        config["pr_description"] = " " * 10000 + "n" * 8000 + " " * 10000
        self.assertLess(len(task_pr_description(task, doc, config)), 65536)

    def test_profile_notes_preserve_ownership_marker_and_explicit_description(self):
        broker = object.__new__(PRBroker)
        broker.config = {
            "base_branch": "main",
            "pr_description": "UI verification: owner pending\n\nDevkit-Assist: testing",
        }
        broker.action = Mock(return_value={"number": 1})
        broker.open_pr("root", "branch", "head", "base", "fix: example")
        payload = broker.action.call_args.args[3]
        self.assertIn("<!-- collegium-run:root -->", payload["body"])
        self.assertIn("Devkit-Assist: testing", payload["body"])
        broker.open_pr("root", "branch", "head", "base", "fix: example", description="Exact proof")
        self.assertIn("Exact proof", broker.action.call_args.args[3]["body"])
        self.assertNotIn("Devkit-Assist", broker.action.call_args.args[3]["body"])

    def test_description_is_bounded_before_admission(self):
        original = json.loads(Path("config/pilot.json").read_text())
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            for value in (None, {}, " ", "x" * 8001):
                path.write_text(json.dumps({**original, "pr_description": value}))
                with self.subTest(value=type(value).__name__), self.assertRaises(PolicyError):
                    load_config(path)

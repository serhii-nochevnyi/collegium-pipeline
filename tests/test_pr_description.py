import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from collegium_pipeline.broker import PRBroker
from collegium_pipeline.config import load_config
from collegium_pipeline.domain import PolicyError


class PRDescriptionTests(unittest.TestCase):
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

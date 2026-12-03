"""Native-shaped executor fences; no native archive/grant acceptance claimed."""

import copy
import json
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from test_aggregate_accounting import policy, request
from test_aggregate_commands import command
from test_aggregate_custody import KEY, OWNER, WRITER

from scripts.aggregate import native_execution as native
from scripts.aggregate import state_file
from scripts.aggregate.ledger import Denied
from scripts.aggregate.origin import DEV


class AggregateNativeExecutionTests(unittest.TestCase):
    def fixture(self):
        config = {"project_id": OWNER["project_id"], "policy": policy(), "sources": []}
        event = {
            "action": "aggregate",
            "operation": "command",
            "request": {"id": str(uuid4()), "root": str(uuid4()), "command": command("stop")},
        }
        row = {
            "id": WRITER["automation_id"],
            "project_id": WRITER["project_id"],
            "status": "paused",
            "running_run_id": WRITER["run_id"],
            "target": {
                "kind": "script",
                "command": native.COMMAND,
                "secrets": ["project/PIPELINE_CONTROL_KEY"],
            },
        }
        code = {"current": {"version": 2, "files": {native.SETTINGS: json.dumps(config)}}}
        run = {
            "id": WRITER["run_id"],
            "automation_id": WRITER["automation_id"],
            "status": "running",
            "code_ref": "v2",
            "attempts": [
                {
                    "id": WRITER["attempt_id"],
                    "status": "running",
                    "n": 1,
                    "state_base_version": None,
                }
            ],
            "item": {"source": "manual", "event": {"type": "lap.automation.manual", "data": event}},
        }
        http = Mock(origin=DEV)

        def get(method, path):
            self.assertEqual(method, "GET")
            return copy.deepcopy(
                run if "/runs/" in path else code if path.endswith("/code") else row
            ), None

        http.request.side_effect = get
        return config, event, row, code, run, http

    def test_exact_native_identity_requires_no_write_repo_mcp_or_model_access(self):
        config, event, row, _, run, http = self.fixture()
        proof = native.current(http, config, WRITER, event)
        self.assertIsNone(proof["base_version"])
        self.assertFalse(proof["native_grant"])
        row["target"]["repositories"] = ["foreign"]
        with self.assertRaisesRegex(Denied, "not_current"):
            native.current(http, config, WRITER, event)
        row["target"].pop("repositories")
        run["attempts"][0]["id"] = "att_" + "0" * 32
        with self.assertRaisesRegex(Denied, "not_current"):
            native.current(http, config, WRITER, event)

    def test_native_base_and_loaded_file_producer_must_match(self):
        config, event, _, _, _, http = self.fixture()
        execution = native.current(http, config, WRITER, event)
        blob = state_file.prepare(
            None, config["policy"], OWNER, WRITER, KEY, command("reserve", request=request())
        )
        metadata = {
            "state": "committed_metadata",
            "version": 5,
            "producer_run": WRITER["run_id"],
            "producer_attempt": WRITER["attempt_id"],
        }
        with patch.object(native.native_state, "committed", return_value=metadata):
            with self.assertRaisesRegex(Denied, "loaded_base_is_not_current"):
                native.loaded_base(http, execution, blob, config["policy"], KEY)
            execution["base_version"] = 5
            result = native.loaded_base(http, execution, blob, config["policy"], KEY)
            self.assertEqual(result["file_sha256"], state_file.sha(blob))
            metadata["producer_attempt"] = "att_" + "0" * 32
            with self.assertRaisesRegex(Denied, "file_producer_differ"):
                native.loaded_base(http, execution, blob, config["policy"], KEY)

    def test_empty_native_history_cannot_discard_an_existing_file_or_version(self):
        config, event, _, _, _, http = self.fixture()
        execution = native.current(http, config, WRITER, event)
        with patch.object(
            native.native_state, "committed", return_value={"state": "no_committed_history"}
        ):
            native.loaded_base(http, execution, None, config["policy"], KEY)
            execution["base_version"] = 1
            with self.assertRaisesRegex(Denied, "empty_base_differ"):
                native.loaded_base(http, execution, None, config["policy"], KEY)
        with self.assertRaisesRegex(Denied, "changed_before_state_write"):
            native.unchanged({"base": 1}, {"base": 2})

"""Native-shaped entry and real process refusal; deployment is not claimed."""

import copy
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import test_aggregate_native_execution as fixtures
from test_aggregate_custody import KEY, WRITER

from scripts.aggregate import entry, state_file


class AggregateEntryTests(unittest.TestCase):
    def test_native_shaped_manual_stop_uses_only_runtime_state_and_project_key(self):
        config, _, _, _, run, http = fixtures.AggregateNativeExecutionTests().fixture()
        event = {"action": "aggregate", "operation": "stop"}
        run["item"]["event"]["data"] = copy.deepcopy(event)
        run["started_by"] = {"kind": "person", "id": "usr_" + "0" * 32}
        request = http.request.side_effect

        def get(method, path):
            if path.endswith("/state/versions"):
                self.assertEqual(method, "GET")
                return {"current": None, "versions": []}, None
            return request(method, path)

        http.request.side_effect = get
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            bundle = folder / "aggregate"
            shutil.copytree(
                Path(entry.__file__).parent, bundle, ignore=shutil.ignore_patterns("__pycache__")
            )
            (bundle / "settings.json").write_text(json.dumps(config))
            event_path = folder / "event.json"
            event_path.write_text(json.dumps({"data": event}))
            state = folder / "native-state"
            state.mkdir()
            environ = {
                "PIPELINE_CONTROL_KEY": KEY,
                "ARANARIUM_STATE_DIR": str(state),
                "LAP_AUTOMATION_ID": WRITER["automation_id"],
                "LAP_RUN_ID": WRITER["run_id"],
                "LAP_ATTEMPT_ID": WRITER["attempt_id"],
            }
            result = entry.main(bundle, environ, http, event_path)
            self.assertEqual(result["state"], "prepared")
            self.assertFalse(result["native_grant"])
            owner = {k: WRITER[k] for k in ("automation_id", "project_id")}
            blob = state_file.load(state, config["policy"], owner, KEY)
            decoded = state_file.decode(blob, config["policy"], owner, KEY)
            self.assertEqual(decoded["command"]["operation"], "stop")

    def test_missing_key_process_refuses_without_leaking_value_or_network(self):
        result = subprocess.run(
            [sys.executable, entry.__file__],
            env={"PIPELINE_CONTROL_KEY": ""},
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertEqual(json.loads(result.stderr)["outcome"], "inspect_original_authority_run")

    def test_packaged_native_transport_is_exact_hardened_existing_source(self):
        root = Path(__file__).resolve().parents[1]
        original = (root / "src/collegium_pipeline/transport.py").read_text()
        needle = '                        "curl",\n'
        self.assertEqual(original.count(needle), 1)
        expected = original.replace(
            needle,
            needle + '                        "--disable",\n'
            '                        "--proto",\n                        "=https",\n',
        )
        self.assertEqual(
            (root / "scripts/aggregate/transport.py").read_text(),
            expected,
        )

    def test_explicit_regular_package_is_present_and_invalid_event_is_refused(self):
        self.assertTrue((Path(entry.__file__).parent / "__init__.py").is_file())
        config, *_ = fixtures.AggregateNativeExecutionTests().fixture()
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            bundle = folder / "aggregate"
            shutil.copytree(
                Path(entry.__file__).parent, bundle, ignore=shutil.ignore_patterns("__pycache__")
            )
            (bundle / "settings.json").write_text(json.dumps(config))
            event = folder / "event.json"
            event.write_text("[]")
            with self.assertRaisesRegex(ValueError, "object data envelope"):
                entry.main(bundle, {"PIPELINE_CONTROL_KEY": KEY}, event_path=event)
            event.write_bytes(b" " * 16_385)
            with self.assertRaisesRegex(ValueError, "bounded envelope"):
                entry.main(bundle, {"PIPELINE_CONTROL_KEY": KEY}, event_path=event)

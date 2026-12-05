"""Native metadata checks, explicitly no archive or paid-effect authority."""

import copy
import unittest
from unittest.mock import Mock

from scripts.aggregate.ledger import Denied
from scripts.aggregate.native_state import committed
from scripts.aggregate.origin import DEV, binding_digest


class AggregateNativeStateTests(unittest.TestCase):
    def fixture(self):
        owner = {
            "id": "aut_" + "1" * 32,
            "project_id": "prj_" + "2" * 32,
            "status": "paused",
            "target": {"kind": "script"},
        }
        code = {"current": {"version": 3, "files": {"entry.py": "frozen"}}}
        attempt = "att_" + "3" * 32
        run = {
            "id": "run_" + "4" * 32,
            "automation_id": owner["id"],
            "status": "succeeded",
            "code_ref": "v3",
            "attempts": [{"id": attempt, "status": "succeeded", "ended_at": 10}],
        }
        versions = {
            "current": 2,
            "versions": [
                {
                    "version": 2,
                    "committed_at": 10,
                    "written_by_attempt": attempt,
                    "is_current": True,
                }
            ],
        }
        binding = {
            "automation_id": owner["id"],
            "project_id": owner["project_id"],
            "approved_digest": binding_digest(owner, code),
        }
        http = Mock(origin=DEV)

        def request(method, path):
            self.assertEqual(method, "GET")
            value = (
                versions
                if path.endswith("/state/versions")
                else {"runs": [{"id": run["id"]}]}
                if path.endswith("?limit=32")
                else run
                if "/runs/" in path
                else code
                if path.endswith("/code")
                else owner
            )
            return copy.deepcopy(value), None

        http.request.side_effect = request
        return http, binding, owner, code, run, versions

    def test_exact_native_committed_metadata_is_not_a_grant(self):
        http, binding, *_ = self.fixture()
        result = committed(http, binding)
        self.assertEqual(result["state"], "committed_metadata")
        self.assertEqual(result["version"], 2)
        self.assertFalse(result["native_grant"])

    def test_checkpoint_reads_export_a_recent_producer_without_changing_checkpoint(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace

        from test_checkpoint_delta import Rpc

        from collegium_pipeline.recovery import Checkpoints

        with tempfile.TemporaryDirectory() as directory:
            _, binding, _, _, _, versions = self.fixture()
            rpc = Rpc(Path(directory) / "store", project=binding["project_id"])
            rpc.row["id"] = binding["automation_id"]
            rpc.code["current"]["version"] = 3
            rpc.config["recovery_store"]["automation_id"] = binding["automation_id"]
            binding["approved_digest"] = binding_digest(rpc.row, rpc.code)

            def request(method, path, payload=None):
                if path.endswith("/state/versions"):
                    return copy.deepcopy(versions), {}
                if path.endswith("/runs?limit=32"):
                    return {"runs": copy.deepcopy(rpc.rows[:32])}, {}
                result, headers = rpc.request(method, path, payload)
                if method == "POST":
                    # Aranarium ADR0002 and job.go: every command that ran exports
                    # its state, including unchanged head/read commands. Model the
                    # platform's successful commit of that export after the actual
                    # signed recovery-store handler has completed.
                    number = len(rpc.rows)
                    row = rpc.rows[0]
                    row.update(
                        id=f"run_{number:032x}",
                        automation_id=binding["automation_id"],
                        code_ref="v3",
                        attempts=[
                            {
                                "id": f"att_{number:032x}",
                                "status": "succeeded",
                                "ended_at": number + 10,
                            }
                        ],
                    )
                    versions.update(
                        current=number,
                        versions=[
                            {
                                "version": number,
                                "committed_at": number + 10,
                                "written_by_attempt": f"att_{number:032x}",
                                "is_current": True,
                            }
                        ],
                    )
                    result["run"]["id"] = row["id"]
                return result, headers

            http = SimpleNamespace(origin=DEV, request=request)
            client = Checkpoints(rpc.config, http, rpc.key)
            value = {
                "schema_version": "checkpoint/v1",
                "identity": {"run_id": "original"},
                "config_digest": "a" * 64,
                "operation": {"kind": "tick", "run_id": "root"},
                "journal": "b3JpZ2luYWw=",
                "artifacts": {},
            }
            checkpoint = client.put(value, None)
            original_producer = rpc.rows[0]["id"]
            for _ in range(40):
                self.assertEqual(client.head()["checkpoint"], checkpoint)
            self.assertEqual(client.get(), (checkpoint, value))
            self.assertNotIn(original_producer, {r["id"] for r in rpc.rows[:32]})
            jobs = len(rpc.rows)
            proof = committed(http, binding)
            self.assertEqual(proof["producer_run"], rpc.rows[0]["id"])
            self.assertEqual(
                proof["producer_attempt"], versions["versions"][0]["written_by_attempt"]
            )
            self.assertFalse(proof["native_grant"])
            self.assertEqual(len(rpc.rows), jobs)

    def test_only_empty_history_is_initial_state(self):
        http, binding, _, _, _, versions = self.fixture()
        versions.update(current=None, versions=[])
        self.assertEqual(committed(http, binding)["state"], "no_committed_history")
        versions["current"] = 1
        with self.assertRaisesRegex(Denied, "native_state_versions_differ"):
            committed(http, binding)

    def test_rollback_and_failed_committed_producer_are_denied(self):
        http, binding, _, _, run, versions = self.fixture()
        previous = copy.deepcopy(versions["versions"][0])
        previous.update(version=1, is_current=True)
        versions["versions"][0]["is_current"] = False
        versions["versions"].append(previous)
        versions["current"] = 1
        with self.assertRaisesRegex(Denied, "rollback"):
            committed(http, binding)
        versions.update(current=2, versions=[versions["versions"][0]])
        versions["versions"][0]["is_current"] = True
        run["status"] = "failed"
        with self.assertRaisesRegex(Denied, "producer_not_successful"):
            committed(http, binding)

    def test_state_change_during_producer_observation_is_denied(self):
        http, binding, _, _, _, versions = self.fixture()
        original = http.request.side_effect

        def changed(method, path):
            result = original(method, path)
            if "/runs/" in path:
                versions["versions"][0]["committed_at"] = 11
            return result

        http.request.side_effect = changed
        with self.assertRaisesRegex(Denied, "moved_during_observation"):
            committed(http, binding)

    def test_empty_history_needs_explicit_pointer_and_stable_frozen_owner(self):
        http, binding, owner, _, _, versions = self.fixture()
        original = copy.deepcopy(versions)
        versions.clear()
        versions["versions"] = []
        with self.assertRaisesRegex(Denied, "native_state_versions_differ"):
            committed(http, binding)
        versions["current"] = None
        request = http.request.side_effect

        def moved(method, path):
            result = request(method, path)
            if path.endswith("/state/versions"):
                versions.update(copy.deepcopy(original))
            return result

        http.request.side_effect = moved
        with self.assertRaisesRegex(Denied, "moved_during_observation"):
            committed(http, binding)
        versions.update(current=None, versions=[])

        def changed_owner(method, path):
            result = request(method, path)
            if path.endswith("/state/versions"):
                owner["target"]["repositories"] = ["foreign"]
            return result

        http.request.side_effect = changed_owner
        with self.assertRaisesRegex(Denied, "native_state_owner_or_code_differ"):
            committed(http, binding)

    def test_explicit_source_pin_keeps_original_version_when_store_advances(self):
        http, binding, _, _, _, versions = self.fixture()
        original = http.request.side_effect

        def advanced(method, path):
            result = original(method, path)
            if "/runs/" in path:
                versions["current"] = 3
                versions["versions"][0]["version"] = 3
            return result

        http.request.side_effect = advanced
        result = committed(http, binding, allow_advance=True)
        self.assertEqual(result["version"], 2)
        self.assertFalse(result["native_grant"])

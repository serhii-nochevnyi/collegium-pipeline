import base64
import hashlib
import json
import unittest
import zlib
from pathlib import Path
from unittest.mock import Mock

from collegium_pipeline.candidate_artifacts import decode_candidate
from collegium_pipeline.candidate_recovery import check_receipt, failed_frame
from collegium_pipeline.delivery_workers import NativeJobs, checkout_command, validation_commands
from collegium_pipeline.domain import PolicyError, digest


class CandidateRecoveryTests(unittest.TestCase):
    def test_candidate_digest_and_failed_turn_usage_are_not_replaced_by_export(self):
        raw = json.dumps({"file.txt": "candidate"}).encode()
        candidate = {
            "schema_version": "candidate-export/v1",
            "encoding": "zlib-base64",
            "raw_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "data": base64.b64encode(zlib.compress(raw)).decode(),
        }
        self.assertEqual(decode_candidate(candidate), {"file.txt": "candidate"})
        with self.assertRaises(ValueError):
            decode_candidate({**candidate, "sha256": "0" * 64})
        observed = {
            "session": {"id": "ses_a", "project_id": "p", "status": "idle"},
            "turn": {"id": "run_a", "session_id": "ses_a", "status": "failed", "trace_id": "trace"},
            "events": [
                {"type": "user.message", "traceparent": "00-trace-123"},
                {"type": "session.status_running", "execution_id": "a"},
                {
                    "type": "session.status_idle",
                    "execution_id": "a",
                    "usage": {"input_tokens": 10, "output_tokens": 20},
                },
                {
                    "type": "session.status_idle",
                    "execution_id": "export",
                    "usage": {"input_tokens": 1, "output_tokens": 2},
                },
            ],
        }
        frame, execution = failed_frame(observed, {"session_id": "ses_a", "turn_id": "run_a"}, "p")
        self.assertEqual(execution, "a")
        self.assertEqual(
            NativeJobs({}, None, None, None)._worker_usage(frame)["observed_tokens"], 30
        )
        observed["turn"]["status"] = "completed"
        with self.assertRaises(PolicyError):
            failed_frame(observed, {"session_id": "ses_a", "turn_id": "run_a"}, "p")
        exported, _ = failed_frame(
            observed, {"session_id": "ses_a", "turn_id": "run_a"}, "p", statuses=("completed",)
        )
        self.assertEqual(
            NativeJobs({}, None, None, None)._worker_usage(exported)["observed_tokens"], 30
        )
        observed["turn"]["status"] = "failed"
        observed["session"]["status"] = "running"
        with self.assertRaises(PolicyError):
            failed_frame(observed, {"session_id": "ses_a", "turn_id": "run_a"}, "p")

    def test_precommit_receipt_requires_same_files_all_commands_and_current_code(self):
        files = {"registry-check/entry.py": "reviewed"}
        c = {
            "project_id": "p",
            "github_connection_id": "ghc_test",
            "repository": "pdffiller/qa-pdffiller-tests",
            "validation_commands": [["node", "--test"]],
        }
        policy = {
            "candidate_checker": {"automation_id": "aut_check", "files_digest": digest(files)}
        }
        row = {
            "status": "paused",
            "project_id": "p",
            "target": {
                "command": "python3 registry-check/entry.py",
                "secrets": ["project/NPM_TOKEN"],
                "repositories": [
                    {
                        "type": "github_repository",
                        "connection": "ghc_test",
                        "url": "https://github.com/" + c["repository"],
                        "access": "read",
                    }
                ],
            },
        }
        result = {
            "candidate_sha256": "sha",
            "base": "base",
            "passed": True,
            "files_unchanged": True,
            "protected_files_unchanged": True,
            "results": [{"argv": ["node", "--test"], "exit_code": 0}],
        }
        native = {
            "code_ref": "v2",
            "status": "succeeded",
            "started_by": {"kind": "person"},
            "automation_id": "aut_check",
            "output_tail": "COLLEGIUM_QA_CANDIDATE=" + json.dumps(result),
        }

        def request(method, path):
            return (
                native
                if "/runs/" in path
                else {"current": {"files": files, "version": 2}}
                if path.endswith("/code")
                else row
            ), None

        http = Mock()
        http.request.side_effect = request
        check_receipt(http, policy, c, {"sha256": "sha"}, "base", "run_check")
        with self.assertRaises(PolicyError):
            check_receipt(http, policy, c, {"sha256": "different"}, "base", "run_check")
        native["status"] = "failed"
        with self.assertRaises(PolicyError):
            check_receipt(http, policy, c, {"sha256": "sha"}, "base", "run_check")

    def test_qa_bootstrap_matches_lock_registry_without_changing_test_scope(self):
        c = json.loads(Path("config/dev/qa-pilot/mcp-pilot.json").read_text())
        original = json.loads(json.dumps(c["validation_commands"]))
        commands = validation_commands(c)
        self.assertEqual(commands[1:], original[1:])
        self.assertIn('source "$NVM_DIR/nvm.sh" --no-use', commands[0][2])
        self.assertNotIn("registry.npmjs.org", commands[0][2])
        self.assertIn("//artifactory.infrateam.xyz:443/artifactory/", commands[0][2])
        self.assertEqual(c["validation_commands"], original)
        self.assertIn('run_env["PATH"]=str(node)', checkout_command(c, "a" * 40, validate=True))

    def test_build_size_is_pinned_in_launch_and_cannot_change_on_resume(self):
        from test_platform import PlatformTests

        from collegium_pipeline.platform import Collegium

        fixture = PlatformTests()
        fixture.setUp()
        calls = []

        class Http:
            def request(self, method, path, payload=None, **kwargs):
                calls.append((method, path, payload))
                if method == "GET":
                    return fixture.agent, {}
                return ({"id": "ses_build"} if path == "/session" else {"turn_id": "run_build"}), {}

        try:
            platform = Collegium(Http())
            args = dict(
                binding=fixture.binding,
                selection=fixture.selection,
                prompt="Build",
                execution_enabled=True,
                size="large",
            )
            platform.dispatch(fixture.journal, fixture.run, 0, **args)
            self.assertEqual(next(p for m, path, p in calls if path == "/session")["size"], "large")
            request = next(
                e["data"]["request"]
                for e in fixture.journal.events(fixture.run)
                if e["kind"] == "dispatch_request"
            )
            self.assertEqual(request["size"], "large")
            with self.assertRaises(PolicyError):
                platform.resume_dispatch(fixture.journal, fixture.run, **{**args, "size": None})
            self.assertEqual(sum(m == "POST" and path == "/session" for m, path, _ in calls), 1)
        finally:
            fixture.tearDown()

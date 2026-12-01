import base64
import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from collegium_pipeline.candidate_transfer import prepare, resolve
from collegium_pipeline.domain import PolicyError, Task


class CandidateTransferTests(unittest.TestCase):
    def _export(self, root, d, allowed_paths, diff, commands):
        config = {
            "repository": "pdffiller/qa-pdffiller-tests",
            "allowed_paths": allowed_paths,
            "validation_commands": commands,
        }
        task = Task("jira", "1", config["repository"], "Task", "Source context")
        extra, contract = prepare(
            config, task, "root", "0:implementing:0", "a" * 40, directory=root
        )
        Path(extra["script_path"]).write_bytes(
            zlib.decompress(base64.b64decode(extra["script_data"]))
        )
        Path(extra["record_path"]).write_text(json.dumps({"directory": str(d)}))

        def git(argv, **kwargs):
            if argv[1:] == ["rev-parse", "HEAD"]:
                return "a" * 40
            if argv[1:] == ["remote", "get-url", "origin"]:
                return "https://github.com/" + config["repository"] + ".git"
            if argv[1:] == ["diff", "--no-renames", "--name-only", "-z", "HEAD"]:
                return "\0".join(diff.splitlines()) + "\0"
            if argv[1:] == ["ls-files", "--others", "--exclude-standard", "-z"]:
                return ""
            raise AssertionError(argv)

        guard = contract["command"].split("\n", 1)[1].rsplit("\nCOLLEGIUM_CANDIDATE", 1)[0]
        with (
            patch("subprocess.check_output", side_effect=git),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            exec(compile(guard, "guard", "exec"), {"__name__": "__main__"})
        manifest = json.loads(Path(contract["manifest"]).read_text())
        events = [
            {
                "type": "agent.tool_use",
                "tool_use_id": "export",
                "name": "Bash",
                "input": {"command": contract["command"]},
            },
            {
                "type": "agent.tool_result",
                "tool_use_id": "export",
                "is_error": False,
                "content": output.getvalue(),
            },
        ]
        paths = [contract["manifest"]] + [
            contract["part_prefix"] + str(n).zfill(3) + ".b64" for n in range(manifest["parts"])
        ]
        for n, path in enumerate(paths):
            events.extend(
                [
                    {
                        "type": "agent.tool_use",
                        "tool_use_id": "read" + str(n),
                        "name": "Read",
                        "input": {"file_path": path},
                    },
                    {
                        "type": "agent.tool_result",
                        "tool_use_id": "read" + str(n),
                        "is_error": False,
                        "content": "\n".join(
                            str(i + 1) + "\t" + line
                            for i, line in enumerate(Path(path).read_text().splitlines())
                        ),
                    },
                ]
            )
        reference = {"manifest": contract["manifest"], "sha256": manifest["sha256"]}
        return contract, events, reference, manifest

    def test_pinned_checks_transfer_real_bytes_without_model_copying(self):
        commands = [[sys.executable, "-c", "pass"]]
        with (
            tempfile.TemporaryDirectory() as name,
            tempfile.TemporaryDirectory(prefix="collegium-source-") as source,
        ):
            root = Path(name)
            d = Path(source).resolve()
            (d / "a.mjs").write_text("export const title = 'Привіт';\n")
            contract, events, reference, _ = self._export(
                root, d, ["a.mjs", "tsconfig.json"], "a.mjs", commands
            )
            files, proof = resolve({"events": events}, contract, reference, commands)
            self.assertEqual(files, {"a.mjs": (d / "a.mjs").read_text()})
            self.assertEqual(proof["results"][0]["exit_code"], 0)
            altered = copy.deepcopy(events)
            altered[0]["input"]["command"] += "\ntrue"
            with self.assertRaises(PolicyError):
                resolve({"events": altered}, contract, reference, commands)
            missing = events[:-2]
            with self.assertRaises(PolicyError):
                resolve({"events": missing}, contract, reference, commands)

    def test_nested_file_under_allowed_directory_transfers_real_bytes(self):
        commands = [[sys.executable, "-c", "pass"]]
        with (
            tempfile.TemporaryDirectory() as name,
            tempfile.TemporaryDirectory(prefix="collegium-source-") as source,
        ):
            root = Path(name)
            d = Path(source).resolve()
            nested = d / "src/pkg/nested/module.py"
            nested.parent.mkdir(parents=True)
            nested.write_text("TITLE = 'Привіт ✓'\n", encoding="utf-8")
            contract, events, reference, manifest = self._export(
                root, d, ["src/pkg/", "tests/"], "src/pkg/nested/module.py", commands
            )
            files, proof = resolve({"events": events}, contract, reference, commands)
            self.assertEqual(
                files, {"src/pkg/nested/module.py": nested.read_text(encoding="utf-8")}
            )
            self.assertEqual(proof["results"][0]["exit_code"], 0)
            self.assertEqual(manifest["schema_version"], "candidate-export/v1")

    def test_paths_outside_admitted_scope_are_rejected_before_validation_or_reads(self):
        commands = [[sys.executable, "-c", "pass"]]
        cases = {
            "outside directory": "src/other/x.py",
            "prefix lookalike": "src/pkg-evil/x.py",
            "directory name as file": "src/pkg",
            "traversal": "src/pkg/../../outside.txt",
        }
        for label, path in cases.items():
            with (
                self.subTest(label),
                tempfile.TemporaryDirectory() as name,
                tempfile.TemporaryDirectory(prefix="collegium-source-") as source,
            ):
                root = Path(name)
                d = Path(source).resolve()
                for real in ("src/other/x.py", "src/pkg-evil/x.py", "outside.txt"):
                    (d / real).parent.mkdir(parents=True, exist_ok=True)
                    (d / real).write_text("data\n")
                reads = []
                real_read = Path.read_bytes

                def spy(self, reads=reads, real_read=real_read):
                    reads.append(self)
                    return real_read(self)

                with (
                    patch("subprocess.Popen") as popen,
                    patch("pathlib.Path.read_bytes", spy),
                    self.assertRaises(AssertionError) as caught,
                ):
                    self._export(root, d, ["src/pkg/"], path, commands)
                self.assertIn("outside its admitted paths", str(caught.exception))
                popen.assert_not_called()
                self.assertFalse([r for r in reads if d in r.parents])
                self.assertEqual(list(root.glob("*.manifest.json")), [])
                self.assertEqual(list(root.glob("*.part-*")), [])

    def test_bootstrap_reads_exact_original_packet_without_model_copying(self):
        from collegium_pipeline.candidate_transfer import bootstrap

        packet = {"schema_version": "delivery-packet/v1", "instructions": ""}
        payload = "echo '" + "original input " * 10000 + "'"
        command = bootstrap(packet, payload)
        self.assertLess(len(command), 2000)
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            transcripts = home / ".claude/projects/-workspace"
            transcripts.mkdir(parents=True)
            path = transcripts / "own.jsonl"
            path.write_text(
                json.dumps({"type": "user", "message": {"content": json.dumps(packet)}}) + "\n"
            )
            body = command.split("\n", 1)[1].rsplit("\nCOLLEGIUM_INPUT", 1)[0]
            with patch("pathlib.Path.home", return_value=home), patch("subprocess.run") as run:
                exec(compile(body, "bootstrap", "exec"), {})
                run.assert_called_once_with(["bash", "-lc", payload], check=True)
            path.write_text(path.read_text().replace("original input", "altered input"))
            with patch("pathlib.Path.home", return_value=home), patch("subprocess.run") as run:
                with self.assertRaises(AssertionError):
                    exec(compile(body, "bootstrap", "exec"), {})
                run.assert_not_called()

    def test_existing_worker_replays_frozen_packet_after_instruction_update(self):
        from dataclasses import asdict

        from collegium_pipeline.candidate_transfer import replay
        from collegium_pipeline.store import Journal

        task = Task("jira", "1", "pdffiller/qa-pdffiller-tests", "Task", "Acceptance")
        with tempfile.TemporaryDirectory() as name:
            j = Journal(Path(name) / "state.sqlite3")
            try:
                root = j.admit(task, "frozen-config")
                original = {
                    "schema_version": "delivery-packet/v1",
                    "run_id": root,
                    "job_key": "0:validating:0",
                    "stage": "validating",
                    "revision": {"head": "a" * 40},
                    "task": asdict(task),
                    "allowed_paths": ["a"],
                    "result_schema": {"verdict": "pass|fail"},
                    "instructions": "original",
                    "checkout_command": "pinned checkout",
                }
                child = j.admit(
                    Task(
                        "text",
                        root + ":0:validating:0",
                        task.repository,
                        "Delivery worker",
                        json.dumps(original, sort_keys=True),
                    ),
                    "frozen-config",
                    purpose="delivery_worker",
                )
                j.record(child, "dispatch_request", {"request": {"prompt": json.dumps(original)}})
                new = {**original, "instructions": "new timeout for future jobs"}
                packet, checkout = replay(j, root, original["job_key"], task, new, "new checkout")
                self.assertEqual(packet, original)
                self.assertEqual(checkout, "pinned checkout")
                with self.assertRaises(PolicyError):
                    replay(
                        j, root, original["job_key"], task, {**new, "allowed_paths": ["other"]}, "x"
                    )
            finally:
                j.close()

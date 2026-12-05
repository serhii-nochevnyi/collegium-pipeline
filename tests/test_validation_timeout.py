"""Timeouts are authoritative environment evidence, not instructions to edit code."""

import contextlib
import copy
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_delivery
import test_epic_templates

from collegium_pipeline.delivery_workers import checkout_command
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_templates import VALIDATION_ROOT, Template


class ValidationTimeoutTests(unittest.TestCase):
    def test_non_opted_in_packets_keep_exact_f137f125_checkout_bytes(self):
        # Captured from f137f125 before this protocol was introduced. These
        # bytes are persisted inside admitted ordinary/literal worker tasks.
        expected = {
            None: "485e156788eb447d160d5904b87ac6e1d9ed36132c9b47a84f9b0aa6bb1855b8",
            240: "a4f1b2b96486901d762108204783bd08e6972c5e20c905c744f9b8d070d33c64",
        }
        for timeout, checksum in expected.items():
            config = {"repository": "owner/repo", "validation_commands": [["python3", "test.py"]]}
            if timeout is not None:
                config["validation_timeout_seconds"] = timeout
            for operation in ("validate", "prepare"):
                command = checkout_command(config, "a" * 40, **{operation: True})
                self.assertEqual(hashlib.sha256(command.encode()).hexdigest(), checksum)

    def test_pinned_checkout_distinguishes_timeout_from_program_exit_124(self):
        head = "a" * 40
        config = {"repository": "owner/repo", "validation_commands": [["python3", "test.py"]]}
        config["validation_timeout_seconds"] = 240
        config["epic_execution"] = {"validation_timeout_seconds": 240}
        command = checkout_command(config, head, validate=True)
        script = "\n".join(command.splitlines()[1:-1])
        for timed_out in [True, False]:
            with self.subTest(timed_out=timed_out), tempfile.TemporaryDirectory() as directory:

                def run(argv, timed_out=timed_out, **kwargs):
                    if argv == config["validation_commands"][0]:
                        if timed_out:
                            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
                        return subprocess.CompletedProcess(argv, 124)
                    return subprocess.CompletedProcess(argv, 0)

                with (
                    patch("tempfile.mkdtemp", return_value=directory),
                    patch("subprocess.run", side_effect=run),
                    patch("subprocess.check_output", return_value=head + "\n"),
                    contextlib.redirect_stdout(io.StringIO()) as output,
                ):
                    exec(compile(script, "<pinned-checkout>", "exec"), {})
                receipt = json.loads(output.getvalue().split("COLLEGIUM_CHECKOUT=", 1)[1])
                row = receipt["results"][0]
                self.assertEqual(row["exit_code"], 124)
                self.assertIs(row["timed_out"], timed_out)
                Path(row["log_path"]).unlink()

    def test_confirmed_validation_timeout_blocks_without_code_repair_or_new_commit(self):
        fixture = test_delivery.DeliveryTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.until("validating")
        before = fixture.driver._load(fixture.run)
        writes = copy.deepcopy(fixture.github.writes)

        def timeout(packet, observed):
            if packet["stage"] != "validating":
                return
            receipts = [
                e
                for e in observed["events"]
                if isinstance(e.get("output"), str)
                and e["output"].startswith("COLLEGIUM_CHECKOUT=")
            ]
            self.assertEqual(len(receipts), 1)
            receipt = json.loads(receipts[0]["output"].split("=", 1)[1])
            receipt["results"][0].update(exit_code=124, timed_out=True)
            receipts[0]["output"] = "COLLEGIUM_CHECKOUT=" + json.dumps(receipt)
            answer = json.loads(observed["turn"]["answer"])
            answer.update(verdict="fail", blocking_findings=["Command timed out"])
            observed["turn"]["answer"] = json.dumps(answer)

        fixture.http.mutate = timeout
        with patch.object(fixture.driver, "_repair") as repair:
            result = fixture.until("blocked")
        repair.assert_not_called()
        self.assertIn("Validation command timed out", result["reason"])
        self.assertEqual(result["head"], before["head"])
        self.assertEqual(result["candidate"], before["candidate"])
        self.assertEqual(result["repairs"], before["repairs"])
        self.assertEqual(fixture.github.writes, writes)
        self.assertTrue(result["feedback"]["commands"][0]["timed_out"])
        self.assertTrue(
            any(
                event["kind"] == "validation_timeout_blocked"
                for event in fixture.journal.events(fixture.run)
            )
        )

    def test_template_timeout_is_frozen_per_version_and_bounded_by_parent(self):
        fixture = test_epic_templates.EpicTemplateTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        parent = {**fixture.parent, "max_stage_seconds": 300}
        original_template = Template(parent, fixture.definition)
        original = original_template.profile(VALIDATION_ROOT)
        definition = copy.deepcopy(fixture.definition)
        definition["execution"]["validation_timeout_seconds"] = 240
        current = Template(parent, definition)
        self.assertEqual(current.profile(VALIDATION_ROOT)["validation_timeout_seconds"], 240)
        self.assertEqual(
            current.profile(VALIDATION_ROOT)["epic_execution"],
            {**original["epic_execution"], "validation_timeout_seconds": 240},
        )
        self.assertEqual(original_template.profile(VALIDATION_ROOT), original)
        self.assertNotEqual(current.digest, original_template.digest)
        with self.assertRaisesRegex(PolicyError, "parent ceiling"):
            Template({**parent, "validation_timeout_seconds": 120}, definition)
        with self.assertRaisesRegex(PolicyError, "parent ceiling"):
            Template({**parent, "max_stage_seconds": 239}, definition)


if __name__ == "__main__":
    unittest.main()

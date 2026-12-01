import unittest


class SetupPacketTests(unittest.TestCase):
    def test_planner_executor_and_reviewer_receive_admitted_validation_commands(self):
        from test_delivery import DeliveryTests

        fixture = DeliveryTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.until("opening_pr")
        packets = [session["packet"] for session in fixture.http.sessions.values()]
        self.assertIn("implementing", {packet["stage"] for packet in packets})
        for packet in packets:
            with self.subTest(stage=packet["stage"]):
                self.assertEqual(
                    packet["coordinator_contract"]["validation_commands"],
                    fixture.config["validation_commands"],
                )

    def test_implementation_checkout_executes_admitted_setup_before_worker_edits(self):
        import base64
        import json
        import re

        from collegium_pipeline.delivery_workers import checkout_command, configured_setup

        config = {
            "repository": "owner/repo",
            "prepare_dependencies": True,
            "validation_commands": [["bash", "-lc", "echo setup"], ["node", "test.js"]],
        }
        self.assertTrue(configured_setup(config, "implementing"))
        self.assertFalse(configured_setup(config, "planning"))
        command = checkout_command(config, "a" * 40, prepare=True)
        encoded = re.search(r"base64.b64decode\('([^']+)'\)", command)[1]
        payload = json.loads(base64.b64decode(encoded))
        self.assertEqual(payload["commands"], config["validation_commands"][:1])
        self.assertIn('"execution_path":run_env["PATH"]', command)

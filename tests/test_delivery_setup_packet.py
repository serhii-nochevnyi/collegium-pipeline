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

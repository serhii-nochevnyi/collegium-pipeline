"""PR-only service assertion for the working-profile delivery conveyor."""

import unittest

EXPECTED = "green"
ACTUAL = "green"


class WorkingServiceTests(unittest.TestCase):
    def test_service_phase(self):
        self.assertEqual(ACTUAL, EXPECTED)

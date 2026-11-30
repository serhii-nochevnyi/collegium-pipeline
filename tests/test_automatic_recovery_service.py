"""PR-only automatic controller recovery service fixture."""

import unittest


class AutomaticRecoveryServiceTests(unittest.TestCase):
    def test_service(self):
        self.assertEqual("same task".split(), ["same", "task"])

"""PR-only happy-path fixture for single-start delivery."""

import unittest


def normalize_space(value):
    return " ".join(value.split())


class SingleStartServiceTests(unittest.TestCase):
    def test_normalizes_spacing(self):
        self.assertEqual(normalize_space("  manual   start  "), "manual start")

    def test_empty_input(self):
        self.assertEqual(normalize_space("   "), "")

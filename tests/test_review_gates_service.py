"""Isolated DEV service candidate for external review gates."""

import unittest

REVIEW_STATE = "withheld"


def normalize_words(value):
    return " ".join(value.split())


class ReviewGatesServiceTests(unittest.TestCase):
    def test_normalizes_spacing(self):
        self.assertEqual(normalize_words("  one   start  "), "one start")

    def test_preserves_words(self):
        self.assertEqual(normalize_words("review gates"), "review gates")


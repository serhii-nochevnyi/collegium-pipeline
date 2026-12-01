"""Controlled DEV validation service candidate."""

import math
import unittest


def normalize_words(value):
    return " ".join(value.split())


class ServiceQualityTests(unittest.TestCase):
    def test_normalizes_spacing(self):
        self.assertEqual(normalize_words( "  validation   first  " ), "validation first")

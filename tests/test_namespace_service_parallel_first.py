"""Verify isolated dependency integration of the parallel-first namespace services."""

import unittest

from collegium_pipeline._namespace_service_parallel_first_a import VALUE as SERVICE_A_VALUE
from collegium_pipeline._namespace_service_parallel_first_b import VALUE as SERVICE_B_VALUE


class NamespaceServiceParallelFirstIntegrationTest(unittest.TestCase):
    def test_service_a_and_b_values_sum_to_forty_two(self):
        self.assertEqual(SERVICE_A_VALUE + SERVICE_B_VALUE, 42)

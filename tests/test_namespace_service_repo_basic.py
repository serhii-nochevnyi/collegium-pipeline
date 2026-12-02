"""Check that isolated namespace services A and B integrate on this branch."""

import unittest

from collegium_pipeline._namespace_service_repo_basic_a import VALUE as SERVICE_A_VALUE
from collegium_pipeline._namespace_service_repo_basic_b import VALUE as SERVICE_B_VALUE


class NamespaceServiceRepoBasicIntegrationTest(unittest.TestCase):
    def test_service_a_and_b_values_sum_to_42(self):
        self.assertEqual(SERVICE_A_VALUE + SERVICE_B_VALUE, 42)


if __name__ == "__main__":
    unittest.main()

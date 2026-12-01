import json
import unittest

from collegium_pipeline.delivery_workers import parse_result
from collegium_pipeline.domain import PolicyError


class WorkerResultEnvelopeTests(unittest.TestCase):
    def test_terminal_json_after_model_introduction_is_preserved(self):
        value = {"schema_version": "delivery-result/v1", "stage": "planning", "payload": {}}
        self.assertEqual(parse_result("Inspection complete.\n" + json.dumps(value)), value)

    def test_multiple_result_envelopes_are_refused(self):
        value = json.dumps({"schema_version": "delivery-result/v1"})
        with self.assertRaises(PolicyError):
            parse_result("Introduction\n" + value + "\n" + value)

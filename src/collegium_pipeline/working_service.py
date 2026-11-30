"""Fixed v1 working-profile service authority; never a user-selected product task."""

from .broker import changes_checked
from .credentials import DEV_SERVER
from .domain import PolicyError, digest

PATH = "tests/test_working_service.py"
SOURCE_ID = "working-ci-repair-v1"
INITIAL = (
    '"""PR-only service assertion for the working-profile delivery conveyor."""\n\n'
    'import unittest\n\nEXPECTED = "green"\nACTUAL = "red"\n\n\n'
    "class WorkingServiceTests(unittest.TestCase):\n"
    "    def test_service_phase(self):\n        self.assertEqual(ACTUAL, EXPECTED)\n"
)
REPAIRED = INITIAL.replace('ACTUAL = "red"', 'ACTUAL = "green"')


def service_config(working):
    if working["server"] != DEV_SERVER or working["execution_enabled"] or working["broker_enabled"]:
        raise PolicyError("Working service requires its disabled DEV profile")
    changes_checked({PATH: INITIAL}, working["allowed_paths"])
    return {
        **working,
        "validation_commands": [["python3", "-m", "py_compile", PATH]],
        "repair_validation_commands": working["validation_commands"],
        "service_test": {
            "initial_changes_digest": digest({PATH: INITIAL}),
            "repaired_changes_digest": digest({PATH: REPAIRED}),
            "check_name": "quality",
            "failure_signature": "AssertionError: 'red' != 'green'",
            "test_name": "test_service_phase",
        },
    }

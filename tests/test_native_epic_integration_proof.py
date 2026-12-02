"""Prove the integrated native epic docs, DEV profile and contract tests agree."""

import importlib.util
import inspect
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "native-epic-service.md"
PROFILE = ROOT / "config" / "dev" / "epic-native.json"
CONTRACT = ROOT / "tests" / "test_native_epic_profile_contract.py"


class NativeEpicIntegrationProofTests(unittest.TestCase):
    def test_operator_notes_cover_profile_and_paused_operation(self) -> None:
        self.assertTrue(DOC.is_file())
        text = " ".join(DOC.read_text(encoding="utf-8").casefold().split())
        self.assertIn("epic-native", text)
        self.assertIn("paused", text)
        self.assertIn("automation", text)

    def test_explicit_profile_declares_signed_integration(self) -> None:
        self.assertTrue(PROFILE.is_file())
        profile = json.loads(PROFILE.read_text(encoding="utf-8"))
        self.assertIsInstance(profile, dict)
        self.assertEqual(profile.get("child_merges"), "signed_integration")

    def test_profile_contract_module_is_loadable(self) -> None:
        self.assertTrue(CONTRACT.is_file())
        spec = importlib.util.spec_from_file_location(
            "_native_epic_profile_contract_proof", CONTRACT
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cases = [
            obj
            for obj in vars(module).values()
            if inspect.isclass(obj)
            and issubclass(obj, unittest.TestCase)
            and obj is not unittest.TestCase
        ]
        self.assertTrue(cases)


if __name__ == "__main__":
    unittest.main()

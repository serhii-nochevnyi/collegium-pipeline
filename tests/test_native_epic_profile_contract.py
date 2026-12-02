"""Contract tests for the explicit native epic-delivery/v2 DEV profile."""

import json
import re
import unittest
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "config" / "dev" / "epic-native.json"
INTEGRATION_PREFIX = "collegium-integration/"
AUTOMATION_ID = re.compile(r"aut_[a-f0-9]{32}")
DIGEST = re.compile(r"[a-f0-9]{64}")


class NativeEpicProfileContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        assert PROFILE.is_file(), f"missing native epic profile: {PROFILE}"
        cls.profile = json.loads(PROFILE.read_text(encoding="utf-8"))

    def test_schema_is_native_epic_delivery_v2(self) -> None:
        self.assertEqual(self.profile["schema_version"], "epic-delivery/v2")
        self.assertEqual(self.profile["strategy"], "integration_branch")

    def test_children_merge_through_signed_integration(self) -> None:
        self.assertEqual(self.profile["child_merges"], "signed_integration")

    def test_child_and_final_targets_are_reviewed_prs(self) -> None:
        for key in ("child_target", "final_target"):
            with self.subTest(key=key):
                self.assertEqual(self.profile[key], "reviewed_pr")

    def test_integration_and_final_refs_are_distinct(self) -> None:
        integration = self.profile["integration_branch"]
        final = self.profile["final_branch"]
        for name, ref in (("integration_branch", integration), ("final_branch", final)):
            with self.subTest(ref=name):
                self.assertIsInstance(ref, str)
                self.assertTrue(ref, f"{name} must be non-empty")
        self.assertNotEqual(integration, final)
        self.assertTrue(integration.startswith(INTEGRATION_PREFIX))
        suffix = integration[len(INTEGRATION_PREFIX) :]
        self.assertEqual(str(UUID(suffix)), suffix, "integration ref needs a canonical UUID")
        self.assertFalse(final.startswith(INTEGRATION_PREFIX))

    def test_quality_check_has_explicit_provider(self) -> None:
        apps = self.profile["required_check_apps"]
        self.assertIsInstance(apps, dict)
        self.assertIn("quality", apps)
        self.assertIsInstance(apps["quality"], str)
        self.assertTrue(apps["quality"], "quality needs a non-empty provider")
        self.assertEqual(
            apps,
            {"quality": "github-actions"},
            "required checks need an explicit per-check provider mapping",
        )

    def test_integration_helper_pin_is_concrete(self) -> None:
        pin = self.profile["integration_broker"]
        self.assertIsInstance(pin, dict)
        self.assertEqual(set(pin), {"automation_id", "approved_digest"})
        self.assertRegex(pin["automation_id"], r"\Aaut_[a-f0-9]{32}\Z")
        self.assertRegex(pin["approved_digest"], r"\A[a-f0-9]{64}\Z")
        self.assertIsNotNone(AUTOMATION_ID.fullmatch(pin["automation_id"]))
        self.assertIsNotNone(DIGEST.fullmatch(pin["approved_digest"]))
        for other in ("native_broker", "final_broker"):
            with self.subTest(other=other):
                self.assertNotEqual(pin, self.profile[other])


if __name__ == "__main__":
    unittest.main()

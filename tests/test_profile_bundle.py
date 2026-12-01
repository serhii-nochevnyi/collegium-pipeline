import json
import tempfile
import unittest
from pathlib import Path

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.profile_bundle import installed_file, materialize, pack, unpack


class ProfileBundleTests(unittest.TestCase):
    def test_exact_settings_survive_transport_materialization_and_operator_read(self):
        values = {
            "working-settings.json": '{"workers":{}, "title":"Привіт"}\n',
            "working-artifacts-settings.json": '{"candidate_export":true}\n',
        }
        packed = pack(values)
        self.assertEqual(unpack(packed), values)
        files = {"controller/profiles.b85": packed}
        self.assertEqual(
            installed_file(files, "controller/working-settings.json"),
            values["working-settings.json"],
        )
        self.assertEqual(
            installed_file(
                {"controller/working-settings.json": "legacy"}, "controller/working-settings.json"
            ),
            "legacy",
        )
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "profiles.b85").write_text(packed)
            materialize(root)
            materialize(root)
            self.assertEqual({name: (root / name).read_text() for name in values}, values)
            (root / "working-settings.json").write_text("{}")
            with self.assertRaisesRegex(PolicyError, "differ"):
                materialize(root)

    def test_changed_hash_or_unknown_filename_cannot_materialize_profiles(self):
        packed = json.loads(pack({"working-settings.json": "{}"}))
        packed["sha256"] = "0" * 64
        with self.assertRaisesRegex(PolicyError, "changed"):
            unpack(json.dumps(packed))
        with self.assertRaises(PolicyError):
            pack({"../settings.json": "{}"})

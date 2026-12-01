"""Credentials must stay bound to the chosen DEV or PROD origin."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collegium_pipeline.credentials import DEV_SERVER, SERVER, local_platform
from collegium_pipeline.domain import PolicyError


class CredentialOriginTests(unittest.TestCase):
    def test_environment_key_cannot_cross_origins(self):
        with patch.dict(os.environ, {"LAP_API_KEY": "dev-only", "LAP_SERVER": DEV_SERVER}):
            self.assertEqual(local_platform(server=DEV_SERVER).origin, DEV_SERVER)
            with self.assertRaises(PolicyError):
                local_platform()
        with patch.dict(os.environ, {"LAP_API_KEY": "unbound", "LAP_SERVER": ""}):
            with self.assertRaises(PolicyError):
                local_platform(server=DEV_SERVER)

    def test_local_credentials_select_exact_origin_and_require_private_file(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = home / ".config/lap/config.json"
            config.parent.mkdir(parents=True)
            config.write_text(
                json.dumps(
                    {"envs": {SERVER: {"key": "prod-only"}, DEV_SERVER: {"key": "dev-only"}}}
                )
            )
            config.chmod(0o600)
            with (
                patch.dict(os.environ, {"LAP_API_KEY": ""}),
                patch("pathlib.Path.home", return_value=home),
            ):
                self.assertEqual(local_platform().headers["X-Api-Key"], "prod-only")
                self.assertEqual(local_platform(server=DEV_SERVER).headers["X-Api-Key"], "dev-only")
                config.chmod(0o644)
                with self.assertRaises(PolicyError):
                    local_platform(server=DEV_SERVER)

    def test_unapproved_origin_is_rejected_before_resolving_secrets(self):
        with self.assertRaises(PolicyError):
            local_platform(server="https://another.invalid")

"""The manual validation scripts use the shipped authentication checks."""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class ChronicleValidationEntrypointsTest(unittest.TestCase):
    def test_manual_validations_use_the_server_auth_smoke(self):
        for name in ("chronicle-smoke.sh", "chronicle-production-like-validation.sh"):
            with self.subTest(script=name):
                script = (ROOT / "scripts" / name).read_text(encoding="utf-8")
                self.assertNotIn("check-sso-drift.sh", script)
                self.assertIn("./scripts/chronicle-server-auth-smoke.sh", script)

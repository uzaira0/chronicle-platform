"""Grype accepts only the reviewed, unexpired compiler exceptions."""

import unittest
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPILER = "/chronicle-web/node_modules/@typescript/typescript-linux-x64/lib/tsc"
APPROVED = {
    **dict.fromkeys((4970, 5026, 5942, 5972, 6088, 6089, 6090, 6603, 6604, 6605, 6607, 6608,
                     6609, 6610, 6611, 6612, 6613, 6617), ("^stdlib$", "go1.26.4")),
    **dict.fromkeys((5970, 6629), ("^golang[.]org/x/text$", "v0.38.0")),
}


class ScannerExceptionsTest(unittest.TestCase):
    def test_grype_ignores_are_scoped_and_unexpired(self):
        config = yaml.safe_load((ROOT / ".grype.yaml").read_text())
        rules = config.get("ignore", [])
        self.assertIsInstance(rules, list)
        approved = {f"GO-2026-{number}": package for number, package in APPROVED.items()}
        self.assertEqual(len(rules), len({rule["vulnerability"] for rule in rules}))
        for rule in rules:
            identifier = rule["vulnerability"]
            with self.subTest(vulnerability=identifier):
                self.assertEqual({"vulnerability", "reason", "package"}, set(rule))
                self.assertIn(identifier, approved)
                name, version = approved[identifier]
                self.assertEqual({"name": name, "version": version, "type": "go-module", "location": COMPILER},
                                 rule["package"])
                expiry, separator, explanation = rule["reason"].partition(". ")
                self.assertTrue(separator and expiry.startswith("Expires ") and explanation)
                self.assertLessEqual(datetime.now(timezone.utc).date(), date.fromisoformat(expiry.removeprefix("Expires ")),
                                     f"{identifier}: remove or review the expired Grype waiver")


if __name__ == "__main__":
    unittest.main()

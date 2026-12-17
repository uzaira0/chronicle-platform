"""Storage review inventory integrity, independent of the private archive."""
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("acceptance", ROOT / "scripts/check-storage-acceptance.py")
acceptance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acceptance)


class StorageAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.lines = acceptance.LEDGER.read_text().splitlines()

    def test_inventory_matches_original_requirements(self):
        rows, _ = acceptance.validate(self.lines)
        acceptance.check_baseline(rows)

    def test_missing_or_duplicate_id(self):
        with self.assertRaisesRegex(ValueError, "counts changed"):
            acceptance.validate(self.lines[:-1])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            acceptance.validate(self.lines + self.lines[1:2])

    def test_equal_count_substitution(self):
        lines = [line.replace("hazard\tMRG-16\t", "hazard\tMRG-17\t") for line in self.lines]
        rows, _ = acceptance.validate(lines)
        with self.assertRaisesRegex(ValueError, "requirement IDs"):
            acceptance.check_baseline(rows)

    def test_result_requires_evidence(self):
        for evidence in ("-", "missing-report.md", "docs/handoff/storage-acceptance.tsv"):
            line = self.lines[1].rsplit("\t", 2)[0] + "\tpassed\t" + evidence
            with self.subTest(evidence=evidence), self.assertRaisesRegex(ValueError, "evidence file"):
                acceptance.validate([self.lines[0], line])

    def test_exclusions_require_predecessor_and_evidence(self):
        rows = [line for line in self.lines if "\texcluded\t" in line]
        expected = {("hazard", name) for name in acceptance.PREDECESSOR_HAZARDS}
        expected.add(("disk", "S14"))
        self.assertEqual({tuple(line.split("\t")[:2]) for line in rows}, expected)
        update = next(row for row in rows if row.startswith("disk\tS14\t"))
        with self.assertRaisesRegex(ValueError, "invalid status"):
            acceptance.validate([self.lines[0], update.replace("S14", "S17")])
        with self.assertRaisesRegex(ValueError, "invalid status"):
            acceptance.validate([self.lines[0], rows[0].replace(rows[0].split("\t")[1], "OPS-26")])
        with self.assertRaisesRegex(ValueError, "evidence file"):
            acceptance.validate([self.lines[0], rows[0].rsplit("\t", 1)[0] + "\t-"])

    def test_historical_reference_cannot_pass(self):
        line = next(line for line in self.lines if line.startswith("reference\t"))
        with self.assertRaisesRegex(ValueError, "invalid status"):
            acceptance.validate([self.lines[0], line.replace("\treference\t", "\tpassed\t")])


if __name__ == "__main__":
    unittest.main()

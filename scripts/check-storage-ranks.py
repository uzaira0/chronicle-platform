#!/usr/bin/env python3
"""Exercise the clients' SQLite pressure selectors offline, independent of working directory.

2026-12-15: python3 -IBO scripts/check-storage-ranks.py
Android 1–29 (116 accepted items) and iOS 1–8 (32) use two ages per policy.
Questionnaire exclusion and combined usage classification are source checks.
The fixture supplies ranks and policy flags. It does not run native clients, test
device pressure or prove crash recovery. The native tests in the handoff cover operational rows separately.
"""

import csv
import json
import re
import sqlite3
import unittest
from pathlib import Path

LEDGER = Path("docs/handoff/storage-acceptance.tsv")
ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "chronicle/collection-base"
APP = ROOT / "chronicle/app/src/main/java/com/openlattice/chronicle"
IOS = ROOT / "chronicle-ios/chronicle"
MODELS = ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/collection"
ANDROID = (APP / "services/upload/BackupHolds.kt").read_text()
SWIFT = (IOS / "ScreenTime/QueueJournal.swift").read_text()
SOURCES = (MODELS / "AndroidCollectionSource.kt").read_text()
NAMES = dict(re.findall(r'\n    (\w+)\(\s+id = "(\w+)"', SOURCES))
ORDER = [NAMES[n] for n in re.findall(r"\w+", ANDROID.split("val releaseOrder = listOf(")[1].split(")")[0])]
with (ROOT / LEDGER).open() as ledger:
    RANK = {
        r["id"]: r["subject"].split()[0]
        for r in csv.DictReader(ledger, delimiter="\t")
        if r["group"] == "rank"
    }


def android_candidates(db):
    held = ANDROID.split('BACKUP_DECISION_HELD = """')[1].split('"""')[0]
    held = held.replace("$UNKNOWN_DECISION_PREFIX", "unknown-decision:")
    query = (
        ANDROID.split('val keys = sql.query("""')[1].split('"""')[0].replace("$BACKUP_DECISION_HELD", held)
    )
    keys = dict(db.execute("SELECT rowid,item FROM backup_payload"))
    return [keys[int(rowid)] for (rowid,) in db.execute(query, (1, 256))]


def android_row(db, key, rank, seq, required, accepted="mark"):
    db.execute(
        "INSERT INTO backup_payload VALUES(?,?,?,?,0,'x',NULL,NULL,x'00')", (key, ORDER[rank - 1], rank, seq)
    )
    db.execute(
        """INSERT INTO backup_copy(item,destination,required,lineage,accepted,queueKey)
                   VALUES(?,'peer',?,'L',?,?)""",
        (key, required, accepted, key),
    )


def reverse_rows(count):
    # Required first and rank descending. Lexicographic ID order also opposes capture order.
    seq = 0
    for rank in range(count, 0, -1):
        for required in (1, 0):
            for age in (1, 0):
                seq += 1
                yield rank, required, seq, f"{rank}-{required}-{age}"


class PressureTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)

    def android_schema(self):
        schema = BASE / "schemas/com.openlattice.chronicle.storage.ChronicleDb/10.json"
        for e in json.loads(schema.read_text())["database"]["entities"]:
            if e["tableName"] in {
                "backup_payload",
                "backup_copy",
                "backup_status",
                "capture_order",
                "lifecycle_state",
            }:
                self.db.execute(e["createSql"].replace("${TABLE_NAME}", e["tableName"]))
        self.db.execute("INSERT INTO backup_status VALUES ('peer','L',NULL,0,0)")

    def test_android_pressure(self):
        self.android_schema()
        self.assertEqual(ORDER, [RANK[f"android-{i}"] for i in range(1, 30)])
        expected = []
        for rank, required, seq, key in reverse_rows(29):
            android_row(self.db, key, rank, seq, required)
            expected.append((2 if rank == 29 else required, rank, seq, key))
        android_row(self.db, "pending", 1, 0, 0, None)
        self.assertEqual(android_candidates(self.db), [r[-1] for r in sorted(expected)])

    def test_prior_android_acknowledgments_follow_diagnostics(self):
        # Existing holds use rank 29 for both kinds. An older ACK must still go last.
        self.android_schema()
        android_row(self.db, "ACK:old", 29, 1, 1)
        android_row(self.db, "DIAGNOSTICS:new", 29, 2, 1)
        android_row(self.db, "usage", 28, 3, 1)
        self.assertEqual(android_candidates(self.db), ["usage", "DIAGNOSTICS:new", "ACK:old"])

    def test_questionnaire_is_only_a_reminder(self):
        self.assertEqual(RANK["android-unranked"], NAMES["QUESTIONNAIRE"])
        q = SOURCES.split("    QUESTIONNAIRE(")[1].split("\n    ),")[0]
        for field in ("uploadPath", "requestSchema", "table", "exportType", "sensorType"):
            self.assertIn(field + " = null", q)
        queue = BASE / "src/main/java/com/openlattice/chronicle/storage/UploadQueueTable.kt"
        self.assertNotIn("QUESTIONNAIRE", queue.read_text())
        self.assertNotIn(NAMES["QUESTIONNAIRE"], ORDER)

    def test_indivisible_usage_sources(self):
        # Static checks for the production mapping and U11 maximum-rank rule.
        shared = (APP / "collection/state/SharedUsagePolicyEraser.kt").read_text()
        self.assertIn(
            "listOf(USAGE_EVENTS, DEVICE_LIFECYCLE, USER_IDENTIFICATION, USAGE_EVENTS_ACTIVITY_CLASS)",
            ANDROID,
        )
        self.assertIn("!= SharedUsageDisposition.KEEP", ANDROID)
        self.assertIn("if (lifecycle) SharedUsageDisposition.KEEP else SharedUsageDisposition.ERASE", shared)
        self.assertIn("if (lifecycle) SharedUsageDisposition.ERASE else SharedUsageDisposition.KEEP", shared)
        self.assertIn(
            "if (!lifecycle && event.activityClass != null) SharedUsageDisposition.REDACT_ACTIVITY_CLASS",
            shared,
        )
        self.assertIn("if (event.user.isNotEmpty()) SharedUsageDisposition.REDACT_USER", shared)
        self.assertIn("modules.any { !explicitlyOptional(it, version) }", ANDROID)
        self.assertIn("modules.maxOf { releaseOrder.indexOf(it)", ANDROID)
        for components, rank in [
            (("USER_IDENTIFICATION", "DEVICE_LIFECYCLE"), 26),
            (("USER_IDENTIFICATION", "USAGE_EVENTS"), 28),
            (("USAGE_EVENTS_ACTIVITY_CLASS", "USAGE_EVENTS"), 28),
            (("USER_IDENTIFICATION", "USAGE_EVENTS_ACTIVITY_CLASS", "USAGE_EVENTS"), 28),
        ]:
            self.assertEqual(max(ORDER.index(NAMES[c]) + 1 for c in components), rank)

    def test_ios_pressure_and_retained_evidence(self):
        cases = dict(
            re.findall(
                r'case (\w+) = "(ios_\w+)"', (IOS / "Generated/ChronicleDomainContracts.swift").read_text()
            )
        )
        order = [
            cases[n]
            for n in re.findall(r"\.(\w+)", SWIFT.split("let order: [IosSource] = [")[1].split("]")[0])
        ]
        self.assertEqual(order, [RANK[f"ios-{i}"] for i in range(1, 9)])
        self.assertEqual(set(cases.values()), set(order))
        db = self.db
        db.execute("PRAGMA foreign_keys=ON")
        ddl = "CREATE TABLE IF NOT EXISTS captures("
        # Exactly the checked-in Swift schema in a disposable SQLite database.
        # nosemgrep: sql-interpolation-python
        db.executescript(ddl + SWIFT.split(ddl)[1].split('"""')[0])
        db.execute("CREATE TEMP TABLE current(source,peer,revision INTEGER)")
        expected = []
        for rank, required, seq, key in reverse_rows(8):
            source = order[rank - 1]
            db.execute("INSERT INTO captures VALUES(?,?,?,0,'held','x')", (seq, source, key))
            db.execute("INSERT INTO copies VALUES(?,?,'peer','L','mark')", (source, key))
            if not required:
                db.execute("INSERT INTO optional VALUES(?,?,'peer',1)", (source, key))
            expected.append((required, rank, seq, key))
        db.executemany("INSERT INTO current VALUES(?,'peer',1)", [(s,) for s in order])
        db.execute("INSERT INTO decision_receipts VALUES('peer',1,1,'synthetic')")
        for state in ("pending", "lost", "retry"):
            db.execute("INSERT INTO captures(source,id,state) VALUES(?,?,?)", (order[0], state, state))
            db.execute("INSERT INTO copies VALUES(?,?,'peer','L','mark')", (order[0], state))
        query = SWIFT.split("let candidate = try db.query(")[1].split('"""')[1]
        query = query.replace(r"\(rank)", " ".join(f"WHEN '{s}' THEN {i}" for i, s in enumerate(order)))
        release = SWIFT.split("func release(_ predicate:")[1].split('"""')[1]
        release = release.replace(r"\(predicate)", "c.source=? AND c.id=?")
        for _, _, _, key in sorted(expected):
            row = db.execute(query).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[1], key)
            db.execute(release, row)
            db.execute("DELETE FROM captures WHERE source=? AND id=?", row)
        self.assertIsNone(db.execute(query).fetchone())
        self.assertEqual(db.execute("SELECT sum(released_unconfirmed) FROM release_spans").fetchone(), (32,))
        self.assertEqual(
            dict(db.execute("SELECT state,records FROM capture_counts")), {"lost": 1, "retry": 1}
        )
        self.assertEqual(db.execute("SELECT token FROM decision_receipts").fetchall(), [("synthetic",)])
        self.assertEqual(
            sorted(r[0] for r in db.execute("SELECT state FROM captures")), ["lost", "pending", "retry"]
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)

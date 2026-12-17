"""Run with the bench Python: python -I test_logical_restore.py (local synthetic pg_tde only)."""

import copy
import json
import subprocess
import sys
import time
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import capdrive as drive

ADMIN = "fixture_admin"
APP = "fixture_app"
IMPORTER = "fixture_restore"
DB = "fixture"
CLOSED = ("public.closed_1", "public.closed_2")
SEED = """
CREATE TABLE subjects (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY);
CREATE TABLE samples (subject bigint REFERENCES subjects, day int, payload text,
    PRIMARY KEY (subject, day)) PARTITION BY RANGE (day);
CREATE TABLE closed_1 PARTITION OF samples FOR VALUES FROM (0) TO (7);
CREATE TABLE closed_2 PARTITION OF samples FOR VALUES FROM (7) TO (14);
CREATE TABLE open_week PARTITION OF samples FOR VALUES FROM (14) TO (21);
CREATE INDEX samples_day ON samples (day);
CREATE INDEX subjects_secondary ON subjects (id);
CREATE TABLE consent_cursor (seq integer PRIMARY KEY);
INSERT INTO subjects DEFAULT VALUES;
INSERT INTO subjects DEFAULT VALUES;
INSERT INTO samples SELECT 1, day, string_agg(md5(n::text), '') FROM generate_series(1, 250) n
  CROSS JOIN (VALUES (1), (8), (15)) days(day) GROUP BY day;
INSERT INTO samples VALUES (2, 2, 'purged after backup');
INSERT INTO consent_cursor VALUES (10);
"""


def psql(container, sql, role=ADMIN, snapshot=None):
    return drive.psql(sql, DB, container=container, role=role, snapshot=snapshot)


@contextmanager
def cluster():
    """A private PostgreSQL instance with no mounted source data or network listener."""
    container = "capacity-restore-test-" + uuid.uuid4().hex[:12]
    drive.sh(["docker", "run", "--rm", "-d", "--name", container, "--network", "none", "--memory", "512m",
              "-e", f"POSTGRES_USER={ADMIN}", "-e", f"POSTGRES_DB={DB}", "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
              "-e", "POSTGRES_INITDB_ARGS=--no-sync --auth-local=trust", drive.IMG, "postgres",
              "-c", "shared_preload_libraries=pg_tde", "-c", "pg_tde.enforce_encryption=on"], timeout=30)
    try:
        deadline = time.monotonic() + 30
        while True:
            ready = drive.sh(["docker", "exec", container, "psql", "-XqAt", "-h", "127.0.0.1", "-U", ADMIN,
                              "-d", DB, "-c", "SELECT 1"], check=False, timeout=10)
            if ready.returncode == 0:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("isolated PostgreSQL did not start")
            time.sleep(0.2)
        psql(container, "CREATE EXTENSION pg_tde")
        psql(container, f"CREATE ROLE {APP} LOGIN")
        key = container.replace("-", "_")
        psql(container, f"SELECT pg_tde_add_database_key_provider_file('fixture', '/data/db/{key}.per')")
        psql(container, f"SELECT pg_tde_create_key_using_database_key_provider('{key}', 'fixture')")
        psql(container, f"SELECT pg_tde_set_key_using_database_key_provider('{key}', 'fixture')")
        psql(container, f"ALTER DATABASE {DB} SET default_table_access_method = tde_heap")
        yield container
    finally:
        drive.sh(["docker", "stop", "--time", "2", container], timeout=60)


def snapshot_archives(source, snapshot):
    flags = ["docker", "exec", source, "pg_dump", "-U", ADMIN, "-d", DB, "-Fc", f"--snapshot={snapshot}"]
    daily = subprocess.check_output(flags + [f"--exclude-table-data={table}" for table in CLOSED], timeout=30)
    return [daily] + [subprocess.check_output(flags + [f"--table={table}"], timeout=30) for table in CLOSED]


def backup(source):
    args = ["docker", "exec", "-i", source, "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-U", ADMIN, "-d", DB]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as transaction:
        transaction.stdin.write("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\nSELECT pg_export_snapshot();\n")
        transaction.stdin.flush()
        snapshot = transaction.stdout.readline().strip()
        try:
            return (drive.restore_manifest(DB, container=source, role=ADMIN, snapshot=snapshot),
                    snapshot_archives(source, snapshot))
        finally:
            transaction.stdin.close()


class LogicalRestoreTests(unittest.TestCase):
    def test_persisted_manifest_is_checked_before_database_access(self):
        source = {"inventory": [["public.sample", "r", None, [], True, False, True]],
                  "fingerprints": {"public.sample": (0, "a" * 64)}}
        expected = json.loads(json.dumps(source))
        with patch.object(drive, "restore_manifest", return_value=source) as target:
            check = drive.verify_restore(expected, DB)
            self.assertTrue(check["verified"], check)
            target.assert_called_once()

        malformed = []
        for value in ([True, "a" * 64], [-1, "a" * 64], [0, "short"], {"rows": 0}):
            altered = copy.deepcopy(expected)
            altered["fingerprints"]["public.sample"] = value
            malformed.append(altered)
        duplicate = copy.deepcopy(expected)
        duplicate["inventory"].append(duplicate["inventory"][0])
        malformed.append(duplicate)
        wrong_flag = copy.deepcopy(expected)
        wrong_flag["inventory"][0][4] = 1
        malformed.append(wrong_flag)
        with patch.object(drive, "restore_manifest") as target:
            for candidate in malformed:
                with self.subTest(candidate=candidate), self.assertRaisesRegex(ValueError, "invalid restore manifest"):
                    drive.verify_restore(candidate, DB)
            target.assert_not_called()

    def restore(self, target, manifest, archives):
        self.assertEqual("on|tde_heap", psql(target, drive.RESTORE_SETTINGS_SQL, APP))
        with self.assertRaisesRegex(RuntimeError, "permission denied"):
            psql(target, "SET pg_tde.enforce_encryption = off", APP)
        psql(target, f"CREATE ROLE {IMPORTER} LOGIN SUPERUSER")
        for i, archive in enumerate(archives):
            path = f"/data/db/archive-{i}.dump"
            subprocess.run(["docker", "exec", "-i", target, "tee", path], input=archive,
                           stdout=subprocess.DEVNULL, check=True, timeout=30)
            result = drive.import_archive(DB, path, container=target, role=IMPORTER, data_only=i > 0,
                                          options=("--no-owner",))
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertNotRegex(result.stderr, r"(?im)^(?:pg_restore: )?error:")
            self.assertEqual("on|tde_heap", psql(target, drive.RESTORE_SETTINGS_SQL, APP))
        psql(target, f"REASSIGN OWNED BY {IMPORTER} TO {APP}; DROP ROLE {IMPORTER}")
        self.assertEqual("f", psql(target, f"SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = '{IMPORTER}')"))
        self.assertEqual("on|tde_heap", psql(target, drive.RESTORE_SETTINGS_SQL, APP))
        check = drive.verify_restore(manifest, DB, container=target, role=ADMIN)
        self.assertTrue(check["verified"], check)
        self.assertGreater(check["toast_relations_checked"], 0)
        return check

    def test_split_restore_and_reject_incomplete_targets(self):
        with cluster() as source:
            psql(source, SEED)
            source_key = psql(source, "SELECT key_name FROM pg_tde_key_info()")
            manifest, archives = backup(source)
            with cluster() as target:
                key = psql(target, "SELECT key_name FROM pg_tde_key_info()")
                self.assertNotEqual(source_key, key)
                self.restore(target, manifest, archives)
                self.assertEqual("4", psql(source, "SELECT count(*) FROM samples"))
            # The new-host case has only the backup set. The source cluster is destroyed first.
        manifest = json.loads(json.dumps(manifest))
        with cluster() as target:
            self.assertNotIn(psql(target, "SELECT key_name FROM pg_tde_key_info()"), (source_key, key))
            check = self.restore(target, manifest, archives)
            print(f"same-host and simulated new-host imports: {check['expected_relations']} relations, "
                  f"{check['relations_checked']} with storage, {check['toast_relations_checked']} TOAST", flush=True)
            psql(target, "DROP INDEX subjects_secondary")
            check = drive.verify_restore(manifest, DB, container=target, role=ADMIN)
            self.assertFalse(check["verified"])
            self.assertEqual([], check["fingerprints_differ"])
            self.assertIn("public.subjects_secondary", check["missing_relations"])
            psql(target, "CREATE INDEX subjects_secondary ON subjects (id)")

            # Force SQL to return NULL or false for an otherwise-present stored relation.
            for status in ("NULL", "false"):
                sql = drive.RELATION_INVENTORY_SQL.replace("public.pg_tde_is_encrypted(oid)",
                    f"(CASE WHEN oid = 'public.subjects_secondary'::regclass THEN {status} ELSE public.pg_tde_is_encrypted(oid) END)")
                with self.subTest(status=status), patch.object(drive, "RELATION_INVENTORY_SQL", sql):
                    check = drive.verify_restore(manifest, DB, container=target, role=ADMIN)
                    self.assertFalse(check["verified"])
                    self.assertEqual(["public.subjects_secondary"], check["plain_relations"])

            psql(target, "UPDATE samples SET payload = 'tampered' WHERE subject = 2")
            check = drive.verify_restore(manifest, DB, container=target, role=ADMIN)
            self.assertFalse(check["verified"])
            self.assertEqual(["public.samples"], check["fingerprints_differ"])


if __name__ == "__main__":
    unittest.main()

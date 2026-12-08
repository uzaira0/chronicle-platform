"""Synthetic database rows through the alternate deployment scripts' actual publication and retention paths."""
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class BackupClockTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", ROW="first", TZ="America/Santiago")
        self.stub("date", 'case "$*" in *+%Y%m%dT%H%M%SZ) echo 20270404T023000Z;; '
                  '*+%Y%m%d_%H%M%S) echo 20270403_233000;; *) exec "$REAL_DATE" "$@";; esac')
        # The deployment scripts run in GNU/Linux containers. Homebrew installs
        # the same utilities with g-prefixed names on macOS developer hosts.
        for name in ("ln", "mv", "stat", "readlink", "sha256sum"):
            if shutil.which("g" + name):
                (self.bin / name).symlink_to(shutil.which("g" + name))
        self.env["REAL_DATE"] = shutil.which("gdate") or shutil.which("date")

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
        path.chmod(0o755)

    def bash(self, args, **env):
        return subprocess.run(["bash", *args], env={**self.env, **env}, text=True,
                              capture_output=True, timeout=20)

    def success(self, args, **env):
        result = self.bash(args, **env)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def assert_busy(self, lock_path, args, **env):
        with lock_path.open("a+") as holder, lock_path.open("r") as other:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.bash(args, **env)
            self.assertNotEqual(0, result.returncode, result.stdout)
            self.assertIn("backup lock", result.stderr)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def legacy_entrypoint(self, name, metrics):
        # The drills source these beside themselves.
        for helper in ("backup-format.sh", "restore-privileges.sh", "drill-privileges.sh"):
            shutil.copy2(ROOT / "docker" / helper, self.root)
        script = self.root / name
        source = (ROOT / "docker" / name).read_text()
        script.write_text(source.replace("/opt/chronicle/backups", str(self.root))
                                .replace("/var/log/chronicle/restore-drill-metrics.prom", str(metrics)))
        return script

    def test_hetzner_latest_changes_on_a_repeated_second(self):
        self.stub("podman", 'case "$*" in ps*) echo db;; *pg_dump*) echo "$ROW";; '
                  '*pg_restore*) cat;; *psql*) cat >/dev/null; echo "{}";; *) exit 1;; esac')
        args = [str(ROOT / "docker/hetzner/backup-logical.sh")]
        env = dict(CHRONICLE_STATE_DIR=str(self.root), CHRONICLE_BACKUP_MAX_AGE_SECONDS="0")
        self.success(args, **env)
        latest = self.root / "backups/postgres/latest"
        first = latest.resolve()
        self.success(args, ROW="second", **env)
        self.assertEqual("second\n", (latest / "chronicle.dump").read_text())
        self.assertEqual("first\n", (first / "chronicle.dump").read_text())

    def test_kubernetes_repeated_second_preserves_both_and_latest_verifies(self):
        # Redirect only the pod mount paths into a disposable filesystem. Database and encryption
        # commands are fixture I/O; archive, manifest, freshness and checksum code run unchanged.
        mounts = ("backups", "work", "source", "deployment-evidence", "offhost-backups")
        for mount in (*mounts, "source/tde-keyring", "source/audit-logs"):
            (self.root / mount).mkdir(exist_ok=True)
        for folder in ("source/tde-keyring", "source/audit-logs", "deployment-evidence"):
            (self.root / folder / "fixture").write_text("fixture")
        self.stub("pg_dump", 'echo "$ROW"')
        self.stub("pg_restore", 'test -s "$2"')
        self.stub("openssl", 'while [ "$#" -gt 0 ]; do case "$1" in -in) src="$2"; shift;; '
                  '-out) dst="$2"; shift;; esac; shift; done; cp "$src" "$dst"')
        self.stub("date", 'case "$*" in *+%Y%m%dT%H%M%SZ) echo 20270404T023000Z;; '
                  '"-u +%s") echo "${TEST_NOW:-1806805800}";; *) exec "$REAL_DATE" "$@";; esac')
        scripts = {}
        for script in ("local/scripts/backup.sh", "local/scripts/verify-latest.sh",
                       "local/scripts/restore-drill.sh", "offhost/scripts/export-latest.sh"):
            p = self.root / Path(script).name
            content = (ROOT / "k8s/backup" / script).read_text()
            # One pass so a path substituted here is never rewritten by a later rule.
            content = re.sub(r"/(?:offhost-backups|backups|work|source|deployment-evidence)(?=[/\"*\s]|$)",
                             lambda m: str(self.root / m[0][1:]), content)
            p.write_text(content)
            scripts[p.name] = [str(p)]
        self.env.update(POSTGRES_HOST="db", POSTGRES_PORT="5432", POSTGRES_DB="fixture",
                        POSTGRES_USER="fixture", PGPASSWORD="fixture", BACKUP_ENCRYPTION_PASSPHRASE="fixture",
                        BACKUP_PROFILE="clock", BACKUP_STORAGE_SCOPE="single-node-local-pvc",
                        BACKUP_REQUIRED_ARTIFACTS=("database.dump.enc,tde-keyring.tar.gz.enc,audit-logs.tar.gz.enc,"
                            "deployment-evidence.tar.gz.enc,artifact-sha256sums.txt,manifest.json,manifest.json.sha256"),
                        BACKUP_RPO_TIER="degraded-local", BACKUP_MAX_DATA_LOSS="24h-if-latest-backup-verified",
                        BACKUP_MAX_AGE_HOURS="25", BACKUP_PRODUCTION_CUTOVER_REQUIREMENT="off-host-or-operator-managed-pitr-evidence",
                        OFFHOST_BACKUP_TARGET_NAME="fixture", OFFHOST_STORAGE_SCOPE="fixture", OFFHOST_EXPORT_PROFILE="fixture",
                        OFFHOST_PRODUCTION_CUTOVER_REQUIREMENT="fixture")
        self.assert_busy(self.root / "backups/.backup.lock", scripts["backup.sh"])
        self.success(scripts["backup.sh"])
        latest = self.root / "backups/latest"
        first = latest.resolve()
        self.success(scripts["export-latest.sh"])
        offhost = self.root / "offhost-backups/latest"
        first_export = offhost.resolve()
        receipt_hash = first_export / "offhost-export-receipt.json.sha256"
        digest = receipt_hash.read_text().split()[0]
        receipt_hash.write_text(f"{digest}  /old-stage/offhost-export-receipt.json\n")
        self.success(scripts["export-latest.sh"])
        self.assertEqual(first_export, offhost.resolve())
        self.success(scripts["backup.sh"], ROW="second")
        self.assertEqual("second\n", (latest / "database.dump.enc").read_text())
        self.assertEqual("first\n", (first / "database.dump.enc").read_text())
        self.success(scripts["verify-latest.sh"])
        self.success(scripts["export-latest.sh"])
        second_export = offhost.resolve()
        first.rename(self.root / "moved-old-local-backup")
        self.success(scripts["backup.sh"], ROW="post-rewind")
        self.assertEqual(first.name, latest.resolve().name)
        self.success(scripts["export-latest.sh"])
        self.assertEqual("post-rewind\n", (offhost / "database.dump.enc").read_text())
        self.assertEqual("first\n", (first_export / "database.dump.enc").read_text())
        self.assertEqual("second\n", (second_export / "database.dump.enc").read_text())
        for name in ("verify-latest.sh", "restore-drill.sh", "export-latest.sh"):
            for now, reason in (("100", "in the future"), ("2000000000", "exceeds")):
                with self.subTest(name=name, now=now):
                    response = self.bash(scripts[name], TEST_NOW=now)
                    self.assertNotEqual(0, response.returncode)
                    self.assertIn(reason, response.stderr)

    def test_legacy_interruption_during_repeated_hour_preserves_existing_dump(self):
        backup = self.root / "20270403_233000"
        backup.mkdir()
        (backup / "database.dump.enc").write_text("only recoverable copy")
        response = self.legacy("""
check_prereqs() { :; }
backup_database() { printf partial > "$BACKUP_DIR/database.dump.enc"; exit 47; }
do_full_backup""")
        self.assertEqual(47, response.returncode, response.stderr)
        self.assertEqual("only recoverable copy", (backup / "database.dump.enc").read_text())

    def legacy(self, command):
        return self.bash(["-c", 'source "$1"; BACKUP_ROOT=$2; ' + command, "clock",
                          str(ROOT / "docker/backup-chronicle.sh"), str(self.root)])

    def test_dr_report_fails_for_a_future_completed_backup(self):
        directory = self.root / "20300403_233000"
        directory.mkdir()
        (directory / "manifest.json").write_text('{"timestamp":"2030-04-03T23:30:00-03:00"}')
        self.stub("date", 'if [ "$*" = "+%s" ]; then echo 1806805800; else exec "$REAL_DATE" "$@"; fi')
        script = (ROOT / "tests/security/backup-dr-test.sh").read_text()
        start = script.index("LATEST_BACKUP=", script.index('section "Test 6'))
        end = script.index("# ===", start)
        result = self.legacy('pass() { echo "PASS $*"; }; warn() { echo "WARN $*"; }; '
                             'fail() { echo "FAIL $*"; }; ' + script[start:end])
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("FAIL Test 6:", result.stdout)
        self.assertIn("future", result.stdout)

    def test_legacy_prune_after_rewind_preserves_new_rows_and_verified_bundle(self):
        for day in range(1, 11):
            directory = self.root / f"202811{day:02d}_010000"
            directory.mkdir()
            (directory / "manifest.json").write_text('{"retention_tags":["daily"]}')
        verified = self.root / "20281101_010000"
        (self.root / ".verified").symlink_to(verified.name)
        self.stub("docker", 'case "$1" in exec) echo fixture;; inspect) echo false;; esac')
        self.env.update(TMPDIR=str(self.root), CHRONICLE_REQUIRE_AUDIT_BACKUP="false")
        # Stub the database and configuration acquisition. Use the deployed entry
        # function, manifest publisher and retention implementation.
        response = self.legacy("""
check_prereqs() { :; }
backup_database() { echo "$ROW" > "$BACKUP_DIR/database.dump.enc"; }
encrypt_file() { cp "$1" "$2"; }
backup_configuration() { ENV_CONFIG_FILE=fixture; echo fixture > "$BACKUP_DIR/config-secrets.tar.gz.enc"; }
create_deployment_manifest_archive() { echo fixture > "$1"; }
write_backup_manifest() {
    TABLE_COUNT=1; TDE_COUNT=1; TAGS=daily; DB_SIZE=1;
    printf '%s' '{"retention_tags":["daily"]}' > "$BACKUP_DIR/manifest.json";
}
do_full_backup""")
        self.assertEqual(0, response.returncode, response.stdout + response.stderr)
        dumps = list(self.root.glob("*/database.dump.enc"))
        self.assertEqual(["first\n"], [dump.read_text() for dump in dumps])
        self.assertTrue((verified / "manifest.json").is_file())
        self.assertFalse((self.root / "20281102_010000").exists())
        # Both --verify and the quarterly drill must pick the post-rewind bundle.
        directories = self.legacy('backup_bundles "$BACKUP_ROOT"')
        self.assertEqual(str(dumps[0].parent), directories.stdout.splitlines()[0])

    def test_legacy_prune_preserves_only_completed_backup_among_future_partial_runs(self):
        good = self.root / "20270403_233000"
        good.mkdir()
        (good / "manifest.json").write_text('{"retention_tags":["daily"]}')
        verified = self.root / "20270402_233000"
        verified.mkdir()
        (verified / "manifest.json").write_text('{"retention_tags":["daily"]}')
        (self.root / ".verified").symlink_to(verified.name)
        partials = [self.root / f"202811{day:02d}_010000" for day in range(1, 10)]
        for directory in partials:
            directory.mkdir()
        response = self.legacy("do_prune")
        self.assertEqual(0, response.returncode, response.stderr)
        self.assertTrue((good / "manifest.json").exists())
        self.assertTrue((verified / "manifest.json").exists())
        self.assertTrue(all(directory.is_dir() for directory in partials))
        self.assertIn("Pruned 0 of 2 backups", response.stdout)

    def test_repeated_legacy_calendar_slots_leave_other_weeks_and_months(self):
        monthlies = [self.root / name for name in ("20260101_010000.1", "20260201_010000.2")]
        weeklies = [self.root / name for name in ("20260208_010000.3", "20260215_010000.4", "20260222_010000.5")]
        repeats = [self.root / f"20260301_010000.{sequence}" for sequence in range(6, 15)]
        for directories, tags in ((monthlies, '["daily","monthly"]'), (weeklies, '["daily","weekly"]'),
                                  (repeats, '["daily","weekly","monthly"]')):
            for directory in directories:
                directory.mkdir()
                (directory / "manifest.json").write_text('{"retention_tags":' + tags + '}')
        (self.root / ".verified").symlink_to(repeats[-1].name)
        response = self.legacy("do_prune")
        self.assertEqual(0, response.returncode, response.stderr)
        self.assertEqual([], [directory.name for directory in monthlies + weeklies if not directory.is_dir()],
                         response.stdout)
        self.assertFalse(repeats[0].exists(), response.stdout)

    def test_busy_legacy_backup_and_restore_drill_fail_visibly(self):
        self.stub("docker", 'if [ "$1" = inspect ]; then echo true; else touch "$UNEXPECTED_DOCKER"; exit 99; fi')
        key = self.root / "fixture-key"
        key.touch()
        metrics = self.root / "fixture-metrics.prom"
        scripts = ("backup-chronicle.sh", "quarterly-restore-drill.sh")
        lock = self.root / ".backup.lock"
        lock.write_text("fixture content")
        unexpected = self.root / "unexpected-docker"
        for name in scripts:
            with self.subTest(name=name):
                self.assert_busy(lock, [str(self.legacy_entrypoint(name, metrics)), "--prune"], CHRONICLE_BACKUP_KEY=str(key),
                                 UNEXPECTED_DOCKER=str(unexpected))
        self.assertEqual("fixture content", lock.read_text())
        self.assertFalse(unexpected.exists())
        self.assertIn("chronicle_restore_drill_success 0", metrics.read_text())

    def test_quarterly_drill_releases_the_reader_lock_before_restoring(self):
        bundle = self.root / "20270403_233000"
        bundle.mkdir()
        key, lock, gate = (self.root / name for name in ("fixture-key", ".backup.lock", "drill-created"))
        key.touch()
        lock.write_text("held without truncation")
        lock.chmod(0o400)
        (bundle / "database.dump.enc").write_bytes(b"synthetic dump")
        for artifact, file in {"tde-keyring": "keyring", "config-secrets": ".env",
                               "deployment-manifest": "deployment/deployment-manifest.json",
                               "audit-logs": "chronicle.log"}.items():
            with tarfile.open(bundle / f"{artifact}.tar.gz.enc", "w:gz") as archive:
                archive.addfile(tarfile.TarInfo(file))
        checksums = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in bundle.iterdir()}
        (bundle / "manifest.json").write_text(json.dumps({"checksums": checksums}, separators=(",", ":")))
        self.stub("openssl", 'while [ "$#" -gt 0 ]; do case "$1" in -in) src="$2"; shift;; '
                  '-out) dst="$2"; shift;; esac; shift; done; cp "$src" "$dst"')
        self.stub("docker", '''case "$*" in
          inspect*) echo true;;
          *"CREATE DATABASE"*) exec 7<"$DRILL_LOCK"; flock -n -x 7; touch "$DRILL_GATE"; exit 86;;
        esac''')
        script = self.legacy_entrypoint("quarterly-restore-drill.sh", self.root / "fixture-metrics.prom")
        result = self.bash([str(script)], CHRONICLE_BACKUP_KEY=str(key), DRILL_LOCK=str(lock), DRILL_GATE=str(gate))
        self.assertNotEqual(0, result.returncode, result.stdout)
        self.assertTrue(gate.exists(), result.stdout + result.stderr)
        self.assertEqual("held without truncation", lock.read_text())

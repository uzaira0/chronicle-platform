"""Server-file checks before a scheduled backup or a restore, with no live services."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "selfhost/backup-image"), str(ROOT / "selfhost")]
import restic_set as backup


class PasswordUseTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.paths = [root / "state", root / "mirror", root / "service"]
        for path in self.paths:
            path.mkdir(mode=0o700)
        self.first, self.second = ("-".join([word] * 6) for word in ("ABCD", "WXYZ"))
        self.primary, self.mirror, self.cached = [p / "backup-password-1" for p in self.paths]
        for path in (self.primary, self.mirror, self.cached):
            path.write_text(self.first)
            path.chmod(0o600)
        self.setup = self.paths[0] / "setup.json"
        required, optional = (str(root / folder / "restic") for folder in ("required", "optional"))
        for target in (required, optional):
            Path(target).mkdir(parents=True)
        self.members = {name: {"repository_id": keys[0] * 64, "key1_id": keys[1] * 64, "key2_id": keys[2] * 64}
                        for name, keys in ((required, "abc"), (optional, "def"))}
        self.record = {"entries": self.members, "hashes": [hashlib.sha256(p.encode()).hexdigest()
                                                          for p in (self.first, self.second)]}
        self.setup.write_text(json.dumps(self.record, indent=2, sort_keys=True) + "\n")
        self.setup.chmod(0o600)
        self.proof = self.cached.with_name("backup-password-1.sources")
        self.proof.write_text("\n".join(self.stamp(p) for p in (self.primary, self.mirror)))
        self.proof.chmod(0o400)
        stack.enter_context(patch.dict(os.environ, CHRONICLE_PASSWORD_SOURCES="state-mirror",
                                      CHRONICLE_CONSENT_SETUP_FILE=str(self.setup),
                                      RESTIC_PASSWORD_FILE=str(self.cached),
                                      RESTIC_REPOSITORY=required, CHRONICLE_OPTIONAL_REPOSITORY=optional))
        stack.enter_context(patch.object(backup, "PASSWORD_MIRROR", self.paths[1]))
        # Root ownership is simulated only for the root helper's two files.
        original = Path.lstat

        def fixture_owner(path):
            info = original(path)
            if path in (self.primary, self.mirror):
                attrs = Mock(wraps=info)
                for field in ("st_dev", "st_ino", "st_ctime_ns", "st_mode", "st_nlink", "st_size"):
                    setattr(attrs, field, getattr(info, field))
                attrs.st_uid = 0
                return attrs
            return info

        stack.enter_context(patch.object(Path, "lstat", fixture_owner))
        self.required, self.optional = [self.repository(path) for path in self.members]

    @staticmethod
    def stamp(path):
        info = path.lstat()
        seconds, nanos = divmod(info.st_ctime_ns, 10**9)
        return f"{info.st_dev}:{info.st_ino}:{seconds}.{nanos:09}"

    def repository(self, path):
        record = self.members[path]
        repo = Mock(path=Path(path))
        repo.identity.return_value = record["repository_id"]
        repo.keys.return_value = [{"id": record[f"key{i}_id"], "current": i == 1} for i in (1, 2)]
        return repo

    def test_one_copy_keeps_running_both_lost_block_before_any_work(self):
        backup.check_password_use(self.required)
        for missing, good in ((self.primary, self.mirror), (self.mirror, self.primary)):
            with self.subTest(missing=missing), redirect_stderr(StringIO()) as log:
                missing.unlink()
                backup.check_password_use(self.required)
                self.assertIn("one", log.getvalue())
                self.assertNotIn(self.first, log.getvalue())
                self.assertNotIn(self.record["hashes"][0], log.getvalue())
                missing.write_text(self.first)
                missing.chmod(0o600)
                # A replacement, even with the same contents, needs the root check again.
                good.chmod(0o644)
                with self.assertRaisesRegex(ValueError, "server copy"):
                    backup.check_password_use(self.required)
                good.chmod(0o600)
                self.proof.chmod(0o600)
                self.proof.write_text("\n".join(self.stamp(p) for p in (self.primary, self.mirror)))
        self.primary.unlink()
        self.mirror.unlink()
        with patch.object(backup, "Repository", return_value=self.required), \
             patch.object(backup, "repositories", return_value=(self.required, self.optional)), \
             patch.object(backup, "postgres") as db, patch.object(backup, "backup_set") as publish:
            for args in (["scheduled"], ["scheduled-optional"], ["pre-rotation"], ["verify", "b" * 64],
                         ["recover-empty", "b" * 64, "fixture"], ["activate-replacement", "b" * 64, "fixture"]):
                with self.subTest(args=args), self.assertRaisesRegex(ValueError, "server copy"):
                    backup.main(args)
            db.assert_not_called()
            publish.assert_not_called()

    def test_repository_and_cached_password_are_independent_checks(self):
        self.optional.identity.return_value = "9" * 64
        with self.assertRaises(ValueError):
            backup.check_password_use(self.optional)
        backup.check_password_use(self.required)
        self.optional.identity.side_effect = OSError("offline")
        with self.assertRaises(OSError):
            backup.check_password_use(self.optional)
        backup.check_password_use(self.required)
        self.required.keys.return_value[0]["current"] = False
        self.required.keys.return_value[1]["current"] = True
        with self.assertRaisesRegex(ValueError, "key"):
            backup.check_password_use(self.required)
        self.cached.write_text(self.second)
        with self.assertRaisesRegex(ValueError, "password"):
            backup.check_password_use(self.required)
        self.primary.unlink()
        self.mirror.unlink()
        # Independently supplied password 2 still verifies its own repository and key.
        backup.check_password_use(self.required, supplied=True)
        self.optional.identity.side_effect = None
        with self.assertRaises(ValueError):
            backup.check_password_use(self.optional, supplied=True)

    def test_lost_files_after_capture_block_publication_retention_and_coverage(self):
        self.required.status.return_value = {"registered_keys": 2, "manifest_id": None}

        def remove_sources(*args):
            self.primary.unlink()
            self.mirror.unlink()
            return True

        with patch.dict(os.environ, CHRONICLE_CONSENT_AUTHORITY_DIR=""), \
             patch.object(backup, "check_identity", return_value="123"), \
             patch.object(backup, "capture", return_value={"timeline": 3, "release": "pg19"}), \
             patch.object(backup, "verify", side_effect=remove_sources), \
             patch.object(backup.selfcheck, "psql", return_value="123|3|1/FF|"), \
             patch.object(backup, "publish_coverage") as coverage, self.assertRaisesRegex(ValueError, "server copy"):
            backup.backup_set(self.required, "study", backup.SCHEDULED, confirm_lock=Mock())
        self.required.save.assert_not_called()
        self.required.retain.assert_not_called()
        coverage.assert_not_called()
        self.assertFalse((self.required.path.parent / ".chronicle-restic-verified.json").exists())

    def backup_losing_sources(self, during):
        repo = self.required
        repo.status.return_value = {"registered_keys": 2, "manifest_id": None}

        def remove_sources(step, result):
            if during == step:
                self.primary.unlink()
                self.mirror.unlink()
            return result

        repo.save.side_effect = lambda *_: remove_sources("save", "b" * 64)
        with patch.dict(os.environ, CHRONICLE_CONSENT_AUTHORITY_DIR=""), \
             patch.object(backup, "check_identity", return_value="123"), \
             patch.object(backup, "capture", return_value={"timeline": 3, "release": "pg19"}), \
             patch.object(backup, "verify", return_value=True), \
             patch.object(backup.selfcheck, "psql", return_value="123|3|1/FF|"), \
             patch.object(backup, "publish_coverage", return_value=True) as coverage, \
             patch.object(backup, "stage_health") as health, \
             patch.object(backup.selfcheck, "retention_time", side_effect=lambda _: remove_sources("retention", ("stamp", 1234))), \
             self.assertRaisesRegex(ValueError, "server copy"):
            backup.backup_set(repo, "study", backup.SCHEDULED, confirm_lock=Mock())
        repo.save.assert_called_once()
        repo.retain.assert_not_called()
        return coverage, health

    def test_lost_files_during_manifest_save_block_coverage_receipt_health_and_retention(self):
        coverage, health = self.backup_losing_sources("save")
        coverage.assert_not_called()
        health.assert_not_called()
        self.assertFalse((self.required.path.parent / ".chronicle-restic-verified.json").exists())
        self.assertTrue((self.required.path.parent / ".chronicle-scheduled.json").exists())

    def test_lost_files_after_publication_block_retention(self):
        coverage, health = self.backup_losing_sources("retention")
        coverage.assert_called_once()
        health.assert_called_once()
        self.assertTrue((self.required.path.parent / ".chronicle-restic-verified.json").exists())

    def test_optional_refusal_is_local_to_that_location(self):
        self.optional.keys.side_effect = OSError("offline")
        with patch.object(backup, "Repository", return_value=self.required), \
             patch.object(backup, "repositories", return_value=(self.required, self.optional)), \
             patch.object(backup, "postgres", side_effect=RuntimeError("admitted")) as db, \
             patch.object(backup, "sync_consent") as sync:
            with self.assertRaisesRegex(RuntimeError, "admitted"):
                backup.main(["scheduled"])
            self.optional.keys.assert_not_called()
            with self.assertRaisesRegex(OSError, "offline"):
                backup.main(["scheduled-optional"])
            db.assert_called_once()
            sync.assert_not_called()

    def test_single_disk_never_counts_an_unconfigured_mirror(self):
        os.environ["CHRONICLE_PASSWORD_SOURCES"] = "state"
        self.proof.chmod(0o600)
        self.proof.write_text(self.stamp(self.primary))
        backup.check_password_use(self.required)
        self.primary.unlink()
        self.primary.symlink_to(self.mirror)
        with self.assertRaisesRegex(ValueError, "server copy"):
            backup.check_password_use(self.required)

    def test_missing_policy_cannot_bypass_the_installed_guard(self):
        del os.environ["CHRONICLE_PASSWORD_SOURCES"]
        os.environ["CHRONICLE_CONSENT_SETUP_FILE"] = "/run/chronicle-enrollment/setup.json"
        with self.assertRaisesRegex(ValueError, "policy"):
            backup.check_password_use(self.required)
        self.required.keys.assert_not_called()

    def test_only_the_root_helper_and_backup_service_mount_the_mirror_read_only(self):
        services = yaml.safe_load((ROOT / "selfhost/overlays/restic-consent.yml").read_text())["services"]
        mounts = {name: volume for name, service in services.items() for volume in service["volumes"]
                  if isinstance(volume, dict) and volume["target"] == "/run/chronicle-password-mirror"}
        self.assertEqual(set(mounts), {"secrets-init", "db-backup"})
        self.assertEqual(mounts["secrets-init"], mounts["db-backup"])
        self.assertTrue(mounts["db-backup"]["read_only"])
        self.assertFalse(mounts["db-backup"]["bind"]["create_host_path"])
        for name in mounts:
            self.assertEqual(services[name]["environment"]["CHRONICLE_PASSWORD_SOURCES"],
                             "state${CHRONICLE_DATA_DIR:+-mirror}")

    def test_root_selection_uses_only_matching_files_and_never_prints_the_password(self):
        stat_tool = shutil.which("gstat") or shutil.which("stat")
        source = (ROOT / "selfhost/secrets-init.sh").read_text()
        functions = source[source.index("backup_source_stamp()"):source.index("# The backup operator")]
        # Replace only the ownership field. GNU stat and the file operations run on private fixtures.
        script = r'''set -euo pipefail
export LC_ALL=C
stat() { "$STAT" "$@" | sed 's/^[0-9]*:/0:/'; }
''' + functions + r'''
select_backup_password "$1" "$2"
[[ "$first" == "$EXPECTED" ]]
printf '%s\n' "$sources"
'''
        env = dict(os.environ, STAT=stat_tool, EXPECTED=self.first)
        for primary, mirror in ((self.first, self.first), (None, self.first), (self.first, self.second),
                                (self.second, self.first), (None, None)):
            for path, value in ((self.primary, primary), (self.mirror, mirror)):
                path.unlink(missing_ok=True)
                if value:
                    path.write_text(value)
                    path.chmod(0o600)
            result = subprocess.run(["bash", "-c", script, "fixture", *self.paths[:2]], env=env, check=False,
                                    capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode == 0, self.first in (primary, mirror), result.stderr)
            if not result.returncode:
                self.assertEqual(result.stdout.splitlines(),
                                 [self.stamp(p) if v == self.first else "-"
                                  for p, v in zip((self.primary, self.mirror), (primary, mirror))])
            for secret in (self.first, self.second, *self.record["hashes"]):
                self.assertNotIn(secret, result.stdout + result.stderr)

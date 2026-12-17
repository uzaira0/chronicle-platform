import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chronicle_ops.verify import backup_footprint, verify_configured_backups, verify_database_storage


class StoragePermissionTests(unittest.TestCase):
    def test_unsearchable_volume_requires_a_reviewed_waiver(self):
        with tempfile.TemporaryDirectory() as folder:
            protected = Path(folder)
            volume = protected / "_data"
            volume.mkdir()
            protected.chmod(0)
            try:
                with self.assertRaises(PermissionError, msg="run the operator suite as a non-root user"):
                    volume.stat()
                with patch("chronicle_ops.verify.database_volume_path", return_value=volume), \
                     patch("chronicle_ops.verify.run") as device_probe:
                    self.assertEqual(1, verify_database_storage("fixture"))
                    self.assertEqual(0, verify_database_storage("fixture", "reviewed in register"))
                    device_probe.assert_not_called()
                retention = dict(BACKUP_KEEP_DAYS="1", BACKUP_KEEP_WEEKS="1", BACKUP_KEEP_MONTHS="1")
                self.assertEqual("warn", backup_footprint(retention, volume)[1])
            finally:
                protected.chmod(0o700)

    def test_unsearchable_backup_path_reports_its_permissions_as_unverified(self):
        with tempfile.TemporaryDirectory() as folder:
            protected = Path(folder)
            backups = protected / "backups"
            backups.mkdir()
            protected.chmod(0)
            try:
                rows = []
                settings = {"COMPOSE_FILE": "overlays/backups.yml"}
                with patch.dict(os.environ, CHRONICLE_OPS_BACKUPS=str(backups)), \
                     patch("chronicle_ops.verify.verify_backup_storage", return_value=0), \
                     patch("chronicle_ops.verify.verify_backup", return_value=0):
                    verify_configured_backups(settings, lambda ok, label, **_: rows.append((ok, label)))
                self.assertTrue(any(not ok and "permissions" in label for ok, label in rows), rows)
            finally:
                protected.chmod(0o700)

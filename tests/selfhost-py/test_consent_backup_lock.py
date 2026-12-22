"""Exercise the scheduler's real file locks without a database or backup repository."""
import fcntl
import hashlib
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
IMAGE = ROOT / "selfhost/backup-image"
sys.path.insert(0, str(IMAGE))
import restic_set as backup


class ConsentBackupLockTests(unittest.TestCase):
    def setUp(self):
        work = ROOT / ".work"
        work.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=work)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        authority = tempfile.TemporaryDirectory(dir=work)
        self.addCleanup(authority.cleanup)
        self.script = self.root / "backup.sh"
        shutil.copy(IMAGE / "backup.sh", self.script)
        # Pause after admission, before any database, repository or hook operation.
        (self.root / "env.sh").write_text("""python3 -B - <<'PYLOCK'
from unittest.mock import Mock, patch
import restic_set
with patch.object(restic_set, "main") as main:
    restic_set.entry(["scheduled"])
    main.assert_called_once_with(["scheduled"])
PYLOCK
echo ready
read -r release
exit 0
""")
        env = patch.dict(os.environ, PYTHONPATH=str(IMAGE), BACKUP_DIR=str(self.root), BACKUP_ON_START="FALSE",
                         BACKUP_SUCCESS_MARKER=str(self.root / "marker"), CHRONICLE_BACKUP_ENGINE="restic",
                         CHRONICLE_CONSENT_AUTHORITY_DIR=authority.name,
                         RESTIC_REPOSITORY=str(self.root / "restic"))
        env.start()
        self.addCleanup(env.stop)

    def assert_writer_locked(self, *args, startup=False):
        self.assertFalse(startup)
        with (self.root / ".consent.lock").open() as other, self.assertRaises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def pending(self):
        with patch.object(backup.signal, "signal"), patch.object(backup.os, "umask"), \
             patch.object(backup, "postgres", return_value="chronicle"), \
             patch.object(backup, "check_identity", return_value="123"), \
             patch.object(backup.selfcheck, "psql", side_effect=["t", "123|2|0/FF|"]), \
             patch.object(backup.consent_check, "_sync_primary", side_effect=self.assert_writer_locked) as sync:
            backup.entry(["consent-pending"])
            return sync.call_count

    def test_signer_never_waits_on_rotation_or_hands_the_read_lock_to_restic(self):
        writer = backup.Repository(self.root / "required")
        reader = backup.Repository(writer.path)
        with writer.consent_lock():
            with self.assertRaises(BlockingIOError), reader.consent_lock(reader=True):
                self.fail("signing entered during rotation")
        with reader.consent_lock(reader=True):
            with patch.object(backup, "_restic_output") as run:
                reader.run("snapshots", password=self.root / "fixture")
                self.assertEqual((), run.call_args.kwargs.get("pass_fds", ()))

    def test_pending_copy_can_run_while_backup_excludes_other_jobs_and_moves(self):
        with subprocess.Popen(["bash", self.script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True) as publisher:
            try:
                self.assertTrue(select.select([publisher.stdout], [], [], 5)[0], "publisher did not become ready")
                self.assertEqual(os.read(publisher.stdout.fileno(), 64), b"ready\n")
                self.assertEqual(self.pending(), 1)
                with (self.root / ".consent.lock").open() as released:
                    fcntl.flock(released, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with (self.root / ".backup.lock").open() as move, self.assertRaises(BlockingIOError):
                    fcntl.flock(move, fcntl.LOCK_EX | fcntl.LOCK_NB)
                other = subprocess.run(["bash", self.script], input="", text=True, capture_output=True, timeout=5, check=False)
                self.assertEqual(other.returncode, 75, other.stderr)
            finally:
                try:
                    publisher.communicate("done\n", timeout=5)
                except subprocess.TimeoutExpired:
                    publisher.kill()
                    raise
        self.assertEqual(publisher.returncode, 0)

    def test_failed_run_discards_abandoned_and_new_health_markers_after_admission(self):
        staged = self.root / "marker.new"
        staged.write_text("abandoned")
        (self.root / "env.sh").write_text("""
[[ ! -e "$BACKUP_SUCCESS_MARKER.new" ]] || exit 90
echo pending >"$BACKUP_SUCCESS_MARKER.new"
exit 91
""")
        with (self.root / ".selfcheck.lock").open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            blocked = subprocess.run(["bash", self.script], capture_output=True, timeout=5, check=False)
            self.assertEqual(blocked.returncode, 75)
            self.assertEqual(staged.read_text(), "abandoned")
        failed = subprocess.run(["bash", self.script], capture_output=True, timeout=5, check=False)
        self.assertEqual(failed.returncode, 91, failed.stderr)
        self.assertFalse(staged.exists())

    def test_scheduled_optional_locks_primary_reads_but_allows_pending_during_copy(self):
        optional = self.root / "optional"
        optional.mkdir()
        mirror = optional / "restic"
        consent = backup.consent_check
        binding = {"membership": {}, "signing_sha256": hashlib.sha256(b"bundle").hexdigest()}
        history = {"repository": "primary", "chain": "a" * 36, "authority": binding,
                   "bundles": {str(mirror): "key"}, "head": [0, consent.GENESIS], "records": []}
        copied = []
        acknowledged = []

        def read_pin(path, **kwargs):
            self.assert_writer_locked()
            return "{}" if path.name == "head.json" else None

        def sql(database, statement, capture=True):
            if statement == backup.PAIR:
                return "123|2|0/FF|"
            if statement == consent.OUTBOX:
                self.assert_writer_locked()
                return json.dumps([["a" * 36, 0, consent.GENESIS], "123", 2, [["pending", "b" * 64]]])
            if "UPDATE public.consent_cursor" in statement:
                self.assert_writer_locked()
                acknowledged.append(statement)
                return ""
            self.assertIn("SELECT EXISTS", statement)
            return "t"

        def copy(repo, *args, data):
            self.assertEqual(repo.path, mirror)
            copied.append(json.loads(data))
            # Fail immediately instead of hanging if the outer call still owns the lock.
            with (self.root / ".consent.lock").open() as released:
                fcntl.flock(released, fcntl.LOCK_EX | fcntl.LOCK_NB)
            backup.entry(["consent-pending"])
            self.assertEqual(len(acknowledged), 1)
            return "snapshot"

        with patch.dict(os.environ, CHRONICLE_OPTIONAL_REPOSITORY=str(mirror)), \
             patch.object(backup.signal, "signal"), patch.object(backup.os, "umask"), \
             patch.object(backup, "postgres", return_value="chronicle"), \
             patch.object(backup, "check_identity", return_value="123"), \
             patch.object(backup.selfcheck, "psql", side_effect=sql), \
             patch.object(consent, "pin_path", return_value=self.root / "head.json"), \
             patch.object(consent, "read_identity", side_effect=read_pin), \
             patch.object(consent, "authority", return_value=binding), \
             patch.object(consent, "load_head", side_effect=lambda *_, **__: json.loads(json.dumps(history))), \
             patch.object(consent, "check_member"), patch.object(consent, "commit_head") as commit, \
             patch.object(backup.Repository, "identity", return_value="primary"), \
             patch.object(backup.Repository, "run", side_effect=[b"bundle", json.dumps(history)]), \
             patch.object(backup.Repository, "backup", autospec=True, side_effect=copy), \
             patch.object(backup, "backup_maintenance_lock", return_value=nullcontext(Mock())), \
             patch.object(backup.selfcheck, "prepare_backup"), patch.object(backup, "backup_set", return_value="fixture"):
            backup.main(["scheduled-optional"])
            commit.assert_called_once()
            self.assertEqual(commit.call_args.args[0].path, self.root / "restic")
            self.assertEqual(copied, [history])

    def test_move_blocks_consent_until_release(self):
        with (self.root / ".backup.lock").open("a") as move:
            fcntl.flock(move, fcntl.LOCK_EX)
            self.assertEqual(self.pending(), 0)
            other = subprocess.run(["bash", self.script], input="", text=True, capture_output=True, timeout=5, check=False)
            self.assertEqual(other.returncode, 75, other.stderr)
            self.assertEqual([p.name for p in self.root.glob(".*.lock")], [".backup.lock"])
        self.assertEqual(self.pending(), 1)

    def test_restic_startup_requires_publisher_not_only_consent_or_move(self):
        (self.root / "marker.publisher").write_text('[123, "start"]')
        (self.root / "marker.first").write_text("chronicle\n456\n")
        (self.root / "system-id").write_text("456\n")
        with patch.dict(os.environ, CHRONICLE_POSTGRES_ID_FILE=str(self.root / "system-id")), \
             patch.object(backup.selfcheck, "publisher_start", return_value="start"), \
             (self.root / ".selfcheck.lock").open("a") as publisher, \
             (self.root / ".backup.lock").open("a") as move:
            fcntl.flock(move, fcntl.LOCK_SH)
            self.assertFalse(backup.selfcheck.first_running("chronicle", "456"))
            fcntl.flock(publisher, fcntl.LOCK_EX)
            self.assertTrue(backup.selfcheck.first_running("chronicle", "456"))

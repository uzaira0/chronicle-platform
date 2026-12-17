"""Execute the one-shot shell service with only private synthetic file trees."""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STAGE, COMMIT = '--stage-backup-password', '--commit-backup-password'


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class PasswordStageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state, self.mirror, self.cache = (self.root / name for name in ('state', 'mirror', 'cache'))
        for directory in (self.state, self.mirror, self.cache):
            directory.mkdir(mode=0o700)
        self.addCleanup(self.cache.chmod, 0o700)
        self.old, self.new, self.other = ('-'.join([part] * 6) for part in ('ABCD', 'WXYZ', '1234'))
        self.nonce = '3' * 32
        self.primary, self.second, self.cached = (p / 'backup-password-1' for p in (self.state, self.mirror, self.cache))
        self.proof = self.cache / 'backup-password-1.sources'
        self.message = '\n'.join((self.nonce, digest(self.old), digest(self.new), self.new, ''))
        self.register(self.old)
        for path in (self.primary, self.second, self.cached):
            path.write_text(self.old)
            path.chmod(0o600)
        script = (ROOT / 'selfhost/secrets-init.sh').read_text()
        for folder, target in (('/install-password', self.state), ('/backup-source', self.state),
                               ('/mirror-password', self.mirror), ('/run/chronicle-password-mirror', self.mirror),
                               ('/out/backup', self.cache), ('/out/', str(self.root / 'unused') + '/')):
            script = script.replace(folder, str(target))
        # Simulate root ownership and bounded power loss. Real GNU mv, stat and chmod operate on private files.
        script = r'''stat() { "$STAT" "$@" | sed 's/^[0-9]*:/0:/'; }
sync() { :; }
chown() { [[ "$1" == "$CHRONICLE_HOST_UID:$CHRONICLE_HOST_GID" ]]; }
count=0
mv() {
  "$MV" "$@" || return 1
  count=$((count + 1))
  if [[ $STOP == "$count" ]]; then exit 83; fi
}
''' + script
        self.script = self.root / 'service'
        self.script.write_text(script)

    def register(self, password):
        (self.state / 'setup.json').write_text(json.dumps({'hashes': [digest(password), digest(self.other)]}))

    def work(self, folder):
        return folder / ('.rekey-' + self.nonce)

    def invoke(self, action, expected=0, *, stop=0, message=None, mode='state-mirror'):
        self.cache.chmod(0o700)
        env = {'PATH': os.environ['PATH'], 'CHRONICLE_BACKUP_ENGINE': 'restic', 'CHRONICLE_PASSWORD_SOURCES': mode,
               'CHRONICLE_HOST_UID': str(os.getuid()), 'CHRONICLE_HOST_GID': str(os.getgid()),
               'POSTGRES_PASSWORD': 'test', 'POSTGRES_APP_PASSWORD': 'test', 'JWT_SECRET': 'test',
               'METRICS_PASSWORD': 'test', 'CHRONICLE_INTERNAL_WEB_SECRET': 'test', 'STOP': str(stop),
               'STAT': shutil.which('gstat') or 'stat', 'MV': shutil.which('gmv') or 'mv'}
        proc = subprocess.run(['bash', str(self.script), action], env=env, capture_output=True, check=False,
                              text=True, input=self.message if message is None else message, timeout=60)
        for item in (self.old, self.new, self.other, self.nonce, digest(self.old), digest(self.new)):
            self.assertNotIn(item, proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, expected, proc.stderr)

    def check_cache(self, *files):
        self.assertEqual(self.cached.read_text(), self.new)
        stamps = []
        for file in files:
            self.assertEqual(file.read_text(), self.new)
            info = file.stat()
            self.assertEqual((info.st_mode & 0o777, info.st_nlink), (0o600, 1))
            seconds, ns = divmod(info.st_ctime_ns, 10**9)
            stamps.append(f'{info.st_dev}:{info.st_ino}:{seconds}.{ns:09}')
        self.assertEqual(self.proof.read_text().splitlines(), stamps)
        for file in (self.cached, self.proof):
            self.assertEqual(file.stat().st_mode & 0o777, 0o400)
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o500)

    def test_completed_replacement_rebuilds_cache_only_from_all_enrolled_copies(self):
        self.invoke(STAGE)
        self.register(self.new)
        self.invoke(COMMIT)
        self.cache.chmod(0o700)
        self.cached.unlink()
        self.proof.unlink()
        refresh = '--refresh-backup-password'
        self.invoke(refresh, expected=1, message=digest(self.old) + '\n')
        self.invoke(refresh, message=digest(self.new) + '\n')
        self.check_cache(self.primary, self.second)
        self.second.unlink()
        self.invoke(refresh, expected=1, message=digest(self.new) + '\n')

    def test_publication_waits_for_enrollment_and_preserves_both_originals(self):
        old = [p.stat().st_ino for p in (self.primary, self.second)]
        self.invoke(STAGE)
        self.invoke(STAGE)
        self.invoke(COMMIT, 1)
        self.assertEqual([p.read_text() for p in (self.primary, self.second, self.cached)], [self.old] * 3)
        self.assertFalse(self.proof.exists())
        self.register(self.new)
        self.invoke(COMMIT)
        self.invoke(COMMIT)
        self.check_cache(self.primary, self.second)
        for folder, ino in zip((self.state, self.mirror), old):
            previous = self.work(folder) / 'previous'
            self.assertEqual(previous.read_text(), self.old)
            self.assertEqual((previous.stat().st_ino, previous.stat().st_mode & 0o777), (ino, 0o600))

    def test_resume_each_rename_without_partial_cache_publication(self):
        self.invoke(STAGE)
        self.register(self.new)
        for _ in range(4):
            self.invoke(COMMIT, 83, stop=1)
            self.assertEqual(self.cached.read_text(), self.old)
            self.assertFalse(self.proof.exists())
        self.invoke(COMMIT)
        self.check_cache(self.primary, self.second)

    def test_both_missing_and_partial_candidate(self):
        self.primary.unlink()
        self.second.unlink()
        stage = self.work(self.state) / 'password'
        stage.parent.mkdir(mode=0o700)
        stage.write_text(self.new[:7])
        stage.chmod(0o600)
        self.invoke(STAGE)
        self.assertFalse(self.primary.exists())
        self.register(self.new)
        self.invoke(COMMIT)
        self.check_cache(self.primary, self.second)
        self.assertFalse((self.work(self.state) / 'previous').exists())

    def test_state_only_without_original(self):
        self.primary.unlink()
        self.second.unlink()
        self.mirror.rmdir()
        self.invoke(STAGE, mode='state')
        self.register(self.new)
        self.invoke(COMMIT, mode='state')
        self.check_cache(self.primary)

    def test_one_lost_copy_and_interruption_before_cache_password(self):
        self.primary.unlink()
        self.invoke(STAGE)
        self.register(self.new)
        self.invoke(COMMIT, 83, stop=4)
        self.assertEqual(self.cached.read_text(), self.old)
        self.invoke(COMMIT)
        self.check_cache(self.primary, self.second)
        self.assertEqual((self.work(self.mirror) / 'previous').read_text(), self.old)

    def test_refuse_stale_work_and_unregistered_destination(self):
        self.invoke(STAGE, 1, mode='state')
        self.invoke(STAGE)
        unexpected = self.work(self.mirror) / 'unknown'
        unexpected.write_text('keep')
        self.register(self.new)
        self.invoke(COMMIT, 1)
        self.assertEqual(unexpected.read_text(), 'keep')
        self.assertEqual(self.primary.read_text(), self.old)
        self.assertEqual(self.cached.read_text(), self.old)

    def test_unknown_mirror_and_unexpected_stage_are_preserved(self):
        self.second.write_text(self.other)
        self.invoke(STAGE, 1)
        self.assertEqual(self.second.read_text(), self.other)
        self.assertFalse(self.work(self.state).exists())
        self.second.write_text(self.old)
        stage = self.work(self.mirror) / 'password'
        stage.parent.mkdir(mode=0o700)
        stage.write_text(self.other[:4])
        stage.chmod(0o600)
        self.invoke(STAGE, 1)
        self.assertEqual(stage.read_text(), self.other[:4])
        stage.unlink()
        stage.symlink_to(self.primary)
        self.invoke(STAGE, 1)
        self.assertTrue(stage.is_symlink())

    def test_late_conflict_on_second_disk_stops_before_first_rename(self):
        self.invoke(STAGE)
        self.register(self.new)
        self.second.write_text(self.other)
        self.invoke(COMMIT, 1)
        self.assertEqual(self.primary.read_text(), self.old)
        self.assertEqual(self.cached.read_text(), self.old)
        self.assertEqual(self.second.read_text(), self.other)

    def test_refuse_unsafe_original_and_malformed_inputs(self):
        self.primary.chmod(0o644)
        self.invoke(STAGE, 1)
        self.primary.chmod(0o600)
        for message in (self.message.replace(self.nonce, 'Z' * 32), self.message.replace(self.new, self.other),
                        self.message.replace(digest(self.old), digest(self.other)), self.message + 'extra\n',
                        self.message.replace(self.new, 'X' * 29).replace(digest(self.new), digest('X' * 29))):
            self.invoke(STAGE, 1, message=message)
        self.assertFalse(self.work(self.state).exists())
        self.assertFalse(self.work(self.mirror).exists())

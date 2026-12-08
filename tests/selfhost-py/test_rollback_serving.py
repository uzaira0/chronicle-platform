"""A rollback ends with the previous release serving, whatever else fails on the way (UPD-N1).

The operator only runs `./chronicle update`. A failure inside its automatic rollback must not leave
nothing serving: the crontab is optional and only warns (the next `./chronicle up` installs it),
and every other step that fails keeps the journal at that step, so the rerun resumes it there.

Every case runs the real Rollback against compose_shim's fake `docker` on PATH."""
import errno
import gzip
import hashlib
import importlib
import io
import json
import os
import pkgutil
import shutil
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import chronicle_ops
import compose_shim
from chronicle_ops import receipts, reconcile, release
from chronicle_ops.envfile import read_env, value
from chronicle_ops.ingress import fence_path
from chronicle_ops.restore import Restore, Rollback
from test_monitoring_startup import (
    WITH_MONITORING,
    Captured,
    release_directory,
    wait_calls,
)
from test_restore import DUMP

# Operator modules bind common.run when first imported. Import every one now, so that a module the
# rollback imports lazily (update, through clear_recovery) never binds the fixture's patched run
# and keeps it for every later test.
for module in pkgutil.iter_modules(chronicle_ops.__path__):
    importlib.import_module('chronicle_ops.' + module.name)


def crontab_write_fails(lines):
    raise ValueError('could not write the operator crontab; check `crontab -l` and rerun this command '
                     '(crontab: /var/spool/cron: Read-only file system)')


class RollbackFixture:
    def __init__(self, root, names=WITH_MONITORING, starting=()):
        self.old, self.new, self.state = root / 'old', root / 'new', root / 'state'
        self.state.mkdir()
        release_directory(self.old, names, self.state)
        release_directory(self.new, names, self.state)
        (self.old / 'chronicle_ops').mkdir()
        (self.old / 'chronicle_ops/__main__.py').touch()
        self.marker = self.state / reconcile.UPGRADE_LOCK
        self.marker.mkdir()
        receipts.write_json(self.marker / reconcile.RECOVERY_FILE,
                            {'previous': str(self.old), 'owner': str(self.new), 'phase': reconcile.RECOVERY_PHASE})
        # An installed schedule: the rollback rewrites it to start the previous release.
        (self.state / 'reconcile.sh').write_text(f'cd {self.new}\n')
        self.environment = compose_shim.install(root / 'bin', starting=starting)
        verified = subprocess.CompletedProcess(['verify'], 0, '')
        self.patches = [patch.object(Path, 'cwd', return_value=self.new),
                        patch('chronicle_ops.restore.Restore.execute', return_value=0),
                        patch('chronicle_ops.restore.compose'),
                        patch('chronicle_ops.common.run', return_value=verified),
                        patch('chronicle_ops.upgrade.run', return_value=verified),
                        # The real reconcile.install on a Linux host whose crontab cannot be written.
                        patch('chronicle_ops.reconcile.schedule_blocker', return_value=None),
                        patch('chronicle_ops.reconcile.crontab_transaction', nullcontext),
                        patch('chronicle_ops.reconcile.crontab_without_project',
                              return_value=(b'', '# chronicle-reconcile:fixture', True)),
                        patch('chronicle_ops.reconcile.write_crontab', side_effect=crontab_write_fails),
                        patch.dict(os.environ, self.environment, clear=True)]

    @contextmanager
    def active(self, *extra):
        with ExitStack() as stack:
            for item in (*self.patches, *extra):
                stack.enter_context(item)
            yield

    def run(self, *extra, dump='/backups/reviewed.sql.gz', digest='a' * 64, assume_yes=True):
        from chronicle_ops.restore import rollback
        with self.active(*extra), Captured() as output:
            try:
                status = rollback(self.old, dump, digest, assume_yes)
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                status = error
        return status, output.text

    def owner(self):
        return Path((self.state / '.chronicle-owner').read_text().strip())

    def started_previous(self):
        return any('backend' in command for command in wait_calls(self.environment))


class RollbackScheduleTests(unittest.TestCase):
    def test_a_crontab_that_cannot_be_written_still_ends_with_the_previous_release_serving(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = RollbackFixture(Path(folder).resolve())
            status, text = fixture.run()
            self.assertEqual(0, status, text)
            self.assertTrue(fixture.started_previous(), 'the previous release was never started')
            self.assertEqual(fixture.old, fixture.owner())
            self.assertFalse(fixture.marker.exists(), 'the rollback journal was left open')
            self.assertFalse(fence_path(fixture.state).exists(), 'participant ingress stayed closed')
            self.assertIn('Read-only file system', text)
            self.assertIn('./chronicle up', text)
            # The next `./chronicle up` installs the schedule it could not write.
            self.assertTrue((fixture.state / reconcile.SCHEDULE_PENDING).is_file())

    def test_the_next_up_installs_a_schedule_the_rollback_could_not_write(self):
        from chronicle_ops.__main__ import run_reconcile
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder).resolve()
            (state / 'reconcile.sh').write_text('cd /a/release/that/was/rolled/back\n')
            (state / reconcile.SCHEDULE_PENDING).write_text('crontab: Read-only file system\n')
            installed = []
            with patch.dict(os.environ, CHRONICLE_OPS_STATE=str(state), CHRONICLE_OPS_PROJECT='fixture',
                            CHRONICLE_RECONCILE_ENABLED='true'), \
                 patch('chronicle_ops.reconcile.unavailable', return_value=None), \
                 patch('chronicle_ops.reconcile.install', side_effect=lambda *args, **_: installed.append(args)):
                self.assertEqual(0, run_reconcile(SimpleNamespace(action='resume')))
            self.assertEqual(1, len(installed), 'up did not reinstall the pending schedule')
            self.assertFalse((state / reconcile.SCHEDULE_PENDING).exists())

    def test_doctor_names_a_pending_schedule(self):
        import io
        from contextlib import redirect_stdout

        from chronicle_ops.__main__ import run_reconcile
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder).resolve()
            (state / reconcile.SCHEDULE_PENDING).write_text('crontab: Read-only file system\n')
            output = io.StringIO()
            with patch.dict(os.environ, CHRONICLE_OPS_STATE=str(state), CHRONICLE_RECONCILE_ENABLED='true'), \
                 patch('chronicle_ops.reconcile.unavailable', return_value=None), redirect_stdout(output):
                self.assertEqual(0, run_reconcile(SimpleNamespace(action='host')))
            self.assertIn('could not write the operator crontab', output.getvalue())

    def test_an_installed_current_schedule_is_left_alone_by_up(self):
        from chronicle_ops.__main__ import run_reconcile
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder).resolve()
            (state / 'reconcile.sh').write_text('cd /current\n')
            with patch.dict(os.environ, CHRONICLE_OPS_STATE=str(state), CHRONICLE_OPS_PROJECT='fixture',
                            CHRONICLE_RECONCILE_ENABLED='true'), \
                 patch('chronicle_ops.reconcile.unavailable', return_value=None), \
                 patch('chronicle_ops.reconcile.install') as install:
                self.assertEqual(0, run_reconcile(SimpleNamespace(action='resume')))
            install.assert_not_called()


class RollbackStepFailureTests(unittest.TestCase):
    """Every other rollback step: a failure stops at that step with a non-zero result, keeps the
    journal there, and the rerun (the operator's next `./chronicle update`) finishes serving."""

    STEPS = (('restore_database', 'rollback-restore'), ('stop_candidate', 'rollback-restored'),
             ('transfer_settings', 'rollback-down'), ('transfer_owner', 'rollback-settings'),
             ('start_previous', 'rollback-owner'), ('verify_previous', 'rollback-started'))

    def test_each_failing_step_is_resumed_by_the_rerun(self):
        from chronicle_ops.restore import Rollback
        for step, phase in self.STEPS:
            with self.subTest(step=step), tempfile.TemporaryDirectory() as folder:
                fixture = RollbackFixture(Path(folder).resolve())
                status, text = fixture.run(patch.object(Rollback, step, side_effect=OSError(f'{step} failed')))
                self.assertIsInstance(status, OSError, text)
                self.assertEqual(phase, json.loads((fixture.marker / reconcile.RECOVERY_FILE).read_text())['phase'])
                status, text = fixture.run()
                self.assertEqual(0, status, text)
                self.assertEqual(fixture.old, fixture.owner())
                self.assertTrue(fixture.started_previous())
                self.assertFalse(fixture.marker.exists())
                self.assertFalse(fence_path(fixture.state).exists())

    def test_an_ownership_write_failure_is_not_mistaken_for_a_schedule_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = RollbackFixture(Path(folder).resolve())
            status, text = fixture.run(patch.object(release, 'set_current_owner', side_effect=OSError('No space left on device')))
            self.assertIsInstance(status, OSError, text)
            self.assertEqual('rollback-settings',
                             json.loads((fixture.marker / reconcile.RECOVERY_FILE).read_text())['phase'])


class RollbackSettingsTests(unittest.TestCase):
    def test_candidate_settings_are_archived_into_state_on_another_filesystem(self):
        """CHRONICLE_STATE_DIR set by hand to another disk: a rename from the candidate into the
        state's private directory fails with EXDEV, after the restore and the candidate's stop."""
        replace = os.replace

        def across_mounts(source, destination):
            if Path(source).parent != Path(destination).parent:
                raise OSError(errno.EXDEV, 'Invalid cross-device link')
            return replace(source, destination)
        with tempfile.TemporaryDirectory() as folder:
            fixture = RollbackFixture(Path(folder).resolve())
            candidate = (fixture.new / '.env').read_bytes()
            status, text = fixture.run(patch('os.replace', side_effect=across_mounts))
            self.assertEqual(0, status, text)
            self.assertFalse((fixture.new / '.env').exists())
            archive, = (fixture.state / receipts.OPERATOR_RECEIPTS_DIR).glob('.env.rollback-*')
            self.assertEqual(candidate, archive.read_bytes())
            self.assertEqual(0o600, archive.stat().st_mode & 0o777)

    def test_rollback_keeps_the_current_alert_webhook_like_the_other_credentials(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = RollbackFixture(Path(folder).resolve())
            for directory, url in ((fixture.old, 'https://alerts.example.test/revoked'),
                                   (fixture.new, 'https://alerts.example.test/current')):
                with (directory / '.env').open('a') as settings:
                    settings.write(f"CHRONICLE_ALERT_WEBHOOK_URL='{url}'\n")
            status, text = fixture.run()
            self.assertEqual(0, status, text)
            self.assertEqual('https://alerts.example.test/current',
                             value(read_env(fixture.old / '.env'), 'CHRONICLE_ALERT_WEBHOOK_URL'))


class Terminal(io.StringIO):
    def isatty(self):
        return True


class ManualRollbackTests(unittest.TestCase):
    """The operator's own `./chronicle rollback` after an update committed: no journal yet, the
    candidate owns the deployment, and the dump is a real reviewed one."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())  # recovery changes directory into the releases
        self.fixture = RollbackFixture(Path(folder.name).resolve())
        shutil.rmtree(self.fixture.marker)
        release.set_current_owner(self.fixture.new, self.fixture.state)
        dump = self.fixture.state / 'backups/reviewed.sql.gz'
        dump.parent.mkdir()
        dump.write_bytes(gzip.compress(DUMP))
        self.digest = hashlib.sha256(dump.read_bytes()).hexdigest()
        self.extra = (patch('chronicle_ops.release.compose_projects', return_value=[]),
                      patch('chronicle_ops.restore.database_moved', return_value=False))

    def test_a_refused_or_invalid_rollback_changes_nothing(self):
        # The fixture replaces Restore.execute; here the restore's own checks run, as they do today
        # after the journal is published and ingress is closed.
        settings = {path: (path / '.env').read_text() for path in (self.fixture.old, self.fixture.new)}
        for case, dump, digest, terminal, assume_yes in (
                ('declined', '/backups/reviewed.sql.gz', self.digest, Terminal('n\n'), False),
                ('no terminal', '/backups/reviewed.sql.gz', self.digest, io.StringIO('y\n'), False),
                ('wrong digest', '/backups/reviewed.sql.gz', 'b' * 64, io.StringIO(), True),
                ('missing dump', '/backups/missing.sql.gz', self.digest, io.StringIO(), True)):
            with self.subTest(case=case):
                status, text = self.fixture.run(*self.extra, patch.object(Restore, 'execute', Restore.execute),
                                                patch('sys.stdin', terminal), patch('builtins.input', lambda _: 'n'),
                                                dump=dump, digest=digest, assume_yes=assume_yes)
                self.assertIsInstance(status, ValueError, text)
                self.assertFalse(os.path.lexists(self.fixture.marker), 'a rollback journal was published')
                self.assertFalse(fence_path(self.fixture.state).exists(), 'participant ingress was closed')
                self.assertFalse((self.fixture.state / reconcile.STOP_MARKER).exists())
                self.assertEqual(self.fixture.new, self.fixture.owner())
                self.assertEqual(settings, {path: (path / '.env').read_text() for path in settings})

    def finish_with_update(self, *extra):
        """What `./chronicle update` runs for a journal: `update --apply-from previous` in the candidate."""
        from chronicle_ops.update import apply_candidate
        updates = []
        with self.fixture.active(*self.extra, *extra, patch('chronicle_ops.release.cleanup_releases'),
                                 patch('chronicle_ops.upgrade.upgrade', side_effect=lambda *args: updates.append(args) or 0)), \
             Captured() as output:
            status = apply_candidate(self.fixture.old)
        return status, updates, output.text

    def test_update_finishes_an_interrupted_rollback_without_updating_again(self):
        status, text = self.fixture.run(*self.extra, patch.object(Rollback, 'start_previous', side_effect=OSError('Docker restarted')),
                                        digest=self.digest)
        self.assertIsInstance(status, OSError, text)
        status, updates, text = self.finish_with_update()
        self.assertEqual((0, []), (status, updates), text)
        self.assertEqual(self.fixture.old, self.fixture.owner())
        self.assertTrue(self.fixture.started_previous())
        self.assertFalse(self.fixture.marker.exists())
        self.assertFalse(fence_path(self.fixture.state).exists())

    def test_update_replays_a_failed_rollback_restore_only_with_a_new_confirmation(self):
        status, text = self.fixture.run(*self.extra, patch.object(Restore, 'execute', return_value=1), digest=self.digest)
        self.assertIsInstance(status, ValueError, text)
        asked = []
        status, updates, text = self.finish_with_update(patch.object(
            Restore, 'execute', lambda operation: asked.append(operation.assume_yes) or 0))
        self.assertEqual((0, [], [False]), (status, updates, asked), text)
        self.assertEqual(self.fixture.old, self.fixture.owner())

    def test_the_release_the_front_door_runs_keeps_its_settings_through_the_rollback(self):
        """Process death at the ownership write: the front door still forwards to the candidate,
        and every recovery message names `./chronicle update`, which reads that release's .env."""
        from chronicle_ops.update import update

        class Handoff(Exception):
            pass
        status, text = self.fixture.run(*self.extra, patch.object(release, 'set_current_owner', side_effect=OSError('No space left')),
                                        digest=self.digest)
        self.assertIsInstance(status, OSError, text)
        (self.fixture.new.parent / 'release-manifest.json').write_text(json.dumps({'release_version': release.UPGRADE_FROM_MINIMUM}))
        handoff = MagicMock(side_effect=Handoff)
        with self.fixture.active(patch.object(Path, 'cwd', return_value=self.fixture.owner()),
                                 patch('chronicle_ops.update.exec_candidate', handoff)), self.assertRaises(Handoff):
            update()
        handoff.assert_called_once_with(self.fixture.new, self.fixture.old)


if __name__ == '__main__':
    unittest.main()

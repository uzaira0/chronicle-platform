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
import shlex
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
    hold_rollback_dump,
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
        hold_rollback_dump(self.marker)
        receipts.write_json(self.marker / reconcile.RECOVERY_FILE,
                            {'previous': str(self.old), 'owner': str(self.new), 'phase': reconcile.RECOVERY_PHASE,
                             'previous_database_id': '123', 'dump': '/backups/reviewed.sql.gz', 'sha256': 'a' * 64})
        # An installed schedule: the rollback rewrites it to start the previous release.
        (self.state / 'reconcile.sh').write_text(f'cd {self.new}\n')
        self.environment = compose_shim.install(root / 'bin', starting=starting)
        verified = subprocess.CompletedProcess(['verify'], 0, '')
        self.patches = [patch.object(Path, 'cwd', return_value=self.new),
                        patch('chronicle_ops.restore.require_restore_runtime'),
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
            launcher = fixture.old / 'chronicle'
            launcher.write_text('#!/bin/bash\nexit 0\n')
            launcher.chmod(0o755)
            status, text = fixture.run()
            self.assertEqual(0, status, text)
            self.assertTrue(fixture.started_previous(), 'the previous release was never started')
            self.assertEqual(fixture.old, fixture.owner())
            self.assertFalse(fixture.marker.exists(), 'the rollback journal was left open')
            self.assertFalse(fence_path(fixture.state).exists(), 'participant ingress stayed closed')
            self.assertIn('Read-only file system', text)
            self.assertIn(f'\n       {shlex.quote(str(launcher))} up\n', text)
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

    def test_previous_start_charges_the_recovery_probe_to_the_same_deadline(self):
        from chronicle_ops.startup import active_startup
        with tempfile.TemporaryDirectory() as folder:
            fixture = RollbackFixture(Path(folder).resolve())
            with (fixture.old / '.env').open('a') as settings:
                settings.write('START_WAIT_TIMEOUT_SECONDS=60\n')
            record = json.loads((fixture.marker / reconcile.RECOVERY_FILE).read_text())
            operation = Rollback(fixture.old, fixture.new, fixture.state, record, True)
            clock = [0]
            for spent in (57, 60):
                clock[0] = 0
                def probe(*args, reverting, elapsed=spent):
                    self.assertTrue(reverting)
                    self.assertIsNotNone(active_startup.get())
                    budget, stage = active_startup.get()
                    self.assertEqual(('PostgreSQL', 60), (stage, budget.limit))
                    clock[0] += elapsed
                with self.subTest(spent=spent), patch('chronicle_ops.startup.time.monotonic', side_effect=lambda: clock[0]), \
                        patch('chronicle_ops.database_identity.verify_recovery', probe), \
                        patch('chronicle_ops.upgrade.start_release') as start:
                    if spent == 60:
                        with self.assertRaisesRegex(ValueError, 'PostgreSQL after 60.0s .*limit 60s'):
                            operation.start_previous()
                        start.assert_not_called()
                    else:
                        operation.start_previous()
                        self.assertEqual(3, start.call_args.kwargs['budget'].remaining('backend'))
                self.assertIsNone(active_startup.get())

    def test_resume_cannot_replace_the_journal_dump_or_digest(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = RollbackFixture(Path(folder).resolve())
            journal = fixture.marker / reconcile.RECOVERY_FILE
            original = journal.read_bytes()
            for change in (dict(dump='/backups/other.sql.gz'), dict(digest='f' * 64)):
                with self.subTest(change=change):
                    status, text = fixture.run(**change)
                    self.assertIsInstance(status, ValueError, text)
                    self.assertIn('dump or digest', str(status))
                    self.assertEqual(original, journal.read_bytes())
                    self.assertFalse(fence_path(fixture.state).exists())

    def test_completion_survives_interruption_on_either_side_of_lock_release(self):
        phase = 'rollback-restore'
        for released in (False, True):
            with self.subTest(phase=phase, released=released), tempfile.TemporaryDirectory() as folder:
                fixture = RollbackFixture(Path(folder).resolve())
                backups = fixture.state / 'backups'
                dump = backups / 'reviewed.sql.gz'
                dump.write_bytes(gzip.compress(DUMP))
                journal = fixture.marker / reconcile.RECOVERY_FILE
                record = json.loads(journal.read_text())
                record.update(phase=phase, sha256=hashlib.sha256(dump.read_bytes()).hexdigest())
                receipts.write_json(journal, record)
                release_lock = Restore.release

                def interrupt(operation):
                    checkpoint = json.loads(journal.read_text())
                    self.assertEqual('123', checkpoint['restored_database_id'])
                    self.assertEqual(phase, checkpoint['phase'])
                    self.assertEqual('database-restored', (operation.lock / 'phase').read_text().strip())
                    if released:
                        self.assertTrue(release_lock(operation))
                    raise OSError('interrupted')

                def compose(*args, **kwargs):
                    output = 'postgres\nbackend\nweb\nrestore' if 'config' in args else 'postgres'
                    return SimpleNamespace(returncode=0, stdout=output)

                rollback = Rollback.__new__(Rollback)
                rollback.state, rollback.current, rollback.previous = fixture.state, fixture.new, fixture.old
                rollback.current_settings = read_env(fixture.new / '.env')
                rollback.marker, rollback.record, rollback.assume_yes = fixture.marker, record, True
                with patch('chronicle_ops.restore.compose', side_effect=compose) as dc, Captured(), \
                        patch('chronicle_ops.restore.finish_operation'), \
                        patch('chronicle_ops.restore.require_restore_runtime'), \
                        patch('chronicle_ops.database_identity.restore_preflight', return_value=('123', False)), \
                        patch('chronicle_ops.database_identity.restore_target', return_value='123') as probe, \
                        patch('chronicle_ops.database_identity.config_json', return_value={}), \
                        patch('chronicle_ops.database_identity.running_cluster', return_value='123'):
                    with patch.object(Restore, 'release', interrupt), self.assertRaisesRegex(OSError, 'interrupted'):
                        rollback.restore_dump()
                    self.assertEqual(not released, (fixture.state / reconcile.RESTORE_LOCK).exists())
                    rollback.record = json.loads(journal.read_text())
                    rollback.restore_dump()
                probe.assert_called_once()
                self.assertEqual('123', probe.call_args.kwargs['expected'])
                self.assertEqual(1, sum('run' in call.args for call in dc.call_args_list))
                self.assertFalse((fixture.state / reconcile.RESTORE_LOCK).exists())

    def test_failed_candidate_shutdown_keeps_ingress_closed_until_the_old_cluster_is_back(self):
        from chronicle_ops import database_identity
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        fixture = RollbackFixture(Path(folder.name).resolve())
        journal = fixture.marker / reconcile.RECOVERY_FILE
        record = json.loads(journal.read_text())
        journal.write_text(json.dumps(dict(record, fresh_database=True, candidate_database_id='456')))
        database_identity.store_identity(fixture.state, '456')
        status, text = fixture.run(patch('chronicle_ops.restore.Rollback.stop_candidate', side_effect=OSError('candidate shutdown failed')))
        self.assertIsInstance(status, OSError, text)
        self.assertEqual('rollback-restored', json.loads(journal.read_text())['phase'])
        self.assertTrue(fence_path(fixture.state).exists())
        status, text = fixture.run()
        self.assertEqual(0, status, text)
        self.assertEqual('123', database_identity.recorded(fixture.state))
        self.assertFalse(fence_path(fixture.state).exists())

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
        receipts.remove_dump_hold(self.fixture.marker)
        release.set_current_owner(self.fixture.new, self.fixture.state)
        dump = self.fixture.state / 'backups/reviewed.sql.gz'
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

    def test_rollback_refuses_a_linked_state_directory_before_locking(self):
        link = self.fixture.old / 'linked-state'
        link.symlink_to(self.fixture.state)
        settings = self.fixture.old / '.env'
        settings.write_text(settings.read_text().replace(str(self.fixture.state), str(link)))
        status, text = self.fixture.run(*self.extra, digest=self.digest)
        self.assertIsInstance(status, ValueError, text)
        self.assertIn('symlink', str(status))
        self.assertFalse(self.fixture.marker.exists())

    def test_rollback_refuses_latest_repointed_during_confirmation_before_fencing(self):
        root = self.fixture.state / 'backups'
        alias = root / 'latest.sql.gz'
        alias.symlink_to('reviewed.sql.gz')
        (root / 'newer.sql.gz').write_bytes((root / 'reviewed.sql.gz').read_bytes())

        def advance(_prompt):
            alias.unlink()
            alias.symlink_to('newer.sql.gz')
            return 'y'

        with patch('sys.stdin', Terminal('y\n')), patch('builtins.input', advance):
            status, text = self.fixture.run(*self.extra, dump='/backups/latest.sql.gz',
                                            digest=self.digest, assume_yes=False)
        self.assertIsInstance(status, ValueError, text)
        self.assertIn('changed during confirmation', str(status))
        self.assertFalse(self.fixture.marker.exists())
        self.assertFalse(receipts.dump_hold(self.fixture.marker).exists())
        self.assertFalse(fence_path(self.fixture.state).exists())
        self.assertEqual(self.fixture.new, self.fixture.owner())

    def test_advanced_alias_after_publication_keeps_ingress_open_on_first_run_and_resumption(self):
        root = self.fixture.state / 'backups'
        alias = root / 'latest.sql.gz'
        alias.symlink_to('reviewed.sql.gz')
        (root / 'newer.sql.gz').write_bytes(alias.read_bytes())

        def publish(*args, **kwargs):
            receipts.publish_journal(*args, **kwargs)
            alias.unlink()
            alias.symlink_to('newer.sql.gz')

        with patch('chronicle_ops.restore.publish_journal', publish):
            status, text = self.fixture.run(*self.extra, dump='/backups/latest.sql.gz', digest=self.digest)
        self.assertIsInstance(status, ValueError, text)
        self.assertIn('no longer matches', str(status))
        self.assertFalse(fence_path(self.fixture.state).exists())
        hold = receipts.dump_hold(self.fixture.marker)
        original = hold.read_bytes()
        with self.assertRaisesRegex(ValueError, 'no longer matches'):
            self.finish_with_update()
        self.assertEqual(original, hold.read_bytes())
        self.assertFalse(fence_path(self.fixture.state).exists())
        self.assertFalse((self.fixture.state / reconcile.STOP_MARKER).exists())
        self.assertEqual(self.fixture.new, self.fixture.owner())
        alias.unlink()
        alias.symlink_to('reviewed.sql.gz')
        import fcntl

        from chronicle_ops.ingress import close_ingress

        def close_while_locked(state):
            guard = os.open(hold.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
                close_ingress(state)
            finally:
                os.close(guard)

        close = MagicMock(side_effect=close_while_locked)
        status, updates, text = self.finish_with_update(patch('chronicle_ops.ingress.close_ingress', close))
        close.assert_called_once_with(self.fixture.state)
        self.assertEqual((0, []), (status, updates), text)
        self.assertFalse(hold.exists())

    def test_pruning_during_confirmation_refuses_rollback_before_closing_ingress(self):
        dump = self.fixture.state / 'backups/reviewed.sql.gz'
        def prune(_prompt):
            dump.unlink()
            return 'y'

        with patch('sys.stdin', Terminal('y\n')), patch('builtins.input', prune):
            status, text = self.fixture.run(*self.extra, digest=self.digest, assume_yes=False)
        self.assertIsInstance(status, FileNotFoundError, text)
        self.assertFalse(self.fixture.marker.exists())
        self.assertFalse(receipts.dump_hold(self.fixture.marker).exists())
        self.assertFalse(fence_path(self.fixture.state).exists())
        self.assertEqual(self.fixture.new, self.fixture.owner())

    def test_manual_cross_major_rollback_never_reads_a_dump_or_closes_ingress(self):
        with patch('chronicle_ops.restore.database_moved', return_value=True), \
             patch('chronicle_ops.restore.announce_discarded_data') as announce, \
             patch('chronicle_ops.ingress.close_ingress') as shutdown, patch.object(Rollback, 'approve') as approve:
            status, text = self.fixture.run(self.extra[0], digest=self.digest)
            self.assertIsInstance(status, ValueError, text)
            self.assertIn('withdrawals and erasures', str(status))
            announce.assert_not_called()
            shutdown.assert_not_called()
            approve.assert_not_called()
            self.assertFalse(fence_path(self.fixture.state).exists())
            self.assertFalse(self.fixture.marker.exists())

    def test_refusal_never_claims_an_unowned_state_or_creates_a_lock(self):
        state = self.fixture.state
        (state / release.OWNER_FILE).unlink()
        before = sorted(state.iterdir())
        with patch('chronicle_ops.restore.database_moved', return_value=True):
            status, text = self.fixture.run(self.extra[0], digest=self.digest)
        self.assertIsInstance(status, ValueError, text)
        self.assertIn('withdrawals and erasures', str(status))
        self.assertEqual(before, sorted(state.iterdir()))

    def test_committed_upgrade_refuses_manual_rollback_before_taking_the_lock(self):
        self.fixture.marker.mkdir()
        path = self.fixture.marker / reconcile.RECOVERY_FILE
        record = {'previous': str(self.fixture.old), 'owner': str(self.fixture.new), 'phase': 'committed'}
        receipts.write_json(path, record)
        with patch('chronicle_ops.restore.acquire_operation_lock') as lock:
            status, text = self.fixture.run(self.extra[0], digest=self.digest)
        self.assertIsInstance(status, ValueError, text)
        self.assertIn('journal is not awaiting rollback', str(status))
        lock.assert_not_called()
        self.assertEqual(record, json.loads(path.read_text()))

    def test_resumed_manual_rollback_rechecks_compatibility_before_replay(self):
        self.fixture.marker.mkdir()
        path = self.fixture.marker / reconcile.RECOVERY_FILE
        record = {'previous': str(self.fixture.old), 'owner': str(self.fixture.new), 'phase': 'rollback-restore',
                  'operation': 'rollback', 'dump': '/backups/reviewed.sql.gz', 'sha256': self.digest}
        receipts.write_json(path, record)
        with patch('chronicle_ops.restore.database_moved', return_value=True), \
             patch('chronicle_ops.ingress.close_ingress') as shutdown:
            status, text = self.fixture.run(self.extra[0], digest=self.digest)
        self.assertIsInstance(status, ValueError, text)
        self.assertIn('manual rollback across PostgreSQL majors is unsafe', str(status))
        shutdown.assert_not_called()
        self.assertEqual(record, json.loads(path.read_text()))

    def test_update_checks_pending_replay_before_changing_ingress(self):
        from chronicle_ops.ingress import close_ingress
        self.fixture.marker.mkdir()
        path = self.fixture.marker / reconcile.RECOVERY_FILE
        for phase in (reconcile.RECOVERY_PHASE, 'rollback-restore'):
            record = {'previous': str(self.fixture.old), 'owner': str(self.fixture.new), 'phase': phase,
                      'dump': '/backups/reviewed.sql.gz', 'sha256': self.digest}
            receipts.write_json(path, record)
            for fenced in (False, True):
                fence_path(self.fixture.state).unlink(missing_ok=True)
                if fenced:
                    close_ingress(self.fixture.state)
                with self.subTest(phase=phase, fenced=fenced), self.assertRaisesRegex(ValueError, 'across PostgreSQL'):
                    self.finish_with_update(patch('chronicle_ops.restore.database_moved', return_value=True))
                self.assertEqual(fenced, fence_path(self.fixture.state).exists())
                self.assertEqual(record, json.loads(path.read_text()))

    def test_invalid_previous_verification_limit_refuses_before_approval(self):
        with (self.fixture.old / '.env').open('a') as settings:
            settings.write('\nBACKUP_VERIFY_TIMEOUT_SECONDS=1h\n')
        with patch.object(Restore, 'confirm') as confirm:
            status, text = self.fixture.run(*self.extra, digest=self.digest)
        self.assertIsInstance(status, ValueError, text)
        self.assertIn('BACKUP_VERIFY_TIMEOUT_SECONDS', str(status))
        confirm.assert_not_called()
        self.assertFalse(self.fixture.marker.exists())
        self.assertFalse(fence_path(self.fixture.state).exists())
        self.assertEqual(self.fixture.new, self.fixture.owner())

    def test_invalid_previous_verification_limit_blocks_manual_resumption_before_effects(self):
        self.fixture.marker.mkdir()
        journal = self.fixture.marker / reconcile.RECOVERY_FILE
        with (self.fixture.old / '.env').open('a') as settings:
            settings.write('BACKUP_VERIFY_TIMEOUT_SECONDS=1h\n')
        for phase in ('rollback-restore', 'rollback-owner'):
            record = {'previous': str(self.fixture.old), 'owner': str(self.fixture.new), 'phase': phase,
                      'operation': 'rollback', 'dump': '/backups/reviewed.sql.gz', 'sha256': self.digest}
            receipts.write_json(journal, record)
            original = journal.read_bytes()
            with self.subTest(phase=phase), patch('chronicle_ops.restore.acquire_operation_lock', return_value=None) as lock, \
                    patch('chronicle_ops.upgrade.close_ingress') as update_close, \
                    patch('chronicle_ops.upgrade.settle_failed_recovery') as settle, \
                    patch('chronicle_ops.ingress.close_ingress') as rollback_close, \
                    patch.object(Rollback, 'execute') as execute:
                status, text = self.fixture.run(*self.extra, digest=self.digest)
                self.assertIsInstance(status, ValueError, text)
                self.assertIn('BACKUP_VERIFY_TIMEOUT_SECONDS', str(status))
                with self.assertRaisesRegex(ValueError, 'BACKUP_VERIFY_TIMEOUT_SECONDS'):
                    self.finish_with_update()
                for effect in (lock, update_close, settle, rollback_close, execute):
                    effect.assert_not_called()
                self.assertEqual(original, journal.read_bytes())
                self.assertFalse((self.fixture.state / reconcile.STOP_MARKER).exists())
                self.assertEqual(self.fixture.new, self.fixture.owner())

    def test_update_cannot_follow_an_edited_previous_env_to_another_recovery_journal(self):
        from chronicle_ops import common, upgrade
        fixture = self.fixture
        alternate = fixture.state.parent / 'alternate'
        other_marker = alternate / reconcile.UPGRADE_LOCK
        other_marker.mkdir(parents=True)
        fixture.marker.mkdir()
        record = {'previous': str(fixture.old), 'owner': str(fixture.new), 'phase': 'rollback-restore',
                  'operation': 'rollback', 'dump': '/backups/reviewed.sql.gz', 'sha256': self.digest}
        for marker in (fixture.marker, other_marker):
            receipts.write_json(marker / reconcile.RECOVERY_FILE, record)
        settings = read_env(fixture.old / '.env')
        with fixture.active(*self.extra), patch('chronicle_ops.upgrade.close_ingress') as close, \
                patch('chronicle_ops.upgrade.settle_failed_recovery') as settle, \
                patch('chronicle_ops.restore.acquire_operation_lock', return_value=None) as lock, \
                patch.object(Rollback, 'execute') as replay:
            descriptor = common.acquire_operation_lock(fixture.state)
            try:
                # Repoint even the candidate settings so they cannot corroborate the wrong state.
                for directory in (fixture.old, fixture.new):
                    path = directory / '.env'
                    path.write_text(path.read_text().replace(str(fixture.state), str(alternate)))
                with self.assertRaisesRegex(ValueError, 'locked recovery state'):
                    upgrade.recover_update(fixture.state)
                # Repeat at the handoff boundary, after recover_update already read the original settings.
                with self.assertRaisesRegex(ValueError, 'locked recovery state'):
                    upgrade.resume_recovery(fixture.state, fixture.marker, record, fixture.old, fixture.new,
                                            settings, WITH_MONITORING, 'fixture')
                self.assertTrue(common.holds_operation_lock(fixture.state))
                self.assertFalse((alternate / common.OPERATION_LOCK).exists())
                for effect in (close, settle, lock, replay):
                    effect.assert_not_called()
                for marker in (fixture.marker, other_marker):
                    self.assertEqual(record, json.loads((marker / reconcile.RECOVERY_FILE).read_text()))
                    self.assertFalse(fence_path(marker.parent).exists())
            finally:
                common.release_operation_lock(descriptor)

    def test_legacy_cross_major_rollback_journal_stays_intact(self):
        self.fixture.marker.mkdir()
        path = self.fixture.marker / reconcile.RECOVERY_FILE
        for fields in (dict(restore_into='previous'), dict(previous_major_restored=True)):
            with self.subTest(fields=fields), patch('chronicle_ops.ingress.close_ingress') as shutdown:
                record = dict(previous=str(self.fixture.old), owner=str(self.fixture.new), phase='rollback-owner',
                              operation='rollback', dump='/backups/reviewed.sql.gz', sha256=self.digest, **fields)
                receipts.write_json(path, record)
                status, text = self.fixture.run(self.extra[0], digest=self.digest)
                self.assertIsInstance(status, ValueError, text)
                self.assertIn('manual rollback across PostgreSQL majors is unsafe', str(status))
                shutdown.assert_not_called()
                self.assertEqual(record, json.loads(path.read_text()))

    def test_repointed_overlay_cannot_hide_a_recorded_major_change(self):
        from chronicle_ops.database_identity import MARKER
        from chronicle_ops.restore import database_moved
        old, current = self.fixture.old, self.fixture.new
        manifest = old.parent / 'release-manifest.json'
        manifest.write_text(json.dumps({'release_version': '2026.12.4'}))
        inventory = (self.fixture.state / MARKER).with_name('volumes-from-2026.12.4.json')
        # Both overlays now name the same volumes, including the previous release's overlay.
        config = {'services': {'postgres': {'image': 'fixture', 'volumes': [
            {'type': 'volume', 'source': 'pg18', 'target': '/data/db'},
            {'type': 'volume', 'source': 'keys18', 'target': '/var/lib/postgresql/tde-keyring'}]}}}
        data = SimpleNamespace(returncode=0, stdout='18\npostgres (PostgreSQL) 17.1')
        with patch('chronicle_ops.release.compose_release', return_value=SimpleNamespace(stdout=json.dumps(config))), \
                patch('chronicle_ops.database_identity.volume_probe', return_value=data):
            from chronicle_ops.upgrade import record_major_transition
            for index, previous_id in enumerate(('456', '123')):
                receipts.write_json(inventory.with_name(f'volumes-from-2026.12.4-attempt{index}.json'),
                                    {'previous': str(old), 'project': 'fixture', 'previous_database_id': previous_id})
            self.assertTrue(database_moved(old, current, 'fixture'), 'PG17 cannot replay onto PG18 storage')
            data.stdout = '18\npostgres (PostgreSQL) 18.1'
            self.assertFalse(database_moved(old, current, 'fixture'), 'failed attempts must not block same-major rollback')
            transition = {'major_from': '2026.12.4', 'previous': str(old), 'previous_database_id': '456',
                          'candidate_postgres_major': 18, 'owner': str(current.parent / 'before-repair')}
            for project, system_id, moved in (('elsewhere', '123', False), ('fixture', '4567', False),
                                             ('fixture', '123', True)):
                record_major_transition(self.fixture.state, dict(transition, project=project, candidate_database_id=system_id))
                self.assertEqual(moved, database_moved(old, current, 'fixture'))
            inventory.with_name('committed-from-2026.12.4.json').unlink()
            receipts.write_text(inventory.with_name('previous-2026.12.4'), '456\n')
            self.assertTrue(database_moved(old, current, 'fixture'))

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

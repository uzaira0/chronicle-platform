"""Update and rollback never wait for db-backup's first dump (O10d).

db-backup is healthy only after a fresh full dump passes a restore check (backups.yml healthcheck,
backup-image/selfcheck.py health), which takes up to BACKUP_VERIFY_TIMEOUT_SECONDS. The update has
already taken its own quiesced dump, so waiting on it held ingress closed and rolled a good update
back when the dump was slow. db-backup is now started with the release and reported after the
commit, as monitoring is; backups still run, and doctor and verify still report them.

Every case runs the real operator code against compose_shim's fake `docker` on PATH."""
import gzip
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import compose_shim
from chronicle_ops import database_identity, dump, upgrade, verify
from chronicle_ops.ingress import fence_path
from test_monitoring_startup import BASE, Captured, release_directory, wait_calls
from test_restore import DUMP
from test_rollback_serving import RollbackFixture

WITH_BACKUPS = BASE + ['overlays/backups.yml']


def up_calls_for(environment, service):
    return [command for command in compose_shim.compose_calls(environment, 'up') if service in command]


class UpdateStartTests(unittest.TestCase):
    def start(self, **scenario):
        from chronicle_ops.upgrade import report_release_readiness, start_release
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        directory = release_directory(root / 'candidate', WITH_BACKUPS)
        environment = compose_shim.install(root / 'bin', **scenario)
        with patch.dict(os.environ, environment), Captured() as output:
            start_release(directory, 'fixture', WITH_BACKUPS, '60')
            # What Upgrade.start and Rollback.execute print after their commit.
            report_release_readiness(directory, 'fixture', WITH_BACKUPS)
        return environment, output.text

    def test_a_first_dump_still_running_does_not_fail_the_update_start(self):
        environment, _ = self.start(starting=['db-backup'])
        for command in wait_calls(environment):
            self.assertNotIn('db-backup', command)
        [core_wait] = wait_calls(environment)
        self.assertNotIn('postgres', core_wait)
        self.assertIn('--no-deps', core_wait)
        self.assertIn('backend', core_wait)
        started = up_calls_for(environment, 'db-backup')
        self.assertTrue(started, 'db-backup was never started, so no backup would run')
        self.assertNotIn('--wait', started[0])
        # Started after the core services are healthy, without waiting on its dependencies again.
        self.assertIn('--no-deps', started[0])

    def test_a_failed_db_backup_only_warns_and_names_its_log(self):
        _, text = self.start(unhealthy=["db-backup"])
        self.assertIn('▲ db-backup is not working (unhealthy)', text)
        self.assertIn('       chronicle logs db-backup', text)

    def test_a_core_service_still_fails_the_update(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.start(unhealthy=['backend'], starting=['db-backup'])


class RollbackTests(unittest.TestCase):
    def test_a_rollback_ends_serving_while_db_backup_takes_its_first_dump(self):
        import shlex

        with tempfile.TemporaryDirectory() as folder:
            fixture = RollbackFixture(Path(folder).resolve(), WITH_BACKUPS, starting=['db-backup'])
            previous_launcher = fixture.old / 'chronicle'
            previous_launcher.write_text('#!/bin/sh\nexit 0\n')
            previous_launcher.chmod(0o755)
            status, text = fixture.run()
            self.assertEqual(0, status, text)
            self.assertFalse(fence_path(fixture.state).exists())
            self.assertFalse(fixture.marker.exists())
            for command in wait_calls(fixture.environment):
                self.assertNotIn('db-backup', command)
            # Reported after the commit, not waited for before it.
            self.assertIn('db-backup is making the first backup since this start', text)
            follow_up = text.split('To see when the backup has finished:\n', 1)[1].splitlines()[0]
            launcher, command = shlex.split(follow_up)
            self.assertEqual((str(fixture.old / 'chronicle'), 'doctor'), (launcher, command))


class ReadinessReportTests(unittest.TestCase):
    def test_a_starting_backup_is_a_note_and_a_failed_one_a_warning(self):
        from contextlib import redirect_stderr, redirect_stdout
        from types import SimpleNamespace

        from chronicle_ops.services import report_unawaited
        for row, expected, shown in (('db-backup\trunning\tstarting\t0', [('db-backup', 'starting')], '• db-backup is making the first backup'),
                                     ('db-backup\texited\t\t1', [('db-backup', 'exited with status 1')], '▲ db-backup is not working (exited with status 1)'),
                                     ('db-backup\trunning\thealthy\t0', [], '')):
            with self.subTest(row=row):
                output = io.StringIO()
                with redirect_stdout(output), redirect_stderr(output):
                    states = report_unawaited(lambda *_args, row=row, **_kwargs: SimpleNamespace(returncode=0, stdout=row + '\n'), ['db-backup'])
                self.assertEqual(expected, states)
                self.assertTrue(output.getvalue().lstrip().startswith(shown), output.getvalue())
                if not shown:
                    self.assertEqual('', output.getvalue())

    def test_only_db_backup_is_left_out_of_the_update_wait(self):
        from chronicle_ops.services import UNAWAITED_BY_UPDATE, awaited_by_update
        self.assertEqual({'db-backup'}, set(UNAWAITED_BY_UPDATE))
        self.assertEqual((['postgres', 'backend', 'web'], ['db-backup']),
                         awaited_by_update(['postgres', 'backend', 'db-backup', 'web']))


class PostureBaselineTests(unittest.TestCase):
    """Not waiting for db-backup leaves the verified-backup marker as it was before the update, so
    verify judges the same backup. A gap that existed before stays a warning; it never rolls back."""

    def transcript(self, backups, baseline):
        from contextlib import redirect_stdout

        from chronicle_ops.verify import reporter, verify_configured_backups
        settings = {'COMPOSE_FILE': 'docker-compose.yml:overlays/backups.yml', 'POSTGRES_DB': 'chronicle',
                    'BACKUP_SCHEDULE': '@daily'}
        report, failed, _ = reporter(baseline)
        output = io.StringIO()
        with patch.dict(os.environ, CHRONICLE_OPS_BACKUPS=str(backups)), \
             patch('chronicle_ops.verify.verify_backup_storage', return_value=0), redirect_stdout(output):
            verify_configured_backups(settings, report)
        return output.getvalue(), failed()

    def test_a_backup_gap_from_before_the_update_stays_a_warning(self):
        import time

        from chronicle_ops.verify import failed_checks, regressions
        with tempfile.TemporaryDirectory() as folder:
            backups = Path(folder).resolve() / 'backups'
            (backups / 'last').mkdir(parents=True)
            backups.chmod(0o700)
            for gap in ('missing', 'stale'):
                with self.subTest(gap=gap):
                    marker = backups / 'last' / 'chronicle-verified.json'
                    if gap == 'stale':
                        marker.write_text(json.dumps({'database': 'chronicle', 'verified_at': time.time() - 30 * 86400,
                                                      'file': 'chronicle-1.sql.gz', 'sha256': '0' * 64,
                                                      'uncompressed_bytes': 1}))
                    before, failed_before = self.transcript(backups, [])
                    self.assertTrue(failed_before, before)
                    baseline = failed_checks(before)
                    self.assertEqual(2, len(baseline), before)
                    self.assertTrue(baseline[0].startswith('verified backup unavailable:'), before)
                    self.assertEqual('Backup restore verification', baseline[1])
                    self.assertIn('✖ Chronicle could not confirm a recent backup', before)
                    after, failed_after = self.transcript(backups, baseline)
                    self.assertFalse(failed_after, after)
                    self.assertIn('▲ Chronicle could not confirm a recent backup', after)
                    self.assertIn('This check also failed before the update', after)
                    self.assertEqual([], failed_checks(after))
                    self.assertEqual([], regressions(0, after, baseline))


class MajorBackupAcceptanceTests(unittest.TestCase):
    """Exercise the update's real verification loop against synthetic Compose responses."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name).resolve()
        self.backups = self.state / 'backups'
        self.backups.mkdir(mode=0o700)
        path = self.backups / 'last/chronicle-1.sql.gz'
        path.parent.mkdir()
        path.write_bytes(gzip.compress(DUMP))
        dump.publish_backup(path, 'chronicle', {'system_identifier': '123'})
        self.marker = dump.backup_marker(self.backups, 'chronicle')
        self.previous = json.loads(self.marker.read_text())
        self.journal = self.state / upgrade.UPGRADE_LOCK / upgrade.RECOVERY_FILE
        self.journal.parent.mkdir()
        self.recovery = {'previous_database_id': '123', 'candidate_database_id': '456', 'fresh_database': True,
                             'owner': str(Path.cwd()), 'phase': upgrade.RECOVERY_PHASE}
        self.journal.write_text(json.dumps(self.recovery))
        database_identity.store_identity(self.state, '456')
        self.settings = {'COMPOSE_FILE': ':'.join(WITH_BACKUPS), 'POSTGRES_DB': 'chronicle'}
        env = patch.dict(os.environ, CHRONICLE_OPS_STATE=str(self.state), CHRONICLE_OPS_BACKUPS=str(self.backups))
        env.start()
        self.addCleanup(env.stop)
        self.row = 'db-backup\trunning\tstarting\t0'
        self.probe_status = 0
        self.context = verify.first_backup_context(self.backups, 'chronicle', self.recovery)

    def compose(self, *args, **kwargs):
        if args[0] == 'ps':
            if args[-1] == 'postgres':
                return subprocess.CompletedProcess(args, 0, 'postgres-id\n')
            self.assertEqual('db-backup', args[-1])
            return subprocess.CompletedProcess(args, 0, self.row + '\n')
        if args[:3] == ('exec', '-T', 'postgres'):
            return subprocess.CompletedProcess(args, 0, '1' if "amname='tde_heap'" in kwargs['input'] else '0')
        check = 'first-restic-running' if self.settings.get('CHRONICLE_BACKUP_ENGINE') == 'restic' else 'first-running'
        self.assertEqual(('exec', '-T', 'db-backup', 'python3', '/selfcheck.py', check,
                          'chronicle', '456'), args)
        self.assertGreater(kwargs['timeout'], 0)
        status = self.probe_status.pop(0) if isinstance(self.probe_status, list) else self.probe_status
        return subprocess.CompletedProcess(args, status, '')

    def run_verify(self, args, **_kwargs):
        output = io.StringIO()
        with patch('sys.stdout', output):
            report, failed, _ = verify.reporter()
            pending = verify.verify_configured_backups(self.settings, report)
            if self.settings.get('CHRONICLE_BACKUP_ENGINE') == 'restic':
                verify.verify_encryption(self.settings, report, first_pending=pending)
        return subprocess.CompletedProcess(args, int(failed()), output.getvalue())

    def accept(self, *, major=True, live='456', storage=0):
        def storage_check(path, waiver, *, report):
            if storage:
                return verify.storage_unconfirmed("verify.backup-storage.unconfirmed", "backup", report, folder=str(path))
            return 0

        with patch.object(upgrade, 'run', side_effect=self.run_verify), \
             patch.object(upgrade, 'VERIFY_SETTLE_SECONDS', 0), \
             patch.object(verify, 'compose', side_effect=self.compose), \
             patch.object(verify, 'postgres_sql', return_value=live), \
             patch.object(verify, 'verify_backup_storage', side_effect=storage_check), \
             patch('sys.stdout', new_callable=io.StringIO) as output:
            upgrade.verify_release('./chronicle', [], first_backup=self.context if major else None)
        return output.getvalue()

    def test_only_major_acceptance_defers_an_active_candidate_backup(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    self.previous.pop('system_identifier')
                    self.marker.write_text(json.dumps(self.previous))
                    self.context = verify.first_backup_context(self.backups, 'chronicle', self.recovery)
                text = self.accept()
                self.assertIn('first backup', text)
                self.assertIn('./chronicle doctor', text)
                self.assertNotIn('FAIL', text)
                self.assertNotIn(verify.FIRST_BACKUP_ENV, os.environ)
                with self.assertRaisesRegex(ValueError, 'Backup restore verification'):
                    self.accept(major=False)
                with self.assertRaisesRegex(ValueError, 'Backup storage encryption'):
                    self.accept(storage=1)

    def test_only_live_first_restic_publisher_defers_the_primary_keyring_check(self):
        self.settings.update(CHRONICLE_BACKUP_ENGINE='restic', POSTGRES_PASSWORD='fixture')
        with patch.object(verify.backup_setup, 'query', side_effect=ValueError('no keyring')) as keyring, \
             patch.object(verify.backup_setup, 'verified_restic_backup', side_effect=ValueError('no receipt')) as backup:
            text = self.accept()
            self.assertIn('keyring copy is unconfirmed', text)
            self.assertNotIn('FAIL', text)
            backup.assert_not_called()
            keyring.assert_not_called()
            for probes in ([1], [0, 1]):
                with self.subTest(probes=probes):
                    self.probe_status = probes
                    with self.assertRaisesRegex(ValueError, 'Backup restore verification'):
                        self.accept()
                    keyring.assert_called_once_with(verify.backup_setup.REPOSITORY, 'keyring-check')
                    keyring.reset_mock()
            backup.side_effect = None
            self.probe_status = [0, 1]
            with self.assertRaisesRegex(ValueError, 'active keyring'):
                self.accept()
            self.probe_status = [0, 1]
            keyring.side_effect = None
            self.assertNotIn('FAIL', self.accept())

    def test_long_first_backup_can_outlive_the_container_health_start_period(self):
        self.row = 'db-backup\trunning\tunhealthy\t0'
        self.assertIn('first backup', self.accept())
        with self.assertRaisesRegex(ValueError, 'Backup restore verification'):
            self.accept(major=False)
        with self.assertRaisesRegex(ValueError, 'Backup restore verification'):
            self.accept(live='789')

    def test_starting_alone_stale_failed_or_missing_jobs_are_insufficient(self):
        for row, status in ((self.row, 1), ('db-backup\trunning\tunhealthy\t0', 1),
                            ('db-backup\trunning\tunhealthy\t1', 0), ('db-backup\trunning\thealthy\t0', 0),
                            ('db-backup\texited\t\t1', 0), ('', 0)):
            with self.subTest(row=row, status=status), self.assertRaisesRegex(ValueError, 'Backup restore verification'):
                self.row, self.probe_status = row, status
                self.accept()
        self.assertNotIn(verify.FIRST_BACKUP_ENV, os.environ)

    def test_require_live_enrolled_candidate_and_active_major_journal(self):
        with self.assertRaisesRegex(ValueError, 'Backup restore verification'):
            self.accept(live='789')
        database_identity.store_identity(self.state, '789')
        with self.assertRaisesRegex(ValueError, 'Backup restore verification'):
            self.accept()
        database_identity.store_identity(self.state, '456')
        for change in ({'fresh_database': False}, {'owner': 'other'}, {'phase': upgrade.COMMITTED},
                       {'candidate_database_id': '789'}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'Backup restore verification'):
                self.journal.write_text(json.dumps(dict(self.recovery, **change)))
                self.accept()

    def test_changed_marker_or_broken_candidate_is_not_deferred(self):
        for identity in ('123', '456', '789'):
            with self.subTest(identity=identity), self.assertRaisesRegex(ValueError, 'Backup restore verification'):
                self.marker.write_text(json.dumps(dict(self.previous, system_identifier=identity, sha256='0' * 64)))
                self.accept()
        self.marker.write_text(json.dumps(dict(self.previous, system_identifier='456')))
        self.assertIn('recent backup that passed the restore test', self.accept())


if __name__ == '__main__':
    unittest.main()

"""PostgreSQL identity across setup, upgrade and verified restore."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'selfhost'))
from chronicle_ops import database_identity as db


class DatabaseIdentityTests(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.state = Path(state.name)
        (self.state / db.MARKER).parent.mkdir(mode=0o700)
        selected = patch.dict(os.environ, CHRONICLE_OPS_PROJECT='site')
        selected.start()
        self.addCleanup(selected.stop)
        self.config = {'services': {'postgres': {'image': 'fixture@sha256:' + 'a' * 64,
            'command': ['postgres', '-c', 'work_mem=8MB'], 'volumes': [
            {'target': '/data/db', 'type': 'volume', 'source': 'postgres_data'},
            {'target': db.KEYRING, 'type': 'volume', 'source': 'keys'}]},
            'db-init': {'volumes': [{'target': db.KEYRING, 'type': 'volume', 'source': 'keys'}]}},
            'volumes': {'postgres_data': {'name': 'site_postgres_data'}, 'keys': {'name': 'keys'}}}
        self.config['services']['config-guard'] = {'environment': {'RELEASE_VERSION': 'development'}}

    @patch.object(db, 'probe_image', lambda *_: 'fixture')
    def test_only_first_setup_may_initialize(self):
        with patch.object(db, 'run', return_value=subprocess.CompletedProcess([], 0, '')) as run:
            with self.assertRaisesRegex(ValueError, 'Missing PostgreSQL identity'):
                db.check(self.state, self.config)
            db.setup(self.state)
            (self.state / db.OWNER_FILE).touch()
            self.assertTrue(db.check(self.state, self.config))
            (self.state / db.MARKER).unlink()
            db.setup(self.state)
            self.assertIsNone(db.recorded(self.state))
            self.assertEqual(run.call_count, 2)

    @patch.object(db, 'probe_image', lambda *_: 'fixture')
    def test_missing_volume_is_never_mounted(self):
        db.write_text(self.state / db.MARKER, '123')
        with patch.object(db, 'run', return_value=subprocess.CompletedProcess([], 0, 'other\n')) as run:
            with self.assertRaisesRegex(ValueError, 'missing'):
                db.check(self.state, self.config)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][:3], ['docker', 'volume', 'ls'])

    @patch.object(db, 'probe_image', lambda *_: 'fixture')
    def test_read_only_probe_refuses_empty_and_different_clusters(self):
        db.write_text(self.state / db.MARKER, '123')
        for value, error in [('empty', 'empty'), ('Database system identifier: 456', 'Wrong'),
                             ('Database system identifier: 123', None)]:
            with patch.object(db, 'run', side_effect=[subprocess.CompletedProcess([], 0, v)
                                                     for v in ('site_postgres_data\n', value)]) as run:
                if error:
                    with self.assertRaisesRegex(ValueError, error):
                        db.check(self.state, self.config)
                else:
                    self.assertFalse(db.check(self.state, self.config))
                self.assertIn('type=volume,src=site_postgres_data,dst=/data/db,readonly,volume-nocopy',
                              run.call_args.args[0])
                self.assertEqual(db.recorded(self.state), '123')

    def test_upgrade_and_restore_require_matching_disk_and_running_cluster(self):
        with patch.object(db, 'verify_mount'), patch.object(db, 'volume_identity', return_value='123') as disk, \
                patch.object(db, 'run', return_value=subprocess.CompletedProcess([], 0, 'healthy')), \
                patch.object(db, 'postgres_sql', return_value='123') as sql:
            db.bind_running(self.state, 'postgres', self.config, legacy=True)
            self.assertEqual(db.recorded(self.state), '123')
            disk.return_value = '456'
            with self.assertRaisesRegex(ValueError, 'different volume'):
                db.bind_running(self.state, 'postgres', self.config, target='456')
            sql.return_value = '456'
            with self.assertRaisesRegex(ValueError, 'identity changed'):
                db.bind_running(self.state, 'postgres', self.config)
            self.assertEqual(db.recorded(self.state), '123')
            db.bind_running(self.state, 'postgres', self.config, target='456')
            self.assertEqual(db.recorded(self.state), '456')

    @patch.object(db, 'probe_image', lambda *_: 'fixture')
    def test_missing_marker_and_interrupted_first_start_need_healthy_running_proof(self):
        with patch.object(db, 'verify_mount'), patch.object(db, 'config_json', return_value=self.config), \
                patch.object(db, 'compose', return_value=subprocess.CompletedProcess([], 0, 'a' * 64)), \
                patch.object(db, 'postgres_sql', return_value='123'), \
                patch.object(db, 'run') as inspect:
            probe = 'Database system identifier: 123'
            inspect.side_effect = [subprocess.CompletedProcess([], 0, value)
                                   for value in ('site_postgres_data', probe,
                                                 'healthy', 'site_postgres_data', probe,
                                                 'healthy', 'site_postgres_data', 'a' * 12 + ' 123\n' + probe,
                                                 'keys', 'empty')]
            for action in ('check', 'rotate', 'backup'):
                with self.assertRaisesRegex(ValueError, 'Missing PostgreSQL'):
                    db.command(self.state, action)
            db.setup(self.state)
            with self.assertRaisesRegex(ValueError, 'Wrong PostgreSQL'):
                db.command(self.state, 'check')
            db.store_identity(self.state, 'starting-' + 'a' * 64)
            with self.assertRaisesRegex(ValueError, 'Cannot prove'):
                db.command(self.state, 'initialize')
            db.command(self.state, 'initialize')
            self.assertEqual(db.recorded(self.state), '123')

    def test_wrong_volume_blocks_recovery_before_replay_or_service_start(self):
        from chronicle_ops import restore, upgrade
        journal = {'phase': upgrade.PREPARED, 'previous_database_id': '123'}
        db.store_identity(self.state, '123')
        rollback = restore.Rollback.__new__(restore.Rollback)
        rollback.state = rollback.current = self.state
        rollback.record, rollback.project, rollback.current_settings = journal, 'fixture', {}
        with patch.object(upgrade, 'compose_release', return_value=subprocess.CompletedProcess(
                [], 0, json.dumps(self.config))), patch.object(db, 'volume_identity', return_value='456'), \
                patch.object(rollback, 'restore_dump') as replay, patch.object(upgrade, 'start_release') as start, \
                patch('chronicle_ops.env_migration.running_selection', return_value=[]):
            with self.assertRaisesRegex(ValueError, 'changed during recovery'):
                rollback.restore_database()
            with self.assertRaisesRegex(ValueError, 'changed during recovery'):
                upgrade.resume_recovery(self.state, None, journal, self.state, None, {}, [], 'fixture')
            replay.assert_not_called()
            start.assert_not_called()
            self.assertEqual(journal['phase'], upgrade.PREPARED)

    def test_journal_cannot_override_a_conflicting_or_lost_identity(self):
        from chronicle_ops import upgrade
        with patch.object(upgrade, 'compose_release') as dc:
            for record in ({}, {'previous_database_id': '123'}):
                with self.assertRaisesRegex(ValueError, 'changed during recovery'):
                    db.verify_recovery(self.state, record, self.state, 'fixture', [])
            db.store_identity(self.state, '456')
            with self.assertRaisesRegex(ValueError, 'changed during recovery'):
                db.verify_recovery(self.state, record, self.state, 'fixture', [])
            dc.assert_not_called()

    def test_unsafe_markers_are_refused_without_reading_a_fifo(self):
        marker = self.state / db.MARKER
        marker.write_text('123')
        marker.chmod(0o644)
        with self.assertRaises(ValueError):
            db.recorded(self.state)
        marker.unlink()
        os.mkfifo(marker, 0o600)
        with self.assertRaises(ValueError):
            db.recorded(self.state)
        marker.unlink()
        marker.symlink_to('absent')
        with self.assertRaises(OSError):
            db.recorded(self.state)

    def test_no_init_on_reconcile_backup_or_rotation(self):
        db.setup(self.state)
        with patch.object(db, 'config_json', return_value=self.config):
            for action in ('backup', 'rotate', 'prepared', 'disk'):
                with self.assertRaisesRegex(ValueError, 'explicit up'):
                    db.command(self.state, action)
            with patch.dict(os.environ, CHRONICLE_RECONCILE_RUN='true'):
                for action in ('check', 'reserve', 'initialize'):
                    with self.assertRaisesRegex(ValueError, 'explicit up'):
                        db.command(self.state, action)

    def first_start(self):
        db.setup(self.state)
        self.container = 'a' * 64
        self.mount = {'Type': 'volume', 'Destination': '/data/db', 'Name': 'site_postgres_data'}
        self.inspection = {'status': 'created', 'hostname': self.container[:12], 'pgdata': 'PGDATA=/data/db',
                           'image': self.config['services']['postgres']['image'],
                           'image_id': 'sha256:' + 'd' * 64, 'entrypoint': ['/entrypoint'],
                           'command': self.config['services']['postgres']['command'],
                           'labels': {'com.docker.compose.project': 'site', 'com.docker.compose.service': 'postgres',
                                      'com.docker.compose.config-hash': 'c' * 64,
                                      'com.docker.compose.project.working_dir': str(Path.cwd())}}
        self.contents, self.volume = 'empty', self.mount['Name']
        self.calls = []
        self.health = 'healthy'
        self.keyring = 'empty'
        self.wal = None
        self.sql_id = '123'
        self.provider = 'chronicle_keyring'
        self.digest = 'e' * 64

        def docker(args, **kwargs):
            self.calls.append(args)
            if args[:2] == ['docker', 'inspect']:
                if 'Health' in args[-2]:
                    output = (self.inspection['status'] + ' ' if '.State.Status' in args[-2] else '') + self.health
                elif 'Mounts' in args[-2]:
                    mounts = [self.mount]
                    if self.keyring:
                        mounts.append({'Type': 'volume', 'Destination': '/var/lib/postgresql/tde-keyring', 'Name': 'keys'})
                    output = json.dumps(mounts)
                else:
                    output = json.dumps(self.inspection)
            elif args[:3] == ['docker', 'image', 'inspect']:
                output = json.dumps({'id': 'sha256:' + 'd' * 64, 'entrypoint': ['/entrypoint'],
                                     'labels': {'org.opencontainers.image.revision': 'e' * 40,
                                                'io.chronicle.source.inputs-tree': 'f' * 40}})
            elif args[0] == 'git':
                output = 'e' * 40 + '\n' + 'f' * 40
            elif args[:2] == ['docker', 'start']:
                self.inspection['status'] = 'running'
                if self.contents == 'empty':
                    self.contents = self.container[:12] + ' 123\nDatabase system identifier: 123'
                output = self.container
            elif args[:3] == ['docker', 'volume', 'ls']:
                output = self.volume + ('\nkeys' if self.volume and self.keyring else '')
            elif args[:2] == ['docker', 'run']:
                output = self.keyring if any('src=keys,' in arg for arg in args) else self.contents
                if self.wal is not None and 'sha256sum' in args[-1]:
                    output = self.wal
            elif args[:2] == ['docker', 'ps']:
                output = ''
            else:
                self.fail(args[:3])
            return subprocess.CompletedProcess([], 0, output)

        def compose(*args, **kwargs):
            self.calls.append(args)
            if args[0] == 'create':
                self.volume = self.mount['Name']
            if args == ('config', '--hash', 'postgres') and kwargs.get('env', {}).get('POSTGRES_SHARED_BUFFERS') == '256MB':
                return subprocess.CompletedProcess([], 0, 'postgres ' + 'd' * 64)
            return subprocess.CompletedProcess([], 0, 'postgres ' + 'c' * 64)

        def sql(container, query):
            if 'pg_tde_key_info()' in query:
                return self.sql_id + '|' + self.provider
            if 'tde_heap' in query:
                return self.sql_id + '|plain'
            return self.sql_id

        for mock in (patch.object(db, 'config_json', return_value=self.config),
                     patch.object(db, 'postgres_container', side_effect=lambda stopped=False:
                                  self.container if stopped or self.inspection['status'] == 'running' else ''),
                     patch.object(db, 'postgres_sql', side_effect=sql),
                     patch.object(db, 'compose', side_effect=compose),
                     patch.object(db, 'run', side_effect=docker)):
            mock.start()
            self.addCleanup(mock.stop)

    def test_reservation_checks_mount_state_and_origin_before_first_start(self):
        self.first_start()
        for obj, key, changed in ((self.mount, 'Name', 'other'), (self.inspection, 'status', 'exited'),
                                  (self.inspection, 'hostname', 'custom'), (self.inspection, 'image', 'other'),
                                  (self.inspection, 'pgdata', 'PGDATA=/data/other'),
                                  (self.inspection, 'command', ['postgres', '-D', '/elsewhere']),
                                  (self.inspection['labels'], 'com.docker.compose.config-hash', 'stale'),
                                  (self.inspection['labels'], 'com.docker.compose.project', 'other'),
                                  (self.inspection['labels'], 'com.docker.compose.oneoff', 'True'),
                                  (self.inspection['labels'], 'com.docker.compose.project.working_dir', '/other')):
            with self.subTest(key=key), patch.dict(obj, {key: changed}), self.assertRaises(ValueError):
                db.command(self.state, 'reserve')
            self.assertEqual(db.recorded(self.state), db.FRESH)
        self.volume = ''
        with self.assertRaisesRegex(ValueError, 'missing'):
            db.command(self.state, 'reserve')

    def test_resume_requires_same_container_mount_and_init_proof_for_written_data(self):
        self.first_start()
        db.command(self.state, 'reserve')
        with redirect_stdout(StringIO()) as output:
            db.command(self.state, 'check')
        self.assertEqual(output.getvalue(), 'resume\n')
        with patch.dict(self.mount, Name='other'), self.assertRaises(ValueError):
            db.command(self.state, 'check')
        with patch.dict(self.inspection, hostname='other'), self.assertRaises(ValueError):
            db.command(self.state, 'check')
        self.inspection['status'] = 'exited'
        for data in ('empty', 'Database system identifier: 123', 'bbbbbbbbbbbb 123\nDatabase system identifier: 123'):
            self.contents = data
            with self.assertRaises(ValueError):
                db.command(self.state, 'check')
        self.contents = 'aaaaaaaaaaaa 123\nDatabase system identifier: 123'
        with redirect_stdout(StringIO()) as output:
            db.command(self.state, 'check')
        self.assertEqual(output.getvalue(), 'resume\n')
        self.container = 'b' * 64
        for action in ('check', 'initialize'):
            with self.assertRaises(ValueError):
                db.command(self.state, action)

    def test_removed_reservation_can_only_retry_on_same_proven_empty_volume(self):
        self.first_start()
        db.command(self.state, 'reserve')
        reserved = db.recorded(self.state)
        self.container = ''
        for volume, contents in (('', 'empty'), (self.volume, ''), (self.volume, 'Database system identifier: 123'),
                                 ('site_other_data', 'empty')):
            self.volume, self.contents = volume, contents
            with patch.dict(self.config['volumes']['postgres_data'], name=volume or self.mount['Name']), \
                    self.assertRaises(ValueError):
                db.command(self.state, 'check')
            self.assertEqual(db.recorded(self.state), reserved)
        self.volume = self.mount['Name']
        with redirect_stdout(StringIO()) as output:
            db.command(self.state, 'check')
        self.assertEqual(output.getvalue(), 'initialize\n')
        self.container = 'b' * 64
        self.inspection['hostname'] = self.container[:12]
        db.command(self.state, 'reserve')
        self.assertIn(self.container, db.recorded(self.state))

    def test_removed_initialized_reservation_keeps_original_proof_through_recreation(self):
        self.first_start()
        db.command(self.state, 'reserve')
        self.contents = 'aaaaaaaaaaaa 123\nDatabase system identifier: 123'
        self.container = ''
        with redirect_stdout(StringIO()) as output:
            db.command(self.state, 'check')
        self.assertEqual(output.getvalue(), 'initialize\n')
        self.container = 'b' * 64
        self.inspection['hostname'] = self.container[:12]
        for contents in ('empty', 'aaaaaaaaaaaa 456\nDatabase system identifier: 456'):
            self.contents = contents
            with self.assertRaises(ValueError):
                db.command(self.state, 'reserve')
        self.contents = 'aaaaaaaaaaaa 123\nDatabase system identifier: 123'
        db.command(self.state, 'reserve')
        with redirect_stdout(StringIO()) as output:
            db.command(self.state, 'prepared')
        self.assertEqual(output.getvalue(), self.container + '\n')
        self.inspection['status'] = 'running'
        for data in ('bbbbbbbbbbbb 123\nDatabase system identifier: 123',
                     'aaaaaaaaaaaa 456\nDatabase system identifier: 456'):
            self.contents = data
            self.sql_id = data.split()[1]
            with self.assertRaises(ValueError):
                db.command(self.state, 'initialize')
        self.sql_id = '123'
        self.contents = 'aaaaaaaaaaaa 123\nDatabase system identifier: 123'
        db.command(self.state, 'initialize')
        self.assertEqual(db.recorded(self.state), '123')

    def test_retained_stopped_container_cannot_redirect_start(self):
        self.first_start()
        db.store_identity(self.state, '123')
        self.contents = 'Database system identifier: 123'
        self.inspection['status'] = 'exited'
        with patch.dict(os.environ, CHRONICLE_OPS_POSTGRES_CONTAINER=self.container):
            for obj, key, value in ((self.inspection, 'command', ['postgres', '-D', '/other']),
                                    (self.inspection, 'pgdata', 'PGDATA=/other'),
                                    (self.inspection, 'image', 'other'), (self.inspection, 'image_id', 'other'),
                                    (self.inspection, 'entrypoint', ['other']),
                                    (self.inspection['labels'], 'com.docker.compose.config-hash', 'old')):
                for action in ('disk', 'prepared', 'start-pinned'):
                    with self.subTest(key=key, action=action), patch.dict(obj, {key: value}), self.assertRaises(ValueError):
                        db.command(self.state, action)
        self.assertFalse(any(args[:2] == ['docker', 'start'] for args in self.calls))

    def test_release_start_checks_target_directory_configuration_and_pins_container(self):
        self.first_start()
        db.store_identity(self.state, '123')
        self.contents = 'Database system identifier: 123'
        (self.state / '.env').write_text('CHRONICLE_STATE_DIR=.\n')
        self.inspection['labels']['com.docker.compose.project.working_dir'] = str(self.state.resolve())

        def compose_release(directory, project, names, *args, **kwargs):
            self.assertEqual((directory, project, names), (self.state, 'site', []))
            if args == ('config', '--format', 'json'):
                output = json.dumps(self.config)
            elif args == ('config', '--hash', 'postgres'):
                output = 'postgres ' + 'c' * 64
            else:
                self.assertEqual(args[0], 'ps')
                output = self.container
            return subprocess.CompletedProcess([], 0, output)

        with patch('chronicle_ops.upgrade.compose_release', compose_release), \
                patch.dict(os.environ, CHRONICLE_OPS_PROJECT='unrelated'):
            verify = db.before_start(self.state, 'site', [])
            with patch.dict(self.inspection, pgdata='PGDATA=/other'), self.assertRaises(ValueError):
                verify(prepared=True)
            self.assertEqual(verify(prepared=True), self.container)
            verify()
            self.health = 'unhealthy'
            with self.assertRaisesRegex(ValueError, 'health'):
                verify()
            self.health = 'healthy'
            self.container = 'b' * 64
            with self.assertRaises(ValueError):
                verify()

    def test_pinned_start_uses_the_verified_id_and_skips_a_running_container(self):
        self.first_start()
        db.command(self.state, 'reserve')
        with patch.dict(os.environ, CHRONICLE_OPS_POSTGRES_CONTAINER='b' * 64), self.assertRaises(ValueError):
            db.command(self.state, 'start-pinned')
        with patch.dict(os.environ, CHRONICLE_OPS_POSTGRES_CONTAINER=self.container):
            db.command(self.state, 'start-pinned')
            db.command(self.state, 'initialize')
            db.command(self.state, 'start-pinned')
        self.assertEqual([args for args in self.calls if args[:2] == ['docker', 'start']],
                         [['docker', 'start', self.container]])
        with patch.dict(os.environ, CHRONICLE_OPS_POSTGRES_CONTAINER='b' * 64), self.assertRaises(ValueError):
            db.command(self.state, 'backup')

    def test_disk_needs_an_existing_matching_mount_and_no_sql(self):
        db.store_identity(self.state, '123')
        with patch.object(db, 'config_json', return_value=self.config), \
                patch.object(db, 'postgres_container', return_value='pg') as container, \
                patch.object(db, 'volume_identity', return_value='123') as disk, \
                patch.object(db, 'run', return_value=subprocess.CompletedProcess([], 0, 'healthy')), \
                patch.object(db, 'verify_mount') as mount, patch.object(db, 'postgres_sql') as sql, \
                redirect_stdout(StringIO()) as output:
            with patch.dict(os.environ, CHRONICLE_OPS_POSTGRES_CONTAINER='pg'):
                db.command(self.state, 'disk')
            mount.assert_called_once_with('pg', self.config)
            self.assertEqual(output.getvalue(), '123\n')
            for changed in ('', 'another'):
                with patch.dict(os.environ, CHRONICLE_OPS_POSTGRES_CONTAINER=changed), self.assertRaises(ValueError):
                    db.command(self.state, 'disk')
            disk.return_value = '456'
            with self.assertRaises(ValueError):
                db.command(self.state, 'disk')
            disk.return_value = '123'
            container.return_value = ''
            for action in ('disk', 'prepared'):
                with self.assertRaises(ValueError):
                    db.command(self.state, action)
            sql.assert_not_called()

    @patch.object(db.time, 'sleep')
    def test_startup_rechecks_identity_after_interrupted_recreation(self, sleep):
        self.first_start()
        db.store_identity(self.state, '123')
        self.contents = 'Database system identifier: 123'
        self.inspection['status'] = 'running'
        disconnected = subprocess.CalledProcessError(2, ['psql'])
        with patch.object(db, 'postgres_sql', side_effect=[disconnected, '123']):
            db.command(self.state, 'check')
        sleep.assert_called_once_with(1)
        with patch.object(db, 'postgres_sql', side_effect=[disconnected, '456']):
            with self.assertRaisesRegex(ValueError, 'different volume'):
                db.command(self.state, 'check')
        self.health = 'starting'
        sleep.reset_mock()
        with self.assertRaisesRegex(ValueError, 'retry ./chronicle up'):
            db.command(self.state, 'check')
        self.assertEqual(sleep.call_count, 30)
        sleep.side_effect = lambda _: self.inspection.update(status='exited')
        db.command(self.state, 'check')
        self.assertEqual(db.recorded(self.state), '123')

    @patch.object(db.time, 'sleep')
    def test_interrupted_shutdown_rechecks_the_stopped_volume_before_startup(self, sleep):
        self.first_start()
        db.store_identity(self.state, '123')
        self.inspection['status'] = 'running'
        self.health = 'unhealthy'
        with self.assertRaisesRegex(ValueError, 'retry ./chronicle up'):
            db.command(self.state, 'check')
        self.assertEqual(sleep.call_count, 30)
        db.postgres_sql.assert_not_called()

        sleep.side_effect = lambda _: self.inspection.update(status='exited')
        for system in ('123', '456'):
            self.inspection['status'] = 'running'
            self.contents = 'Database system identifier: ' + system
            sleep.reset_mock()
            if system == '123':
                db.command(self.state, 'check')
            else:
                with self.assertRaisesRegex(ValueError, 'Wrong PostgreSQL cluster'):
                    db.command(self.state, 'check')
            sleep.assert_called_once_with(1)
            self.assertEqual(db.recorded(self.state), '123')
        db.postgres_sql.assert_not_called()

    def test_prepared_checks_stopped_disk_and_verifies_live_cluster_when_running(self):
        self.first_start()
        db.store_identity(self.state, '123')
        self.contents = 'Database system identifier: 123'
        with redirect_stdout(StringIO()) as output:
            db.command(self.state, 'prepared')
            db.postgres_sql.assert_not_called()
            self.inspection['status'] = 'running'
            self.sql_id = '456'
            with self.assertRaisesRegex(ValueError, 'different volume'):
                db.command(self.state, 'prepared')
            self.sql_id = '123'
            db.command(self.state, 'prepared')
        self.assertEqual(output.getvalue().splitlines(), [self.container, self.container])

    def test_restore_refuses_wrong_disk_before_start_and_rechecks_running_target(self):
        self.first_start()
        self.contents = 'Database system identifier: 456'
        db.store_identity(self.state, '123')
        with self.assertRaisesRegex(ValueError, 'Restore target changed'):
            db.restore_target(state=self.state, fresh=True)
        with self.assertRaisesRegex(ValueError, 'Restore target changed'):
            db.restore_target(expected='123')
        self.assertFalse(any(args[0] == 'run' or args[:2] == ['docker', 'start'] for args in self.calls))
        self.contents = 'Database system identifier: 123'
        self.sql_id = '456'
        with self.assertRaisesRegex(ValueError, 'different volume'):
            db.restore_target(expected='123')
        self.assertIn(['docker', 'start', self.container], self.calls)
        self.assertEqual(db.recorded(self.state), '123')

    def test_fresh_restore_needs_explicit_permission_and_keeps_proof_until_replay(self):
        self.first_start()
        with self.assertRaises(ValueError):
            db.restore_target(state=self.state)
        with self.assertRaises(ValueError):
            db.restore_target(fresh=True, state=self.state / 'missing')
        with self.assertRaises(ValueError):
            db.restore_target()
        self.assertEqual(db.restore_target(state=self.state, fresh=True), '123')
        self.assertEqual(db.recorded(self.state), db.FRESH)
        self.assertTrue(db.restore_reservation(self.state).startswith('starting-' + self.container))
        self.assertEqual(db.restore_preflight(self.state), ('123', True))
        for action in ('check', 'initialize', 'backup'):
            with self.assertRaisesRegex(ValueError, 'restore'):
                db.command(self.state, action)
        self.assertEqual(db.restore_target(state=self.state, fresh=True), '123')
        self.assertEqual(self.calls.count(['docker', 'start', self.container]), 1)
        self.contents = 'bbbbbbbbbbbb 123\nDatabase system identifier: 123'
        with self.assertRaisesRegex(ValueError, 'Cannot prove'):
            db.restore_target(state=self.state, fresh=True)
        self.contents = 'aaaaaaaaaaaa 123\nDatabase system identifier: 123'
        self.keyring = self.digest + ' /data/db/chronicle-keyring.per'
        with patch.object(db, 'reservation_config', return_value=('d' * 64, self.volume)), \
                self.assertRaisesRegex(ValueError, 'reservation'):
            db.record_init_keyring(self.state, '123', self.container)
        db.record_init_keyring(self.state, '123', self.container)
        with patch.object(db, 'reservation_config', return_value=('d' * 64, self.volume)), \
                self.assertRaisesRegex(ValueError, 'reservation'):
            db.running_cluster(self.state, self.config, target='123', pin=self.container)
        self.assertEqual(db.recorded(self.state), db.FRESH)
        db.running_cluster(self.state, self.config, target='123', pin=self.container)
        self.assertEqual(db.recorded(self.state), '123')
        self.assertIsNone(db.restore_reservation(self.state))

    def test_orphan_keyring_blocks_any_initialization_including_replacement(self):
        self.first_start()
        self.keyring = 'occupied'
        for action in ('check', 'reserve'):
            with self.assertRaisesRegex(ValueError, 'keyring'):
                db.command(self.state, action)
        with self.assertRaisesRegex(ValueError, 'keyring'):
            db.restore_preflight(self.state)
        db.store_identity(self.state, '456')
        with self.assertRaisesRegex(ValueError, 'keyring'):
            db.restore_preflight(self.state, replace=True)
        self.keyring = 'empty'
        self.assertEqual(db.restore_preflight(self.state, replace=True), (None, True))
        self.keyring = 'occupied'
        with self.assertRaisesRegex(ValueError, 'keyring'):
            db.restore_target(state=self.state, fresh=True, replace=True)
        self.assertFalse(any(args[:2] == ['docker', 'start'] for args in self.calls))
        self.assertEqual(db.recorded(self.state), '456')

    def test_keyring_must_be_shared_with_db_init_and_pinned_on_rotation(self):
        self.first_start()
        db.store_identity(self.state, '123')
        self.inspection['status'] = 'running'
        self.contents = 'Database system identifier: 123'
        self.keyring = 'occupied'
        db.command(self.state, 'keyring')
        with patch.dict(os.environ, CHRONICLE_OPS_POSTGRES_CONTAINER='other'), self.assertRaises(ValueError):
            db.command(self.state, 'keyring')
        mounts = self.config['services']['db-init']['volumes']
        for change in ({'type': 'bind'}, {'source': 'postgres_data'}, {'volume': {'subpath': 'a'}}):
            with patch.dict(mounts[0], change), self.assertRaises(ValueError):
                db.command(self.state, 'keyring')
        mounts.append({'target': db.KEYRING + '/file', 'type': 'bind'})
        with self.assertRaises(ValueError):
            db.command(self.state, 'keyring')

    def test_preflight_is_read_only_and_replacement_binds_only_after_replay(self):
        self.first_start()
        self.contents = 'Database system identifier: 123'
        self.keyring = self.digest + ' /data/db/chronicle-keyring.per'
        self.inspection['status'] = 'running'
        for marker in (None, '456'):
            if marker:
                db.store_identity(self.state, marker)
            else:
                (self.state / db.MARKER).unlink()
            with self.assertRaises(ValueError):
                db.restore_preflight(self.state)
            self.assertEqual(db.restore_preflight(self.state, replace=True, keyring_sha256=self.digest), ('123', False))
            self.assertEqual(db.recorded(self.state), marker)
            self.assertIsNone(db.restore_reservation(self.state))
        self.health = 'unhealthy'
        with self.assertRaisesRegex(ValueError, 'health'):
            db.restore_preflight(self.state, replace=True, keyring_sha256=self.digest)
        self.health = 'healthy'
        self.sql_id = '456'
        with self.assertRaises(ValueError):
            db.restore_preflight(self.state, replace=True, keyring_sha256=self.digest)
        self.sql_id = '123'
        pins = []
        db.restore_target('123', state=self.state, replace=True, keyring_sha256=self.digest, verified=pins.append)
        self.assertEqual(pins, [self.container])
        self.assertEqual(db.recorded(self.state), '456')
        with self.assertRaises(ValueError):
            db.running_cluster(self.state, self.config, target='123', pin='other')
        db.running_cluster(self.state, self.config, target='123', pin=self.container)
        self.assertEqual(db.recorded(self.state), '123')

    def test_replacing_lost_volume_pins_new_cluster_across_retries(self):
        self.first_start()
        db.store_identity(self.state, '456')
        self.volume = ''
        with patch.object(db, 'postgres_container', return_value=''):
            with self.assertRaises(ValueError):
                db.restore_preflight(self.state)
            self.assertEqual(db.restore_preflight(self.state, replace=True), (None, True))
        self.assertIsNone(db.restore_reservation(self.state))
        self.assertEqual(db.recorded(self.state), '456')
        self.assertFalse(any(call[0] in ('create', 'run') for call in self.calls))
        self.volume = self.mount['Name']
        self.assertEqual(db.restore_target(state=self.state, fresh=True, replace=True), '123')
        self.assertEqual(db.recorded(self.state), '456')
        with self.assertRaises(ValueError):
            db.restore_preflight(self.state)
        self.keyring = self.digest + ' /data/db/chronicle-keyring.per'
        db.record_init_keyring(self.state, '123', self.container)
        self.keyring = 'f' * 64 + ' /data/db/chronicle-keyring.per'
        with self.assertRaisesRegex(ValueError, 'keyring'):
            db.restore_preflight(self.state, replace=True)
        self.keyring = self.digest + ' /data/db/chronicle-keyring.per'
        self.assertEqual(db.restore_preflight(self.state, replace=True), ('123', True))
        self.assertEqual(db.restore_target(expected='123', state=self.state, fresh=True, replace=True), '123')
        self.contents = 'aaaaaaaaaaaa 789\nDatabase system identifier: 789'
        self.sql_id = '789'
        with self.assertRaises(ValueError):
            db.restore_preflight(self.state, replace=True)
        with self.assertRaises(ValueError):
            db.running_cluster(self.state, self.config, target='789', pin=self.container)
        self.assertEqual(db.recorded(self.state), '456')

    def test_uninstall_blocks_restore_before_docker_access(self):
        (self.state / db.UNINSTALL).mkdir()
        with patch.object(db, 'config_json') as compose:
            with self.assertRaisesRegex(ValueError, 'uninstall'):
                db.restore_preflight(self.state, replace=True, abandon=True)
            with self.assertRaisesRegex(ValueError, 'uninstall'):
                db.restore_target(state=self.state, replace=True, fresh=True)
            compose.assert_not_called()

    def test_abandonment_requires_explicit_review_of_two_empty_volumes(self):
        self.first_start()
        with self.assertRaises(ValueError):
            db.restore_preflight(self.state, replace=True, abandon=True)
        db.command(self.state, 'reserve')
        prior = db.recorded(self.state)
        self.container = 'b' * 64
        self.inspection['hostname'] = self.container[:12]
        with self.assertRaises(ValueError):
            db.restore_preflight(self.state, abandon=True)
        with self.assertRaises(ValueError):
            db.restore_preflight(self.state, replace=True)
        for data, keys in [('partial', 'empty'), ('Database system identifier: 123', 'empty'), ('empty', 'occupied')]:
            self.contents, self.keyring = data, keys
            with self.assertRaises(ValueError):
                db.restore_preflight(self.state, replace=True, abandon=True)
            with self.assertRaises(ValueError):
                db.restore_target(state=self.state, fresh=True, replace=True, abandon=True)
        self.contents, self.keyring = 'empty', 'empty'
        self.assertEqual(db.restore_preflight(self.state, replace=True, abandon=True), (None, True))
        self.assertIsNone(db.restore_reservation(self.state))
        self.assertEqual(db.restore_target(state=self.state, fresh=True, replace=True, abandon=True), '123')
        self.assertEqual(db.recorded(self.state), prior)
        self.assertTrue(db.restore_reservation(self.state).startswith('starting-' + self.container))
        self.assertEqual(self.calls.count(['docker', 'start', self.container]), 1)

    def test_abandon_restore_reservation_after_incomplete_storage_is_preserved(self):
        self.first_start()
        with patch.object(db, 'start_pinned', side_effect=ValueError('interrupted')), self.assertRaises(ValueError):
            db.restore_target(state=self.state, fresh=True)
        pending = db.restore_reservation(self.state)
        self.volume = ''
        with patch.object(db, 'postgres_container', return_value=''):
            with self.assertRaises(ValueError):
                db.restore_preflight(self.state, replace=True)
            self.assertEqual(db.restore_preflight(self.state, replace=True, abandon=True), (None, True))
        self.assertEqual(db.restore_reservation(self.state), pending)
        self.container = 'b' * 64
        self.inspection['hostname'] = self.container[:12]
        self.volume = self.mount['Name']
        self.assertEqual(db.restore_target(state=self.state, fresh=True, replace=True, abandon=True), '123')
        self.assertNotEqual(db.restore_reservation(self.state), pending)

    def test_populated_replacement_proves_keyring_digest_and_active_provider(self):
        self.first_start()
        self.contents = 'Database system identifier: 123'
        self.inspection['status'] = 'exited'
        for keyring in ('empty', 'unreadable', 'b' * 64 + ' /data/db/chronicle-keyring.per'):
            self.keyring = keyring
            with self.assertRaisesRegex(ValueError, 'keyring'):
                db.restore_preflight(self.state, replace=True, keyring_sha256=self.digest)
            with self.assertRaisesRegex(ValueError, 'keyring'):
                db.restore_target('123', state=self.state, replace=True, keyring_sha256=self.digest)
        self.assertNotIn(['docker', 'start', self.container], self.calls)
        self.keyring = self.digest + ' /data/db/chronicle-keyring.per'
        self.inspection['status'] = 'running'
        with self.assertRaisesRegex(ValueError, 'keyring'):
            db.restore_preflight(self.state, replace=True)
        self.provider = 'unrelated'
        with self.assertRaisesRegex(ValueError, 'keyring'):
            db.restore_preflight(self.state, replace=True, keyring_sha256=self.digest)
        with self.assertRaisesRegex(ValueError, 'keyring'):
            db.restore_target('123', state=self.state, replace=True, keyring_sha256=self.digest)
        self.config['services']['db-init']['environment'] = {'ENABLE_ENCRYPTION': 'false'}
        with self.assertRaisesRegex(ValueError, 'keyring'):
            db.restore_preflight(self.state, replace=True)
        self.keyring = 'empty'
        self.assertEqual(db.restore_preflight(self.state, replace=True), ('123', False))

    def wal_init(self):
        self.contents = 'aaaaaaaaaaaa 123\nwal aaaaaaaaaaaa 123 292 ' + self.digest + '\nDatabase system identifier: 123'
        self.keyring = self.digest + ' /data/db/chronicle-keyring.per'
        self.wal = '292 ' + self.digest

    def test_first_start_accepts_only_the_initialized_wal_keyring(self):
        self.first_start()
        db.command(self.state, 'reserve')
        self.inspection['status'] = 'exited'
        self.wal_init()
        for changed in ('', '292 ' + 'b' * 64, '291 ' + self.digest):
            with patch.object(self, 'wal', changed), self.assertRaisesRegex(ValueError, 'keyring'):
                db.command(self.state, 'check')
        with redirect_stdout(StringIO()) as output:
            db.command(self.state, 'check')
        self.assertEqual('resume\n', output.getvalue())
        self.inspection['status'] = 'running'
        with patch.object(db, 'postgres_sql', side_effect=['123', '']), self.assertRaisesRegex(ValueError, 'provider'):
            db.command(self.state, 'initialize')
        db.command(self.state, 'initialize')
        self.assertEqual(db.recorded(self.state), '123')

    def test_fresh_restore_keeps_wal_proof_until_the_table_key_is_pinned(self):
        self.first_start()
        with patch.object(db, 'live_identity', side_effect=ValueError('interrupted')), self.assertRaises(ValueError):
            db.restore_target(state=self.state, fresh=True)
        self.wal_init()
        self.assertEqual(db.restore_preflight(self.state), ('123', True))
        self.assertEqual(db.restore_target(state=self.state, fresh=True), '123')
        self.wal = '292 ' + 'f' * 64
        with self.assertRaisesRegex(ValueError, 'keyring'):
            db.restore_target(state=self.state, fresh=True)
        self.wal = '584 ' + self.digest
        self.keyring = 'd' * 64 + ' /data/db/chronicle-keyring.per'
        with patch.object(self, 'provider', 'unexpected'), self.assertRaisesRegex(ValueError, 'provider'):
            db.restore_target(state=self.state, fresh=True)
        self.assertEqual(db.restore_target(state=self.state, fresh=True), '123')
        db.record_init_keyring(self.state, '123', self.container)
        self.assertEqual(db.restore_target(state=self.state, fresh=True), '123')
        self.keyring = 'c' * 64 + ' /data/db/chronicle-keyring.per'
        with self.assertRaisesRegex(ValueError, 'keyring'):
            db.restore_target(state=self.state, fresh=True)

    def test_first_restore_retry_before_db_init_cannot_adopt_an_orphan_keyring(self):
        self.first_start()
        with patch.object(db, 'live_identity', side_effect=ValueError('interrupted')), self.assertRaises(ValueError):
            db.restore_target(state=self.state, fresh=True)
        reservation = db.restore_reservation(self.state)
        self.assertEqual(self.inspection['status'], 'running')
        self.keyring = 'unexpected'
        with self.assertRaisesRegex(ValueError, 'keyring'):
            db.restore_preflight(self.state)
        self.keyring = 'empty'
        self.assertEqual(db.restore_preflight(self.state), ('123', True))
        self.assertEqual(db.restore_reservation(self.state), reservation)
        self.assertEqual(db.restore_target(expected='123', state=self.state, fresh=True), '123')

    def test_stopped_restore_preflight_requires_verified_container_and_paired_keyring(self):
        self.first_start()
        db.store_identity(self.state, '123')
        self.inspection['status'] = 'exited'
        self.contents = 'Database system identifier: 123'
        with patch.dict(self.inspection, pgdata='PGDATA=/wrong'), self.assertRaisesRegex(ValueError, 'match'):
            db.restore_preflight(self.state)
        self.assertEqual(db.restore_preflight(self.state), ('123', False))
        self.keyring = ''
        with self.assertRaisesRegex(ValueError, 'keyring'):
            db.restore_preflight(self.state, replace=True)
        self.assertFalse(any(call[0] in ('create', 'run') or call[:2] == ['docker', 'start'] for call in self.calls))
        self.keyring = 'existing-keyring'
        pins = []
        self.assertEqual(db.restore_target(expected='123', verified=pins.append), '123')
        self.assertEqual(pins, [self.container])
        self.assertIn(['docker', 'start', self.container], self.calls)
        self.assertFalse(any(call[0] == 'up' for call in self.calls))

    def test_restore_removes_only_the_old_servers_never_started_replacement(self):
        self.interrupted_recreation(changed_buffers=False)

    def test_restore_recovers_when_only_shared_buffers_changed_before_recreation(self):
        self.interrupted_recreation(changed_buffers=True)

    def interrupted_recreation(self, *, changed_buffers):
        from chronicle_ops import common
        self.first_start()
        db.store_identity(self.state, '123')
        self.inspection['status'] = 'exited'
        self.contents = 'Database system identifier: 123'
        other = 'b' * 64
        old = {'Id': self.container, 'Name': '/site-postgres-1', 'Labels': self.inspection['labels'],
               'State': {'Status': 'exited', 'StartedAt': '2026-11-30T00:00:00Z'}}
        new = {'Id': other, 'Name': '/' + self.container[:12] + '_site-postgres-1', 'Labels': old['Labels'].copy(),
               'State': {'Status': 'created', 'StartedAt': '0001-01-01T00:00:00Z'}}
        if changed_buffers:
            self.config['services']['postgres']['command'] = ['postgres', '-c', 'shared_buffers=512MB', '-c', 'work_mem=8MB']
            self.inspection['command'] = ['postgres', '-c', 'shared_buffers=256MB', '-c', 'work_mem=8MB']
            old['Labels']['com.docker.compose.config-hash'] = 'd' * 64
        removed = []

        def docker(args, **kwargs):
            if args[:2] == ['docker', 'inspect']:
                self.assertEqual(set(args[-2:]), {other, self.container})
                return subprocess.CompletedProcess(args, 0, json.dumps(new) + '\n' + json.dumps(old))
            self.assertEqual(args, ['docker', 'rm', '--volumes', other])
            removed.append(other)
            return subprocess.CompletedProcess(args, 0, '')

        def ps(stopped=False):
            if stopped and not removed:
                return other + '\n' + self.container
            return self.container if stopped or self.inspection['status'] == 'running' else ''

        with patch.object(db, 'postgres_container', side_effect=ps), patch.object(common, 'run', side_effect=docker), \
                patch.dict(os.environ, CHRONICLE_OPS_STATE=str(self.state), POSTGRES_SHARED_BUFFERS='512MB'):
            for changed, key, value in ((new['State'], 'Status', 'running'),
                                        (new['State'], 'StartedAt', '2026-11-30T00:00:00Z'),
                                        (new['Labels'], 'com.docker.compose.project', 'other'),
                                        (new['Labels'], 'com.docker.compose.service', 'backend'),
                                        (new, 'Name', '/cccccccccccc_site-postgres-1'),
                                        (old, 'Name', '/unexpected'), (self.mount, 'Name', 'other')):
                with self.subTest(key=key), patch.dict(changed, {key: value}), self.assertRaises(ValueError):
                    db.restore_target(expected='123')
            if changed_buffers:
                with self.assertRaises(ValueError):
                    db.verify_container(self.container, self.config)
                for obj, key, value in (
                    (old['Labels'], 'com.docker.compose.config-hash', 'e' * 64),
                    (self.inspection, 'status', 'created'),
                    (self.inspection, 'image_id', 'other'),
                    (self.inspection, 'entrypoint', ['/other']),
                    (self.inspection, 'pgdata', 'PGDATA=/other'),
                    (self.inspection, 'command', ['postgres', '-c', 'shared_buffers=256MB', '-c', 'work_mem=4MB']),
                    (self.inspection, 'command', ['postgres', '-c', 'shared_buffers=256MB', '-c', 'data_directory=/other']),
                ):
                    with self.subTest(key=key), patch.dict(obj, {key: value}), self.assertRaises(ValueError):
                        db.restore_target(expected='123')
                self.keyring = ''
                with self.assertRaises(ValueError):
                    db.restore_target(expected='123')
                self.keyring = 'empty'
                self.contents = 'Database system identifier: 456'
                with self.assertRaises(ValueError):
                    db.restore_target(expected='123')
                self.contents = 'Database system identifier: 123'
                db.store_identity(self.state, '456')
                with self.assertRaises(ValueError):
                    db.restore_target(expected='123')
                db.store_identity(self.state, '123')
            self.assertEqual(db.restore_preflight(self.state), ('123', False))
            self.assertFalse(removed)
            self.assertNotIn(['docker', 'start', self.container], self.calls)
            pins = []
            self.assertEqual(db.restore_target(expected='123', verified=pins.append), '123')
            self.assertEqual(db.running_cluster(self.state, self.config, pin=self.container), '123')
            self.assertEqual(os.environ['POSTGRES_SHARED_BUFFERS'], '512MB')
        self.assertEqual(removed, [other])
        self.assertEqual(pins, [self.container])
        self.assertIn(['docker', 'start', self.container], self.calls)

    def test_new_major_must_not_use_existing_or_repopulated_keyring(self):
        self.first_start()
        self.volume = 'keys'
        with self.assertRaisesRegex(ValueError, 'two new'):
            db.restore_target(fresh=True)
        self.volume, self.keyring = '', 'occupied'
        with patch.object(db, 'postgres_container', side_effect=['', '', self.container]), self.assertRaises(ValueError):
            db.restore_target(fresh=True)
        self.assertFalse(any(args[:2] == ['docker', 'start'] for args in self.calls))
        self.volume, self.keyring = '', 'empty'
        with patch.object(db, 'postgres_container', side_effect=['', '', self.container, self.container]):
            self.assertEqual(db.restore_target(fresh=True), '123')

    def test_pinned_start_reports_the_inspect_timeout_through_the_launcher(self):
        from chronicle_ops.startup import StartupBudget
        self.first_start()
        db.store_identity(self.state, '123')
        self.contents = 'Database system identifier: 123'
        docker = db.run.side_effect

        def stall(args, **kwargs):
            if args[:2] == ['docker', 'inspect'] and '.State.Health' in args[-2]:
                raise subprocess.TimeoutExpired(args, kwargs['timeout'])
            return docker(args, **kwargs)

        with patch.dict(os.environ, CHRONICLE_OPS_POSTGRES_CONTAINER=self.container, START_WAIT_TIMEOUT_SECONDS='3600'), \
                patch.object(db, 'run', side_effect=stall):
            with self.assertRaisesRegex(ValueError, 'PostgreSQL.*15s') as failure, StartupBudget(3600).stage('PostgreSQL'):
                db.command(self.state, 'start-pinned')
            with self.assertRaisesRegex(ValueError, 'PostgreSQL.*15s'):
                db.command(self.state, 'start-pinned')
        self.assertNotIn('3600', str(failure.exception))
        self.assertNotIn(['docker', 'start', self.container], self.calls)

    def test_pinned_start_refuses_timeout_and_health_failure(self):
        self.first_start()
        with patch('time.monotonic', side_effect=[0, 0, 2]), self.assertRaisesRegex(ValueError, 'timeout'):
            db.start_pinned(self.container, '1')
        self.assertNotIn(['docker', 'start', self.container], self.calls)
        self.inspection['status'] = 'running'
        self.health = 'unhealthy'
        with self.assertRaisesRegex(ValueError, 'unhealthy'):
            db.start_pinned(self.container, '1')
        self.health = 'starting'
        with patch('time.monotonic', side_effect=[0, 0, 2]), patch('time.sleep'), \
                self.assertRaisesRegex(ValueError, 'timeout'):
            db.start_pinned(self.container, '1')

    def test_probe_checks_installed_bundle_even_if_config_claims_development(self):
        from test_release import complete_manifest_fixture
        bundle = self.state / 'bundle'
        bundle.mkdir()
        manifest = bundle / 'release-manifest.json'
        manifest.write_text('{"release_version":"2026.12.11"}')
        complete_manifest_fixture(bundle)
        self.config['services']['config-guard'] = {'environment': {'RELEASE_VERSION': 'development'}}
        directory = bundle / 'selfhost'
        service = self.config['services']['postgres']
        with patch.object(db, 'run') as docker:
            for image in ('other@sha256:' + 'a' * 64, 'chronicle-selfhost-postgres:test'):
                service['image'] = image
                with self.assertRaises(ValueError):
                    db.volume_identity(self.config, directory=directory)
            docker.assert_not_called()
            service['image'] = json.loads(manifest.read_text())['images']['postgres']
            self.assertEqual(db.probe_image(self.config, directory), service['image'])
            legacy = json.loads(manifest.read_text())
            legacy['images']['runtime-0'] = legacy['images'].pop('postgres')
            manifest.write_text(json.dumps(legacy))
            self.assertEqual(db.probe_image(self.config, directory), service['image'])
            manifest.unlink()
            with self.assertRaisesRegex(ValueError, 'manifest'):
                db.probe_image(self.config, directory)

    def test_source_image_requires_current_commit_and_tree_and_uses_immutable_id(self):
        service = self.config['services']['postgres']
        labels = {'org.opencontainers.image.revision': 'e' * 40, 'io.chronicle.source.inputs-tree': 'f' * 40}
        image = {'id': 'sha256:' + 'd' * 64, 'labels': labels}

        def docker(args, **kwargs):
            output = json.dumps(image) if args[0] == 'docker' else 'e' * 40 + '\n' + 'f' * 40
            return subprocess.CompletedProcess([], 0, output)

        with patch.object(db, 'run', side_effect=docker):
            with patch.object(db, 'image_info', side_effect=[image, {'id': 'sha256:' + 'c' * 64}]), \
                    self.assertRaisesRegex(ValueError, 'PostgreSQL'):
                db.probe_image(self.config)
            for ref in (service['image'], 'chronicle-selfhost-postgres:source-' + 'e' * 16):
                service['image'] = ref
                self.assertEqual(db.probe_image(self.config), image['id'])
                for label in labels:
                    with patch.dict(labels, {label: 'a' * 40}), self.assertRaises(ValueError):
                        db.probe_image(self.config)
            for tag in ('test', 'test-' + 'b' * 12, 'egress-test-' + 'c' * 16, 'source-' + 'a' * 16):
                service['image'] = 'chronicle-selfhost-postgres:' + tag
                with self.assertRaises(ValueError):
                    db.probe_image(self.config)

    def test_command_overrides_cannot_redirect_the_cluster(self):
        for override in (['-D', '/other'], ['-D/other'], ['-c', 'data_directory=/other'],
                         ['-cdata_directory=/other'], ['--data-directory=/other'], ['-c', 'config_file=/other']):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.config['services']['postgres']['command'] = ['postgres', *override]
                db.volume_name(self.config)

    def test_previous_identity_accepts_only_safe_versioned_numeric_records(self):
        version = '2026.12.11'
        path = (self.state / db.MARKER).with_name('previous-' + version)
        self.assertIsNone(db.recorded_previous(self.state, version))
        db.write_text(path, '123\n')
        self.assertEqual(db.recorded_previous(self.state, version), '123')
        db.write_text(path, db.FRESH)
        with self.assertRaises(ValueError):
            db.recorded_previous(self.state, version)
        with self.assertRaises(ValueError):
            db.recorded_previous(self.state, '../system-id')

    def test_live_mount_and_restore_target_must_match(self):
        result = subprocess.CompletedProcess([], 0, json.dumps([{'Destination': '/data/db', 'Name': 'other'}]))
        with patch.object(db, 'run', return_value=result), self.assertRaisesRegex(ValueError, 'live PostgreSQL mount'):
            db.verify_mount('pg', self.config)
        with patch.object(db, 'postgres_container', return_value='pg'), \
                patch.object(db, 'run', return_value=subprocess.CompletedProcess([], 0, 'healthy')), \
                patch.object(db, 'live_identity', return_value='456'):
            with self.assertRaisesRegex(ValueError, 'Restore target changed'):
                db.running_cluster(self.state, self.config, target='123')
            self.assertIsNone(db.recorded(self.state))

    def test_probe_refuses_an_unpinned_image_and_nonstandard_pgdata(self):
        service = self.config['services']['postgres']
        service['image'] = 'postgres:latest'
        with patch.object(db, 'run') as docker:
            with self.assertRaisesRegex(ValueError, 'pinned'):
                db.volume_identity(self.config)
            service['environment'] = {'PGDATA': '/data/another'}
            with self.assertRaisesRegex(ValueError, 'PGDATA'):
                db.volume_identity(self.config)
            docker.assert_not_called()


class ProtectedKeyringTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)
        db.setup(self.state)
        self.name = 'site_postgres_tde_keyring_19'
        self.data = 'site_postgres_data_19'
        key = {'type': 'volume', 'target': db.KEYRING, 'source': db.KEYRING_VOLUME}
        data = {'type': 'volume', 'target': '/data/db', 'source': 'postgres_data'}
        self.config = {'services': {'db-init': {'volumes': [key]}, 'postgres': {'volumes': [key, data]}},
                           'volumes': {db.KEYRING_VOLUME: {'name': self.name, 'external': True},
                                    'postgres_data': {'name': self.data}}}
        self.volumes = {}
        self.removed = []
        for context in (patch.dict(os.environ, CHRONICLE_OPS_PROJECT='site'),
                        patch.object(db, 'run', side_effect=self.docker),
                        patch.object(db, 'config_json', return_value=self.config)):
            context.start()
            self.addCleanup(context.stop)

    def docker(self, args, **kwargs):
        self.assertTrue(kwargs['check'])
        if args == ['docker', 'volume', 'ls', '-q']:
            output = '\n'.join(self.volumes)
        elif args[:3] == ['docker', 'volume', 'create']:
            self.assertEqual(args[-1], self.name)
            labels = dict(args[i + 1].split('=', 1) for i, arg in enumerate(args) if arg == '--label')
            self.volumes.setdefault(self.name, {'driver': 'local', 'options': None, 'labels': labels})
            output = self.name
        elif args[:3] == ['docker', 'volume', 'inspect']:
            if args[-1] not in self.volumes:
                raise subprocess.CalledProcessError(1, args)
            output = json.dumps(self.volumes[args[-1]])
        elif args == ['docker', 'info', '--format', '{{.ID}}']:
            output = 'test-daemon'
        elif args[:3] == ['docker', 'volume', 'rm']:
            self.removed.append(args[-1])
            del self.volumes[args[-1]]
            output = args[-1]
        else:
            self.fail(f'unexpected command {args}')
        return subprocess.CompletedProcess(args, 0, output)

    def test_compose_protects_the_default_and_the_moved_bind_keeps_its_own_name(self):
        import yaml
        base = Path(__file__).resolve().parents[2] / 'selfhost'
        key = yaml.safe_load((base / 'docker-compose.yml').read_text())['volumes'][db.KEYRING_VOLUME]
        self.assertEqual(key, {'external': True, 'name': '${COMPOSE_PROJECT_NAME}_postgres_tde_keyring_19'})
        moved = yaml.safe_load((base / 'overlays/storage-move.yml').read_text())['volumes'][db.KEYRING_VOLUME]
        self.assertIs(moved['external'], False)
        self.assertIn('CHRONICLE_STORAGE_GENERATION', moved['name'])
        self.assertEqual(moved['driver_opts'], {'type': 'none', 'o': 'bind', 'device': '${CHRONICLE_KEYRING_DIR:?missing key store}'})

    def test_setup_and_interrupted_creation_keep_the_same_reservation(self):
        with patch.object(db, 'inspect_default_keyring', side_effect=InterruptedError), self.assertRaises(InterruptedError):
            db.setup_keyring(self.state, 'site')
        labels = self.volumes[self.name]['labels'].copy()
        db.command(self.state, 'setup-keyring')
        self.assertEqual(labels, self.volumes[self.name]['labels'])
        self.assertEqual(labels[db.KEYRING_LABEL], db.read_identity(self.state / db.KEYRING_RESERVATION))
        with patch.object(db, 'volume_identity', return_value=None) as probe:
            self.assertEqual(db.first_start(self.state, self.config, db.FRESH, 'check'), 'initialize')
            self.assertEqual(probe.call_args.kwargs['target'], db.KEYRING)
        self.assertFalse(any(k.startswith('com.docker.compose.') for k in labels))
        from chronicle_ops import storage_move
        with patch.object(storage_move.storage, 'command', return_value='[{"Driver":"local","Mountpoint":"/key"}]'), \
                patch.object(storage_move, 'files', return_value=['/key']):
            self.assertEqual(storage_move.volume(self.state, 'site', db.KEYRING_VOLUME, self.name)['name'], self.name)
            with patch.dict(self.volumes[self.name]['labels'], {db.KEYRING_LABEL: 'other'}), self.assertRaises(ValueError):
                storage_move.volume(self.state, 'site', db.KEYRING_VOLUME, self.name)
        for field in (db.KEYRING_PROJECT, db.KEYRING_ROLE, db.KEYRING_LABEL,
                      'com.docker.compose.project', 'com.docker.compose.volume'):
            with self.subTest(field=field), patch.dict(self.volumes[self.name]['labels'], {field: 'other'}):
                for action in ('check', 'reserve'):
                    with self.assertRaisesRegex(ValueError, 'Wrong PostgreSQL key store'):
                        db.first_start(self.state, self.config, db.FRESH, action)
        with patch.dict(self.volumes[self.name], options={'device': '/foreign'}), self.assertRaises(ValueError):
            db.restore_preflight(self.state)

    def test_foreign_existing_missing_and_racing_volumes_cannot_authorize_a_fresh_cluster(self):
        self.volumes[self.name] = {'driver': 'local', 'options': {}, 'labels': {}}
        with self.assertRaisesRegex(ValueError, 'already exist'):
            db.setup_keyring(self.state, 'site')
        with patch.object(db, 'docker_volumes', return_value=[]), self.assertRaisesRegex(ValueError, 'Wrong PostgreSQL'):
            db.setup_keyring(self.state, 'site')
        del self.volumes[self.name]
        self.volumes[self.data] = {}
        with self.assertRaisesRegex(ValueError, 'Missing key store'):
            db.setup_keyring(self.state, 'site')
        with self.assertRaises(subprocess.CalledProcessError):
            db.first_start(self.state, self.config, db.FRESH, 'reserve')
        self.assertEqual(db.recorded(self.state), db.FRESH)
        db.store_identity(self.state, '123')
        db.setup_keyring(self.state, 'site')
        self.assertNotIn(self.name, self.volumes)

    def test_uninstall_never_selects_the_keyring_or_an_alias(self):
        from chronicle_ops.reconcile import STOP_MARKER
        db.setup_keyring(self.state, 'site')
        db.store_identity(self.state, '123')
        self.volumes[self.data] = {}
        (self.state / STOP_MARKER).touch()
        with patch.object(db, 'compose', return_value=subprocess.CompletedProcess([], 0, '')), \
                patch.object(db, 'volume_identity', return_value='123'), \
                patch('chronicle_ops.upgrade.owned_volume', return_value=True):
            for change in ({'alias': {'name': self.name}}, {db.KEYRING_VOLUME: {'name': self.name}}):
                with patch.dict(self.config['volumes'], change), self.assertRaises(ValueError):
                    db.uninstall_volumes(self.state, 'site')
            self.assertFalse((self.state / db.UNINSTALL).exists())
            self.assertEqual(self.removed, [])
            db.uninstall_volumes(self.state, 'site')
            db.uninstall_volumes(self.state, 'site')
        self.assertEqual(self.removed, [self.data])
        self.assertEqual(set(self.volumes), {self.name})

    def test_moved_keyring_requires_the_paired_generation_and_disk_guard(self):
        key, data = (self.config['volumes'][name] for name in (db.KEYRING_VOLUME, 'postgres_data'))
        key.update(name=self.name + '_' + '1' * 32, external=False, driver_opts={'o': 'bind'})
        data.update(name=self.data + '_' + '2' * 32, driver_opts={'o': 'bind'})
        with self.assertRaisesRegex(ValueError, 'Invalid moved'):
            db.check_default_keyring(self.state, self.config, 'site')
        data.update(name=self.data + '_' + '1' * 32)
        with patch.object(db, 'verify_data_device', side_effect=ValueError('Wrong disk')) as check:
            with self.assertRaisesRegex(ValueError, 'Wrong disk'):
                db.check_default_keyring(self.state, self.config, 'site')
            check.assert_called_once_with(self.config, data['name'])

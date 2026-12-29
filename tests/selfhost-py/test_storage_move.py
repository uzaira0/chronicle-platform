"""No daemon or mounted filesystems. All changes here are to synthetic private trees."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from chronicle_ops import storage_files as files, storage_move as move


class StorageMoveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.old, self.new = self.root / 'old', self.root / 'new'
        self.old.mkdir()
        self.new.mkdir()
        (self.old / 'rows').write_bytes(b'original')

    def test_long_move_refreshes_sudo_only_while_working(self):
        refreshed = threading.Event()

        def renew(*args, **kwargs):
            refreshed.set()
            return subprocess.CompletedProcess(args, 0)

        with patch.object(move.os, 'geteuid', return_value=1000), \
                patch.object(move.sys.stdin, 'isatty', return_value=True), \
                patch.object(move, 'run', side_effect=renew) as command:
            with self.assertRaises(InterruptedError):
                with move.refresh_sudo(interval=0.01) as ask:
                    self.assertTrue(refreshed.wait(2))
                    command.assert_called_with(['sudo', '-n', '-v'], quiet=True,
                                               stdin=subprocess.DEVNULL, timeout=10)
                    with patch('builtins.input', side_effect=lambda _: refreshed.wait(0.08)):
                        refreshed.clear()
                        self.assertFalse(ask('confirm'))
                    self.assertTrue(refreshed.wait(2))
                    raise InterruptedError
            refreshed.clear()
            self.assertFalse(refreshed.wait(0.08))

    def test_verified_copy_and_cleanup(self):
        (self.old / 'empty').mkdir()
        source, target = files.identity(self.old), files.identity(self.new)
        result = files.copy(source, target, False)
        self.assertEqual(files.digest(self.new), result)
        files.remove(source, result, [target])
        self.assertFalse(self.old.exists())
        self.assertEqual((self.new / 'rows').read_bytes(), b'original')

    def test_corrupt_transfer_never_authorizes_cleanup(self):
        def corrupt(*args, **kwargs):
            (self.new / 'rows').write_bytes(b'changed!')
        with patch.object(files.subprocess, 'run', side_effect=corrupt), self.assertRaisesRegex(ValueError, 'checksum'):
            files.copy(files.identity(self.old), files.identity(self.new), False)
        self.assertEqual((self.old / 'rows').read_bytes(), b'original')

    def test_substitution_overlap_and_modified_sources_are_refused(self):
        source = files.identity(self.old)
        fingerprint = files.digest(self.old)
        nested = self.old / 'nested'
        nested.mkdir()
        for live in (self.old, nested, self.root):
            with self.subTest(live=live), self.assertRaises(ValueError):
                files.remove(source, files.digest(self.old), [files.identity(live)])
        with self.assertRaises(ValueError):
            files.remove(source, fingerprint, [files.identity(self.new)])
        self.old.rename(self.root / 'retained')
        shutil.copytree(self.root / 'retained', self.old)
        with self.assertRaises(ValueError):
            files.remove(source, files.digest(self.old), [files.identity(self.new)])
        self.assertTrue(self.old.is_dir())

    def test_mounted_root_can_be_copied_but_never_recursively_removed(self):
        source, target = files.identity(self.old), files.identity(self.new)
        with patch.object(files, 'mount_points', return_value=[self.old, self.new]):
            self.assertEqual(files.size(source), len(b'original'))
            digest = files.copy(source, target, False)
            self.assertEqual(files.fingerprint(target), digest)
            with self.assertRaisesRegex(ValueError, 'mount point'):
                files.remove(source, digest, [target])
        self.assertEqual((self.old / 'rows').read_bytes(), b'original')

    def test_symlink_and_nested_mount_are_refused(self):
        link = self.old / 'outside'
        link.symlink_to(self.new)
        with self.assertRaises(ValueError):
            files.digest(self.old)
        link.unlink()
        with patch.object(files, 'mount_points', return_value=[link]), self.assertRaises(ValueError):
            files.digest(self.old)

    def test_control_file_recovery_is_idempotent(self):
        folder = self.old / 'global'
        folder.mkdir()
        control = folder / 'pg_control'
        control.write_bytes(b'control')
        source = files.identity(self.old)
        files.control(source, True)
        self.assertFalse(control.exists())
        files.control(source, False)
        files.control(source, False)
        self.assertEqual(control.read_bytes(), b'control')

    def test_cleanup_requires_completed_move(self):
        with self.assertRaisesRegex(ValueError, 'verified move'):
            move.cleanup(self.root, {}, False)

    def test_database_rechecks_wal_and_verified_scratch_after_backup_drill(self):
        storage = move.storage
        gib = storage.GIB
        settings = {'MIN_FREE_DISK_GIB': '5', 'POSTGRES_MAX_WAL_SIZE': '8GB', 'CHRONICLE_BACKUP_ENGINE': 'restic'}
        info = {'encrypted': True, 'lvm': []}
        source = [{'root': [str(self.old)]}]
        proof = {'repository_id': 'a' * 64, 'manifest_id': 'b' * 64, 'restored': True, 'scratch_bytes': 6 * gib}
        pool = [{'lv_dm_path': '/dev/mapper/vg-lv', 'vg_name': 'vg', 'pool_lv': 'pool', 'lv_name': 'lv'},
                {'lv_dm_path': '', 'vg_name': 'vg', 'lv_name': 'pool', 'lv_size': str(29 * gib),
                 'data_percent': '0', 'metadata_percent': '10'}]
        with patch.multiple(storage, check=lambda _: None, check_optional=lambda _: None,
                            probe=lambda *a, **kw: ({}, info), mounted=lambda _: {}, devices=lambda _: info,
                            disk_warnings=lambda *a: None, root_command=lambda *a: json.dumps({'report': [{'lv': pool}]})), \
                patch.multiple(move.db, config_json=dict, running_cluster=lambda *a: '123'), \
                patch.multiple(move, locations=lambda *a: source, check_move_passwords=lambda *a: None,
                               running=lambda: ['postgres', 'db-backup'], start=lambda _: None,
                               note=lambda _: None, warn=lambda _: None), \
                patch.multiple(move.backup_setup, status=lambda *a: (proof, proof), verified_restic_backup=lambda *a: None,
                               invoke=lambda *a, **kw: json.dumps(proof)), patch('builtins.input', return_value='yes'), \
                patch.object(move, 'prepare', side_effect=RuntimeError('destination preparation started')) as prepare:
            # 11 GiB copied + 5 GiB floor + 8 GiB WAL + 6 GiB scratch.
            for free, lvm, message in ((16, [], 'L4/P5'), (29, [], 'L4/P5'), (30, ['vg-lv'], 'thin pool')):
                info['lvm'] = lvm
                with self.subTest(free=free), patch.object(storage, 'available', return_value=free * gib), \
                        patch.object(move, 'files', side_effect=[10 * gib, 11 * gib]), \
                        self.assertRaisesRegex(ValueError, message):
                    move.move(self.root, settings, True, self.new)
            prepare.assert_not_called()
            pool[1]['lv_size'] = str(30 * gib)
            with patch.object(storage, 'available', return_value=30 * gib), \
                    patch.object(move, 'files', side_effect=[10 * gib, 11 * gib]), \
                    self.assertRaisesRegex(RuntimeError, 'destination preparation started'):
                move.move(self.root, settings, True, self.new)

    def test_restic_drill_binds_capacity_to_the_selected_proof(self):
        settings = {'CHRONICLE_BACKUP_ENGINE': 'restic'}
        source = ['a' * 64, 'b' * 64]
        proof = {'repository_id': source[0], 'manifest_id': source[1], 'restored': True, 'continuity': True}
        with patch.object(move.backup_setup, 'invoke', side_effect=lambda *a, **kw: json.dumps(proof)):
            for value in (None, True, 0, -1, '5'):
                proof['scratch_bytes'] = value
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'scratch'):
                    move.drill(self.root, settings, self.old, authority=True, proof_source=source)
            proof['scratch_bytes'] = 2048
            self.assertEqual(move.drill(self.root, settings, self.old, authority=True, proof_source=source),
                             (source, 2048))
            proof['manifest_id'] = 'c' * 64
            with self.assertRaisesRegex(ValueError, 'Restore'):
                move.drill(self.root, settings, self.old, authority=True, proof_source=source)

    def test_backup_directory_move_keeps_scratch_on_database_disk(self):
        storage = move.storage
        settings = {'MIN_FREE_DISK_GIB': '5', 'CHRONICLE_DATA_DIR': str(self.old), 'CHRONICLE_BACKUP_ENGINE': 'restic'}
        source = [{'root': [str(self.old)]}]
        config = {'services': {'postgres': {}, 'db-backup': {'volumes': [{'source': str(self.old)}]}}}
        with patch.multiple(storage, check=lambda _: None, check_optional=lambda _: None,
                            probe=lambda *a, **kw: ({}, {'encrypted': True, 'lvm': []}),
                            mounted=lambda _: {}, devices=lambda _: {}, disk_warnings=lambda *a: None,
                            available=lambda _: 16 * storage.GIB), \
                patch.multiple(move.db, config_json=lambda: config, running_cluster=lambda *a: '123'), \
                patch.multiple(move, locations=lambda *a: source, running=lambda: ['postgres', 'db-backup'],
                               start=lambda _: None, drill=lambda *a, **kw: (['repo', 'manifest'], 6 * storage.GIB),
                               note=lambda _: None), patch.object(move, 'files', return_value=11 * storage.GIB), \
                patch('builtins.input', return_value='yes'), \
                patch.object(move, 'prepare', side_effect=RuntimeError('destination preparation started')), \
                self.assertRaisesRegex(RuntimeError, 'destination preparation started'):
            move.move(self.root, settings, False, self.new)

    def test_sql_drill_keeps_the_empty_proof_source(self):
        with patch.object(move.db, 'recorded', return_value='123'), patch.object(move, 'verified_backup'), \
                patch.object(move.backup_setup, 'invoke', return_value='4096\n') as invoke:
            self.assertEqual(move.drill(self.root, {}, self.old), (None, 4096))
            script = invoke.call_args.args[-2]
            self.assertIn('selfcheck.backup_scratch_bytes(backup.marker["database_bytes"], backup.uncompressed_bytes)', script)
            compile(script, '<backup drill>', 'exec')

    def test_move_refuses_wrong_private_primary_even_with_a_working_old_mirror(self):
        state = self.root / 'state'
        primary = state / '.chronicle-passwords'
        mirror = self.old / '.chronicle-passwords'
        database = self.old / 'postgres'
        for directory in (primary, mirror, database):
            directory.mkdir(mode=0o700, parents=True)
        good, wrong = ('-'.join([word] * 6) for word in ('ABCD', 'WXYZ'))
        hashes = [move.backup_setup.digest(password) for password in (good, wrong)]
        move.write_json(primary / 'setup.json', {'hashes': hashes})
        for directory, password in ((primary, wrong), (mirror, good)):
            move.write_text(directory / 'backup-password-1', password)
        settings = {'CHRONICLE_BACKUP_ENGINE': 'restic', 'CHRONICLE_DATA_DIR': str(database)}
        real_stat = os.fstat

        def as_root(fd):
            fields = list(real_stat(fd))
            fields[4] = 0
            return os.stat_result(fields)

        def privileged(action, *args):
            self.assertEqual(action, 'password_copies')
            with patch.object(os, 'fstat', side_effect=as_root):
                return files.password_copies(*args)

        self.assertEqual(privileged('password_copies', str(state), str(database), hashes[0]), [False, True])
        with patch.object(move.storage, 'check'), patch.object(move, 'files', side_effect=privileged), \
                patch.object(move.db, 'config_json', side_effect=AssertionError('move started')), \
                self.assertRaisesRegex(ValueError, 'password 1'):
            move.move(state, settings, True, self.new)
        self.assertFalse((state / move.JOURNAL).exists())
        self.assertFalse(move.fence_path(state).exists())
        # A repaired state copy works on either layout. Replacing it mid-move must still fail at retirement.
        destination = self.new / 'postgres'
        destination.mkdir()
        (self.new / '.chronicle-passwords').mkdir(mode=0o700)
        move.write_text(self.new / '.chronicle-passwords/backup-password-1', good)
        with patch.object(move, 'files', side_effect=privileged):
            move.write_text(primary / 'backup-password-1', good)
            move.check_move_passwords(state, '')
            move.check_move_passwords(state, str(database))
            move.check_move_passwords(state, str(destination), destination=True)
            move.write_text(primary / 'backup-password-1', wrong)
            with self.assertRaisesRegex(ValueError, 'password 1'):
                move.check_move_passwords(state, str(destination), destination=True)

    def test_real_backup_hard_links_and_relative_latest_pointer(self):
        hard = self.old / 'daily.sql.gz'
        os.link(self.old / 'rows', hard)
        (self.old / 'fixture-latest.sql.gz').symlink_to(hard.name)
        move.files('copy', files.identity(self.old), files.identity(self.new), False, privileged=False)
        self.assertTrue((self.new / 'daily.sql.gz').samefile(self.new / 'rows'))
        self.assertEqual((self.new / 'fixture-latest.sql.gz').read_bytes(), b'original')

    def test_cluster_marker_and_moved_keyring_are_bound(self):
        (self.old / '.chronicle-init').write_text('abcdef123456 9876\n')
        files.cluster_marker(files.identity(self.old), '9876')
        with self.assertRaises(ValueError):
            files.cluster_marker(files.identity(self.old), '9877')
        opts = dict(type='none', o='bind', device='/mnt/chronicle/keyring')
        spec = dict(name='keyring', driver='local', driver_opts=opts)
        with patch.object(move.db, 'run') as inspect:
            inspect.return_value.stdout = '{"driver":"local","options":{"type":"none","o":"bind","device":"/wrong"}}'
            with self.assertRaisesRegex(ValueError, 'Wrong PostgreSQL'):
                move.db.verify_binding(spec, 'keyring', opts['device'])

    def test_update_keeps_moved_volume_names_and_paths(self):
        from chronicle_ops.env_migration import compose_selection, merge_env
        names = ['docker-compose.yml', 'overlays/mode-local-https.yml', 'overlays/backups.yml',
                 move.storage.OVERLAY, move.MOVE_OVERLAY]
        settings = dict(COMPOSE_FILE=':'.join(names), CHRONICLE_DATA_DIR='/mnt/chronicle/postgres',
                        CHRONICLE_KEYRING_DIR='/mnt/chronicle/keyring', CHRONICLE_STORAGE_GENERATION='a'*32)
        self.assertEqual(compose_selection(settings, self.root), (names, []))
        template = ''.join(key + '=\n' for key in settings)
        migrated = merge_env(settings, template, None, self.root, names, preserve_images=True)
        for key, expected in settings.items():
            self.assertEqual(move.value(move.parse_env_text(migrated), key), expected)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name).resolve()
        old_cwd = Path.cwd()
        os.chdir(self.state)
        self.addCleanup(os.chdir, old_cwd)
        (self.state / '.chronicle-database').mkdir(mode=0o700)
        self.source = self.state / 'postgres'
        self.target = self.state / 'new'
        self.target.mkdir()
        (self.source / 'global').mkdir(parents=True)
        self.retired = self.source / 'global/pg_control.old'
        self.retired.write_bytes(b'original')
        self.settings = dict(CHRONICLE_DATA_DIR=str(self.target))
        move.write_text('.env', 'CHRONICLE_DATA_DIR=' + str(self.target) + '\n')
        self.journal = dict(phase='retiring', database=True, cluster='12345',
                            services=['backend'], snapshot='rows', sources=[dict(root=files.identity(self.source))],
                            targets=[files.identity(self.target)], old=dict(CHRONICLE_DATA_DIR=str(self.source)),
                            new=self.settings)
        move.write_json(self.state / move.JOURNAL, self.journal)
        for module, name, answer in [(move, 'check_owner', None), (move, 'stop', None), (move.storage, 'check', None),
                                     (move.db, 'config_json', {}), (move.db, 'running_cluster', '12345')]:
            mocked = patch.object(module, name, return_value=answer)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.start = self.mock('start', None)
        self.snapshot = self.mock('snapshot', 'rows')
        self.locations = self.mock('locations', self.journal['sources'])
        self.mock('files', None).side_effect = lambda action, *args, **kwargs: getattr(files, action)(*args)

    def mock(self, name, answer):
        mocked = patch.object(move, name, return_value=answer)
        self.addCleanup(mocked.stop)
        return mocked.start()

    def test_interrupted_switch_restores_control_and_verifies_original_before_reopen(self):
        move.recover(self.state, self.settings)
        self.assertFalse(self.retired.exists())
        self.assertEqual((self.source / 'global/pg_control').read_bytes(), b'original')
        self.assertEqual(move.read_env('.env'), self.journal['old'])
        self.snapshot.assert_called_once()
        self.assertEqual([call.args[0] for call in self.start.call_args_list], [['postgres'], ['backend']])
        self.assertFalse(move.fence_path(self.state).exists())
        self.assertFalse(move.receipt(self.state, True).exists())

    def test_failed_revert_keeps_fence_and_journal_for_retry(self):
        self.snapshot.return_value = 'changed'
        with self.assertRaisesRegex(ValueError, 'readback'):
            move.recover(self.state, self.settings)
        self.assertTrue(move.fence_path(self.state).is_file())
        self.assertTrue((self.state / move.JOURNAL).is_file())
        self.start.assert_called_once_with(['postgres'])
        self.snapshot.return_value = 'rows'
        move.recover(self.state, self.journal['old'])
        self.assertFalse(move.fence_path(self.state).exists())

    def test_committed_recovery_never_reactivates_stale_source(self):
        self.journal['phase'] = 'committed'
        move.write_json(self.state / move.JOURNAL, self.journal)
        self.locations.return_value = [dict(root=files.identity(self.target))]
        move.recover(self.state, self.settings)
        self.assertTrue(self.retired.exists())
        self.assertEqual(move.read_env('.env'), self.settings)
        self.assertTrue(move.receipt(self.state, True).is_file())
        self.snapshot.assert_not_called()

    def test_changed_committed_destination_never_reopens(self):
        self.journal['phase'] = 'committed'
        move.write_json(self.state / move.JOURNAL, self.journal)
        with self.assertRaisesRegex(ValueError, 'Replacement storage changed'):
            move.recover(self.state, self.settings)
        self.start.assert_not_called()
        self.assertTrue(self.retired.exists())

    def switch_restic(self, previous):
        self.journal.update(services=['backend', 'db-backup'], old={'CHRONICLE_DATA_DIR': previous})
        move.write_text('.env', f'CHRONICLE_BACKUP_ENGINE=restic\nCHRONICLE_DATA_DIR={previous}\n')
        move.close_ingress(self.state)
        move.switch(self.state, self.journal, True)
        self.journal['phase'] = 'committed'
        move.write_json(self.state / move.JOURNAL, self.journal)
        self.locations.return_value = [{'root': files.identity(self.target)}]
        self.events = []

        registration = patch.object(move.backup_setup, 'require_fresh_registration')
        self.registration = registration.start()
        self.addCleanup(registration.stop)

        def refresh(*args, **kwargs):
            self.assertTrue(kwargs['check'])
            self.assertTrue(move.fence_path(self.state).is_file())
            if args[-1] == 'secrets-init':
                self.assertEqual(args, ('run', '--rm', '--no-deps', '-T', 'secrets-init'))
                self.events.append(('refresh', move.read_env('.env')['CHRONICLE_DATA_DIR']))
            else:
                self.assertEqual(args, ('run', '--rm', '--no-deps', '-T', '--entrypoint', 'python3',
                                        'db-backup', '/restic_set.py', 'consent-ready'))
                self.registration.assert_called()
                self.events.append(('consent', move.read_env('.env')['CHRONICLE_DATA_DIR']))

        self.start.side_effect = lambda services: self.events.append(('start', services))
        self.refresh = self.mock('compose', None)
        self.refresh.side_effect = refresh

    def test_restic_default_to_disk_refreshes_before_backup_start(self):
        self.switch_restic('')
        move.finish(self.state, self.journal)
        self.assertEqual(self.events, [('refresh', str(self.target)), ('consent', str(self.target)),
                                       ('start', ['backend', 'db-backup'])])

    def test_restic_disk_to_disk_refreshes_even_when_source_count_is_unchanged(self):
        self.switch_restic(str(self.source))
        move.finish(self.state, self.journal)
        self.assertEqual(self.events, [('refresh', str(self.target)), ('consent', str(self.target)),
                                       ('start', ['backend', 'db-backup'])])

    def test_restic_failed_refresh_keeps_committed_target_fenced_for_retry(self):
        self.switch_restic('')
        with patch.object(move, 'compose', side_effect=ValueError('refresh failed')), \
                self.assertRaisesRegex(ValueError, 'refresh failed'):
            move.finish(self.state, self.journal)
        self.start.assert_not_called()
        self.assertTrue(move.fence_path(self.state).is_file())
        self.assertEqual(move.load(self.state / move.JOURNAL)['phase'], 'committed')
        move.recover(self.state, move.read_env('.env'))
        self.assertEqual(self.events, [('start', ['postgres']), ('refresh', str(self.target)),
                                       ('consent', str(self.target)), ('start', ['backend', 'db-backup'])])
        self.assertFalse(move.fence_path(self.state).exists())
        self.assertFalse((self.state / move.JOURNAL).exists())

    def test_restic_revert_refreshes_original_sources_before_restart(self):
        self.switch_restic('')
        self.journal['phase'] = 'retiring'
        move.write_json(self.state / move.JOURNAL, self.journal)
        self.locations.return_value = self.journal['sources']
        move.recover(self.state, move.read_env('.env'))
        self.assertEqual(self.events, [('start', ['postgres']), ('refresh', ''), ('consent', ''),
                                       ('start', ['backend', 'db-backup'])])

    def test_restic_consent_failure_keeps_committed_database_fenced_until_retry(self):
        self.switch_restic('')
        with patch.object(move, 'compose', side_effect=[None, ValueError('consent failed')]), \
                self.assertRaisesRegex(ValueError, 'consent failed'):
            move.finish(self.state, self.journal)
        self.start.assert_not_called()
        self.assertTrue(move.fence_path(self.state).is_file())
        self.assertEqual(move.load(self.state / move.JOURNAL)['phase'], 'committed')
        move.recover(self.state, move.read_env('.env'))
        self.assertEqual(self.events[-2:], [('consent', str(self.target)), ('start', ['backend', 'db-backup'])])
        self.assertFalse(move.fence_path(self.state).exists())

    def test_restic_failed_consent_on_revert_leaves_only_postgres_running(self):
        self.switch_restic('')
        self.journal['phase'] = 'retiring'
        move.write_json(self.state / move.JOURNAL, self.journal)
        self.locations.return_value = self.journal['sources']
        with patch.object(move, 'compose', side_effect=[None, ValueError('consent failed')]), \
                self.assertRaisesRegex(ValueError, 'consent failed'):
            move.recover(self.state, move.read_env('.env'))
        self.start.assert_called_once_with(['postgres'])
        self.assertTrue(move.fence_path(self.state).is_file())
        self.assertEqual(move.load(self.state / move.JOURNAL)['phase'], 'reverted')
        move.recover(self.state, move.read_env('.env'))
        self.assertEqual(self.events[-2:], [('consent', ''), ('start', ['backend', 'db-backup'])])
        self.assertFalse(move.fence_path(self.state).exists())

    def test_restic_backup_move_checks_selected_repository_before_publisher_restart(self):
        move.write_text('.env', f'CHRONICLE_BACKUP_ENGINE=restic\nCHRONICLE_BACKUP_DIR={self.target}\n')
        self.journal.update(database=False, phase='committed', services=['db-backup'])
        move.write_json(self.state / move.JOURNAL, self.journal)
        with patch.object(move.backup_setup, 'require_fresh_registration') as registration, \
                patch.object(move, 'compose', side_effect=ValueError('consent failed')) as job, \
                self.assertRaisesRegex(ValueError, 'consent failed'):
            move.finish(self.state, self.journal)
        registration.assert_called_once()
        job.assert_called_once()
        self.assertEqual(job.call_args.args[-1], 'consent-ready')
        self.start.assert_not_called()
        self.assertTrue((self.state / move.JOURNAL).is_file())

    def test_restic_changed_cluster_after_consent_blocks_writers(self):
        self.switch_restic('')
        move.db.running_cluster.side_effect = ['12345', '999']
        with self.assertRaisesRegex(ValueError, 'database'):
            move.finish(self.state, self.journal)
        self.start.assert_not_called()
        self.assertTrue(move.fence_path(self.state).is_file())
        self.assertTrue((self.state / move.JOURNAL).is_file())

    def test_new_mirror_must_match_enrollment_before_retiring_original(self):
        directory = self.state / '.chronicle-passwords'
        directory.mkdir(mode=0o700)
        move.write_json(directory / 'setup.json', {'hashes': ['a' * 64, 'b' * 64]})
        database = str(self.target / 'postgres')
        self.journal.update(phase='prepared', targets=[[database], [], [], [str(self.target / '.chronicle-passwords')]])
        settings = {'CHRONICLE_BACKUP_ENGINE': 'restic'}
        checked = []

        def operation(action, *args, **kwargs):
            if action == 'password_copies':
                checked.append(args)
                return [True, False]
            self.assertIn(action, ('copy', 'cluster_marker'))

        with patch.object(move, 'running', return_value=['postgres']), patch.object(move.db, 'postgres_container'), \
                patch.object(move.storage, 'command', return_value='exited 0'), \
                patch.object(move.storage, 'root_command', return_value='0:600:1:regular file'), \
                patch.object(move, 'files', side_effect=operation), self.assertRaisesRegex(ValueError, 'password 1'):
            move.copy_and_switch(self.state, settings, self.journal)
        self.assertEqual(checked, [(str(self.state), database, 'a' * 64)])
        self.assertEqual(move.load(self.state / move.JOURNAL)['phase'], 'prepared')
        self.start.assert_not_called()

    def test_backup_copy_proof_failure_preserves_original_settings_and_copy(self):
        self.journal.update(database=False, new={'CHRONICLE_BACKUP_DIR': str(self.target)},
                            old={'CHRONICLE_BACKUP_DIR': str(self.source)}, phase='prepared')
        (self.source / '.backup.lock').touch()
        with patch.object(move, 'drill', side_effect=ValueError('restore failed')), \
                patch.object(move, 'switch') as switch, self.assertRaisesRegex(ValueError, 'restore failed'):
            move.transfer(self.state, self.journal['old'], self.journal)
        switch.assert_not_called()
        self.assertTrue(self.retired.exists())
        self.assertEqual((self.target / 'global/pg_control.old').read_bytes(), b'original')

    def test_backup_cleanup_rechecks_digest_and_live_identity(self):
        old, new = self.source, self.target
        self.journal.update(database=False, phase='committed', old={'CHRONICLE_BACKUP_DIR': str(old)},
                            fingerprints=[files.digest(old)])
        move.write_json(move.receipt(self.state, False), self.journal)
        self.locations.side_effect = lambda state, settings, database: [] if database else [dict(root=files.identity(new))]
        self.mock('drill', None)
        with patch.object(move, 'note'), patch('builtins.input', return_value='delete'):
            self.retired.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'Inactive files changed'):
                move.cleanup(self.state, self.settings, False)
            self.retired.write_bytes(b'original')
            move.cleanup(self.state, self.settings, False)
        self.assertFalse(old.exists())
        self.assertTrue(new.is_dir())
        self.assertFalse(move.receipt(self.state, False).exists())

    def test_held_consent_lock_blocks_the_switch(self):
        self.journal.update(database=False)
        with (self.source / '.backup.lock').open('w') as held, patch.object(move, 'copy_and_switch') as copy:
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                move.transfer(self.state, {'CHRONICLE_BACKUP_DIR': str(self.source)}, self.journal)
            copy.assert_not_called()

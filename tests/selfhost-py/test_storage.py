"""Storage selection uses synthetic mount tables and private temporary directories only."""
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from chronicle_ops import storage


class StorageTests(unittest.TestCase):
    def test_doctor_checks_disk_overlap(self):
        settings = {'CHRONICLE_OPTIONAL_BACKUP_DIR': '/second', 'CHRONICLE_OPTIONAL_BACKUP_FS_ID': 'id'}
        with patch.object(storage, 'database_volume_path', return_value='/data'), \
                patch.object(storage, 'mounts', side_effect=lambda flag, path: [{'target': path, 'vfs-options': 'rw', 'fstype': 'ext4'}]), \
                patch.object(storage, 'fstab', return_value=[]), \
                patch.object(storage, 'devices', side_effect=lambda mount: {'disks': disks[mount['target']]}), \
                patch.object(storage, 'optional', return_value=(['sdb'], False)) as worker:
            disks = {'/data': {'sda', 'sdb'}, '/backups': {'sda'}}
            rows = storage.doctor_disk_rows(settings, '/backups')
            worker.assert_called_once_with('inspect', '/second', 'id')
            self.assertEqual({row[:2] for row in rows}, {('backup-disk-1', 'warn'), ('backup-disk-2', 'warn')})
            disks['/data'] = {'sdc'}
            self.assertEqual(storage.doctor_disk_rows(settings, '/backups'), [])
            disks['/data'] = set()
            self.assertEqual(storage.doctor_disk_rows(settings, '/backups')[0][:2], ('backup-disk-unknown', 'warn'))

    def test_unresolved_disk_names_only_the_affected_locations(self):
        def lookup(path, writable):
            if path in unavailable:
                raise OSError('private mount name ' + path)
            return {'vfs-options': 'rw'}

        settings = {'CHRONICLE_DATA_DIR': '/private-db'}
        with patch.object(storage, 'mounted', side_effect=lookup), \
                patch.object(storage, 'devices', return_value={'disks': {'sda'}}):
            for unavailable, english, spanish in (
                    ({'/private-db'}, 'the database', 'la base de datos'),
                    ({'/private-backup'}, 'backup location 1', 'el destino de copia 1'),
                    ({'/private-db', '/private-backup'}, 'the database and backup location 1',
                     'la base de datos y el destino de copia 1')):
                for locale, affected in [('C', english), ('es_CL.UTF-8', spanish)]:
                    with self.subTest(unavailable=unavailable, locale=locale), patch.dict(os.environ, LC_ALL=locale):
                        [row] = storage.doctor_disk_rows(settings, '/private-backup')
                        self.assertEqual(row[:2], ('backup-disk-unknown', 'warn'))
                        self.assertIn(affected + '.', row[2])
                        self.assertNotIn('private', row[2])
                        self.assertEqual(row[3], 'chronicle storage')

    def test_read_only_inspection_keeps_identity_and_write_guards(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(storage, 'fstab', return_value=[]), \
                patch.object(storage, 'devices', return_value={'disks': {'sda'}}):
            path = Path(folder).resolve() / 'chronicle/backups'
            path.mkdir(parents=True)
            mount = {'target': folder, 'uuid': 'fixture', 'vfs-options': 'ro,nodev', 'fstype': 'ext4'}
            identity = storage.backup_identity(mount)
            settings = {'CHRONICLE_BACKUP_DIR': str(path), 'CHRONICLE_BACKUP_FS_ID': identity}
            with patch.object(storage, 'mounts', return_value=[mount]), patch.object(storage, 'read_env', return_value=settings):
                from chronicle_ops.__main__ import main
                with patch('signal.signal'):
                    main(['storage', 'check', '--doctor'])
                with self.assertRaisesRegex(ValueError, 'read-only mount'):
                    storage.main(['check'])
                with self.assertRaisesRegex(ValueError, 'Wrong backup disk'):
                    storage.check(dict(settings, CHRONICLE_BACKUP_FS_ID='wrong'), writable=False)
                self.assertEqual(storage.optional_worker('inspect', str(path), identity, ''), (['sda'], True))
                with self.assertRaisesRegex(ValueError, 'Wrong second'):
                    storage.optional_worker('inspect', str(path), 'wrong', '')
                for action in ('check', 'new', 'prepare'):
                    with self.assertRaisesRegex(ValueError, 'read-only mount'):
                        storage.optional_worker(action, str(path), identity, '')
                with patch.dict(os.environ, LC_ALL='es_ES'), patch.object(storage, 'database_volume_path', return_value=None):
                    rows = storage.doctor_disk_rows(settings, path)
                    self.assertEqual(rows[0][:2], ('backup-disk-readonly-1', 'fail'))
                    self.assertIn('solo lectura', rows[0][2])

    def test_local_disk_checks_every_branch(self):
        disk = dict(name='sda', type='disk', tran='sata')
        other = dict(name='sdb', type='disk', tran='usb')
        lv = dict(name='lv', type='lvm', children=[dict(type='crypt', name='enc', children=[disk]), other])
        info = storage.disk_info([lv])
        self.assertEqual(info['disks'], {'sda', 'sdb'})
        self.assertFalse(info['encrypted'])
        self.assertTrue(info['removable'])
        self.assertTrue(info['local'])
        for device in [dict(name='nbd0', type='disk'), dict(name='rbd2', type='disk'),
                       dict(name='drbd3', type='disk'), dict(name='sdc', type='disk', tran='iscsi'),
                       dict(name='loop1', type='loop'), dict(name='x', type='part')]:
            with self.subTest(device=device):
                self.assertFalse(storage.disk_info([device, disk])['local'])

    def test_deepest_mount_can_be_hand_mounted(self):
        expected = ['/', '/mnt/vol']
        storage.check_mount('/mnt/vol2', '/', expected)
        storage.check_mount('/mnt/vol/usb/chosen', '/mnt/vol/usb', expected)
        with self.assertRaisesRegex(ValueError, 'mount'):
            storage.check_mount('/mnt/vol/chosen', '/', expected)

    def test_missing_destination_mount_is_refused_before_creating_parent(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            mount = dict(target=str(base), fstype='xfs', uuid='fixture', source='/dev/sda')
            for database in (True, False):
                path = storage.destination(base, database)
                with self.subTest(database=database), patch.object(storage, 'mounted', return_value=mount), \
                        patch.object(storage, 'fstab', return_value=[str(path)]), \
                        patch.object(storage, 'create_parent') as create, patch.object(storage, 'devices') as devices:
                    with self.assertRaisesRegex(ValueError, 'L2/P6'):
                        storage.probe(base, database, {})
                    devices.assert_not_called()
                    with self.assertRaisesRegex(ValueError, 'L2/P6'):
                        storage.prepare(base, database, mount)
                    create.assert_not_called()

    def test_btrfs_probe_checks_empty_scratch_directory_before_database_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            mount = dict(target=str(base), fstype='btrfs', uuid='fixture', source='/dev/sda')
            with patch.object(storage, 'mounted', return_value=mount), patch.object(storage, 'fstab', return_value=[]), \
                    patch.object(storage, 'devices', return_value=storage.disk_info([dict(name='sda', type='disk')])), \
                    patch.object(storage, 'available', return_value=100 * storage.GIB), \
                    patch.object(storage, 'command', side_effect=['', '----- /example']) as command, \
                    patch.object(storage, 'root_command') as root:
                with self.assertRaisesRegex(ValueError, 'confirm Btrfs'):
                    storage.probe(base, True, {})
                self.assertEqual(command.call_args_list[0].args[:2], ('chattr', '+C'))
                root.assert_not_called()
                self.assertEqual(list(base.iterdir()), [])

    def test_only_available_blocks_count(self):
        fake = SimpleNamespace(f_bavail=5, f_bfree=500, f_frsize=512)
        with patch.object(os, 'statvfs', return_value=fake):
            self.assertEqual(storage.available('/fixture'), 2560)

    def test_btrfs_requires_empty_and_verifies_attribute(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(storage, 'command') as command:
            root = Path(folder)
            (root / 'PG_VERSION').touch()
            with self.assertRaisesRegex(ValueError, 'empty'):
                storage.prepare_btrfs(root)
            command.assert_not_called()
            (root / 'PG_VERSION').unlink()
            command.side_effect = ['', '----- /example/C']
            with self.assertRaisesRegex(ValueError, 'C'):
                storage.prepare_btrfs(root)
            command.side_effect = ['', '--C-- /example']
            storage.prepare_btrfs(root)
            self.assertEqual(command.call_args_list[-2].args[:2], ('chattr', '+C'))

    def test_mount_wide_owner_cannot_qualify_fat_for_postgres(self):
        for fs in ('exfat', 'vfat'):
            with self.subTest(fs=fs), patch.object(storage, 'devices', return_value={'local': True}), \
                    self.assertRaisesRegex(ValueError, 'L1:'):
                storage.database_devices(dict(fstype=fs, uuid='ABC0-1247'))

    def test_missing_backup_link_support_names_the_failed_probe(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(os, 'link', side_effect=PermissionError):
            with self.assertRaisesRegex(ValueError, 'P4:'):
                storage.write_probe(Path(folder), False)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_backup_probe_cleans_up_even_on_fsync_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            storage.write_probe(root, False)
            with patch.object(os, 'fsync', side_effect=OSError('fixture failure')), self.assertRaises(OSError):
                storage.write_probe(root, False)
            self.assertEqual(list(root.iterdir()), [])

    def test_multi_device_btrfs_refuses_one_remote_member_or_missing_member(self):
        mount = dict(target='/srv', source='/dev/sda', fstype='btrfs')
        devices = 'Total devices 2\ndevid 1 path /dev/sda\ndevid 2 path /dev/nbd1'
        with patch.object(storage, 'command', side_effect=[
            devices, '{"blockdevices":[{"name":"sda","type":"disk"}]}',
            '{"blockdevices":[{"name":"nbd1","type":"disk"}]}',
        ]):
            self.assertFalse(storage.devices(mount)['local'])
        with patch.object(storage, 'command', return_value=devices.split('devid 2')[0]):
            with self.assertRaisesRegex(ValueError, 'L1'):
                storage.devices(mount)

        with patch.object(storage, 'command', return_value=devices.replace('/dev/nbd1', '/dev/sda')):
            with self.assertRaisesRegex(ValueError, 'L1'):
                storage.devices(mount)

    def test_zfs_is_reported_and_pool_members_checked(self):
        mount = dict(target='/srv', source='pool/dataset', fstype='zfs')
        with patch.object(storage, 'command', side_effect=[
                'pool\t30G\n\t/dev/sda\t30G', '{"blockdevices":[{"name":"sda","type":"disk"}]}']):
            info = storage.devices(mount)
        self.assertTrue(info['local'])
        self.assertIn('zfs', ' '.join(storage.warnings_for(mount, Path('/srv'), info, True)).lower())

    def test_thin_pool_can_be_full_with_free_filesystem_blocks(self):
        import json
        rows = [dict(lv_dm_path='/dev/mapper/vg-lv', vg_name='vg', pool_lv='pool', lv_name='lv'),
                dict(lv_dm_path='', vg_name='vg', lv_name='pool', lv_size='1000', data_percent='90', metadata_percent='80')]
        with patch.object(storage, 'root_command', side_effect=lambda *args: json.dumps(dict(report=[dict(lv=rows)]))):
            storage.check_space(5000, 100, {'vg-lv'})
            with self.assertRaisesRegex(ValueError, 'thin pool'):
                storage.check_space(5000, 101, {'vg-lv'})
            rows[1]['lv_dm_path'] = '/dev/mapper/vg-pool'
            storage.check_space(5000, 100, {'vg-lv', 'vg-pool-tpool'})
            with self.assertRaisesRegex(ValueError, 'thin pool'):
                storage.check_space(5000, 101, {'vg-lv', 'vg-pool-tpool'})
            for devices in ({'vg-pool-tpool'}, {'vg-lv', 'other-pool-tpool'}):
                with self.assertRaisesRegex(ValueError, 'could not identify'):
                    storage.check_space(5000, 1, devices)
            rows[1]['metadata_percent'] = '100'
            with self.assertRaisesRegex(ValueError, 'thin pool'):
                storage.check_space(5000, 1, {'vg-lv'})

    def test_setup_asks_again_and_persists_only_after_confirmation(self):
        from chronicle_ops import database_identity as identity
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(temporary.name)
        with patch.object(storage, 'available', return_value=10 * storage.GIB):
            root = Path.cwd()
            initial = 'COMPOSE_FILE=docker-compose.yml:overlays/backups.yml\n'
            Path('.env').write_text(initial)
            self.assertFalse(storage.fresh_restic_supported())
            compose = Path('docker-compose.yml')
            bundled = (Path(__file__).resolve().parents[2] / 'selfhost/docker-compose.yml').read_text()
            compose.write_text(bundled)
            self.assertTrue(storage.fresh_restic_supported())
            compose.write_text(bundled.replace('_postgres_data_19', '_postgres_data_18'))
            self.assertFalse(storage.fresh_restic_supported())
            mount = {'target': str(root), 'source': 'nas:/data', 'fstype': 'nfs4', 'uuid': None}
            with patch.object(identity, 'recorded', return_value=identity.FRESH), \
                    patch.object(storage, 'database_volume_path', return_value=None), \
                    patch.object(storage, 'status'), patch.object(storage, 'note'), \
                    patch.object(storage, 'command', return_value='/docker'), \
                    patch.object(storage, 'mounted', return_value=mount):
                with patch('builtins.input', side_effect=['', 'b', '', str(root), '']):
                    storage.setup(storage.read_env('.env'), root)
                self.assertEqual(Path('.env').read_text(), initial)
                self.assertFalse((root / 'chronicle').exists())
                with patch('builtins.input', side_effect=['', str(root), 'yes']):
                    storage.setup(storage.read_env('.env'), root)
                settings = storage.read_env('.env')
                self.assertEqual(storage.value(settings, 'CHRONICLE_BACKUP_DIR'), str(root / 'chronicle/backups'))
                self.assertEqual(storage.value(settings, 'CHRONICLE_DATA_DIR'), '')
                storage.check(settings)
                mount['source'] = '/dev/sda'
                with self.assertRaisesRegex(ValueError, 'Wrong backup disk'):
                    storage.check(settings)

    def test_existing_database_refuses_selection_before_any_write(self):
        from chronicle_ops import database_identity as identity
        with tempfile.TemporaryDirectory() as folder, patch.object(identity, 'recorded', return_value='123'), \
                patch.object(storage, 'prepare') as prepare, self.assertRaisesRegex(ValueError, 'first'):
            storage.setup({}, Path(folder))
        prepare.assert_not_called()

    def test_missing_overlay_and_changed_uuid_refused_before_start(self):
        with tempfile.TemporaryDirectory() as folder:
            target = storage.destination(Path(folder).resolve(), True)
            target.mkdir(parents=True)
            settings = dict(CHRONICLE_DATA_DIR=str(target), CHRONICLE_DATA_FS_UUID='expected')
            with self.assertRaisesRegex(ValueError, 'overlay'):
                storage.check(settings)
            settings['COMPOSE_FILE'] = 'docker-compose.yml:' + storage.OVERLAY
            with patch.object(storage, 'mounted', return_value={'uuid': 'other'}), \
                    self.assertRaisesRegex(ValueError, 'Wrong database disk'):
                storage.check(settings)

    def test_same_uuid_does_not_allow_remote_database_members(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            target = storage.destination(base, True)
            mount = dict(target=str(base), source='/dev/sda', fstype='btrfs', uuid='fixture')
            settings = dict(CHRONICLE_DATA_DIR=str(target), CHRONICLE_DATA_FS_UUID='fixture',
                            COMPOSE_FILE='docker-compose.yml:' + storage.OVERLAY)
            with patch.object(storage, 'mounted', return_value=mount), patch.object(storage, 'fstab', return_value=[]), \
                    patch.object(storage, 'devices', return_value=dict(local=False)), \
                    patch.object(storage, 'prepare_btrfs', side_effect=AssertionError('already writing')):
                with self.assertRaisesRegex(ValueError, 'L1'):
                    storage.prepare(base, True, mount)
                self.assertFalse(target.parent.exists())
                target.mkdir(parents=True)
                with self.assertRaisesRegex(ValueError, 'L1'):
                    storage.check_database(settings)

    def test_changed_destination_mount_stops_before_btrfs_configuration(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            mount = dict(target=str(base), source='/dev/sda', fstype='btrfs', uuid='fixture')
            with patch.object(storage, 'mounted', side_effect=[mount, mount, dict(mount, uuid='other')]), \
                    patch.object(storage, 'fstab', return_value=[]), patch.object(storage, 'devices', return_value=dict(local=True)), \
                    patch.object(storage, 'prepare_btrfs') as configure:
                with self.assertRaisesRegex(ValueError, 'Mount changed'):
                    storage.prepare(base, True, mount)
                configure.assert_not_called()

    def test_live_volume_with_wrong_bind_target_is_rejected(self):
        from chronicle_ops import database_identity as identity
        import json
        device = '/mnt/chronicle/postgres'
        opts = dict(type='none', o='bind', device=device)
        config = {'volumes': {'postgres_data': dict(name='site', driver='local', driver_opts=opts)},
                  'services': {'postgres': {'environment': {'CHRONICLE_DATA_GUARD': 'guard'}}}}
        with tempfile.TemporaryDirectory() as folder, patch.object(storage, 'check_database'), \
                patch.object(identity, 'run') as run:
            (Path(folder) / '.env').write_text('CHRONICLE_DATA_GUARD=guard\nCHRONICLE_DATA_DIR=' + device)
            run.return_value.stdout = json.dumps(dict(driver='local', options=opts))
            identity.verify_data_device(config, 'site', folder)
            run.return_value.stdout = json.dumps(dict(driver='local', options=dict(opts, device='/wrong')))
            with self.assertRaisesRegex(ValueError, 'Wrong PostgreSQL data disk'):
                identity.verify_data_device(config, 'site', folder)

    def test_restic_does_not_require_chown_or_hard_links(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(os, 'link') as link, \
                patch.object(storage, 'root_command') as root:
            storage.write_probe(Path(folder), False, restic=True)
            link.assert_not_called()
            root.assert_not_called()

    def test_rotation_uses_encrypted_service_and_checks_the_manifest(self):
        script = Path(__file__).resolve().parents[2] / 'selfhost/rotate-secret.sh'
        shell = """
source "$1"
CHRONICLE_BACKUP_ENGINE=restic
STATE_ROOT=/fixture
ROTATION_POSTGRES_CONTAINER=fixture
fail() { exit 1; }
database_identity() { [[ $1 == keyring ]]; }
rotation_docker() { printf '%064d\n' 1; }
dc() {
    [[ "$*" == 'run --rm --no-deps -T --entrypoint python3 db-backup /restic_set.py '* ]] || exit 2
    case "${!#}" in
        pre-rotation) echo "$SNAPSHOT" ;;
        keyring-copy) read -r received; [[ $received == "$(printf '%064d' 1)" ]] ;;
        *) exit 3 ;;
    esac
}
take_pre_rotation_backup
[[ $RECEIPT_DETAIL == "restic_snapshot=$SNAPSHOT" ]]
copy_and_verify_live_keyring
"""
        for snapshot in ['invalid', 'a' * 64]:
            result = subprocess.run(['bash', '-s', '--', str(script)], input=shell, text=True, capture_output=True,
                                    env=dict(PATH=os.environ['PATH'], SNAPSHOT=snapshot), timeout=10)
            self.assertEqual(result.returncode == 0, len(snapshot) == 64, result.stderr)

    def test_db_init_never_creates_plain_restic_keyring(self):
        script = Path(__file__).resolve().parents[2] / 'selfhost/db-init.sh'
        result = subprocess.run(['bash', str(script), '--copy-keyring'], input='0' * 64 + '\n', text=True,
                                capture_output=True, env=dict(PATH=os.environ['PATH'], CHRONICLE_BACKUP_ENGINE='restic'),
                                timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('encrypted backup service', result.stderr)

    def test_daemon_restart_guard_rejects_other_disk_empty_copy_and_moved_control_file(self):
        script = Path(__file__).resolve().parents[2] / 'selfhost/storage-entrypoint.sh'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data, guard = root / 'data', root / 'guard'
            data.mkdir()
            token = 'abcd:22:generated'
            env = dict(PATH=os.environ['PATH'], PGDATA=str(data), CHRONICLE_DATA_GUARD=token, FSID='abcd')
            wrapper = root / script.name
            wrapper.write_text("""
stat() { if [[ $1 == -f ]]; then echo "$FSID"; else echo 22; fi; }
sync() { :; }
pg_controldata() { echo "Database system identifier: 123"; }
""" + script.read_text().replace('/run/chronicle-storage', str(guard)).replace('/data/db', str(data))
                               .replace('exec /entrypoint.sh', 'exec /usr/bin/true'))

            def starts():
                return subprocess.run(['bash', wrapper], env=env, capture_output=True, timeout=5).returncode == 0

            self.assertFalse(starts())
            guard.mkdir()
            pending = guard / 'initialize'
            pending.write_text(token)
            env['FSID'] = 'wrong'
            self.assertFalse(starts())
            self.assertTrue(pending.exists())
            env['FSID'] = 'abcd'
            self.assertTrue(starts())
            self.assertFalse(starts())
            (data / 'PG_VERSION').write_text('18')
            (data / 'global').mkdir()
            control = data / 'global/pg_control'
            control.write_text('fixture')
            identity = data / '.chronicle-init'
            identity.write_text('0123456789ab 123\n')
            self.assertTrue(starts())
            env['FSID'] = 'other'
            self.assertFalse(starts())
            env['FSID'] = 'abcd'
            identity.write_text('0123456789ab 456\n')
            self.assertFalse(starts())
            identity.write_text('0123456789ab 123\n')
            control.rename(control.with_suffix('.moved'))
            self.assertFalse(starts())

    def test_operator_selection_survives_update(self):
        from chronicle_ops.env_migration import compose_selection, merge_env
        from chronicle_ops.envfile import parse_env_text
        settings = dict(COMPOSE_FILE='docker-compose.yml:overlays/mode-local-https.yml:overlays/backups.yml:'
                                     'overlays/storage.yml:overlays/restic.yml',
                        CHRONICLE_DATA_DIR='/db/chronicle/postgres', CHRONICLE_DATA_FS_UUID='uuid',
                        CHRONICLE_DATA_GUARD='fs:inode:key', CHRONICLE_BACKUP_DIR='/archive/chronicle/backups',
                        CHRONICLE_BACKUP_FS_ID='fixture')
        names, dropped = compose_selection(settings, Path.cwd())
        self.assertFalse(dropped)
        template = ''.join(key + '=\n' for key in settings)
        self.assertEqual(settings, parse_env_text(merge_env(settings, template, None, '.', names, preserve_images=True)))

    def test_optional_worker_does_not_inherit_operation_lock_or_wait_forever(self):
        with patch.dict(os.environ, {storage.LOCK_FD_ENV: '100'}), patch.object(storage, 'spawn') as spawn:
            worker = spawn.return_value
            worker.communicate.side_effect = subprocess.TimeoutExpired('fixture', 5)
            with self.assertRaisesRegex(ValueError, 'did not respond'):
                storage.check_optional(dict(CHRONICLE_OPTIONAL_BACKUP_DIR='/fixture', CHRONICLE_OPTIONAL_BACKUP_FS_ID='id'))
            self.assertNotIn(storage.LOCK_FD_ENV, spawn.call_args.kwargs['env'])
            self.assertTrue(spawn.call_args.kwargs['keep_terminal'])
            worker.kill.assert_called_once()
            self.assertEqual(5, worker.communicate.call_args.kwargs['timeout'])

    def test_missing_copy_mount_does_not_block_primary_or_erase_selection(self):
        primary = ['docker-compose.yml', 'overlays/backups.yml', 'overlays/restic.yml']
        both = [*primary, 'overlays/restic-copy.yml']
        with patch.object(storage, 'read_env', return_value={'CHRONICLE_OPTIONAL_BACKUP_DIR': '/disk'}), \
                patch.object(storage, 'check_optional', side_effect=[ValueError('offline'), set()]), \
                patch.object(storage, 'warn') as warn:
            self.assertEqual(primary, storage.startup_files(both, '.'))
            warn.assert_called_once()
            self.assertEqual([*primary, 'overlays/restic-copy.yml'], storage.startup_files(both, '.'))
            with self.assertRaisesRegex(ValueError, 'Missing required'):
                storage.startup_files(['overlays/restic-copy.yml'], '.')

    def test_optional_probe_checks_identity_and_leaves_no_files(self):
        mount = dict(source='nas:/fixture', target='/fixture', fstype='nfs4')
        with tempfile.TemporaryDirectory() as folder, patch.object(storage, 'mounted', return_value=mount), \
                patch.object(storage, 'available', return_value=10 * storage.GIB):
            root = Path(folder).resolve()
            identity, disks = storage.optional_worker('probe', str(root), '', '1')
            self.assertEqual(disks, [])
            self.assertEqual(list(root.iterdir()), [])
            destination = storage.optional_worker('prepare', str(root), identity, '')
            self.assertEqual(storage.optional_worker('check', destination, identity, ''), [])
            (Path(destination) / 'restic').mkdir()
            with self.assertRaisesRegex(ValueError, 'already exists'):
                storage.optional_worker('new', destination, identity, '')
            mount['source'] = 'nas:/other'
            with self.assertRaisesRegex(ValueError, 'Wrong second'):
                storage.optional_worker('check', destination, identity, '')

    def test_spanish_inventory_is_read_only_and_warns_on_shared_disk(self):
        mount = {'target': '/', 'uuid': 'disk', 'source': '/dev/sda', 'fstype': 'xfs', 'vfs-options': 'rw'}
        share = dict(mount, target='/mnt/share', source='nas:/backup', fstype='nfs4', uuid=None)
        def command(*args, **kwargs):
            return {'docker': '/var/lib/docker', 'stat': '2 1073741824', 'du': '1024 fixture',
                    'lsblk': '{"blockdevices":[{"name":"sda","type":"disk"}]}'}[args[0]]
        with patch.dict(os.environ, LC_ALL='es_ES'), patch.object(storage, 'command', command), \
                patch.object(storage, 'mounts', return_value=[mount, share]), \
                patch.object(storage, 'mounted', return_value=mount), patch.object(storage, 'table') as table, \
                patch.object(storage, 'fstab', return_value=['/', '/mnt/missing']), \
                patch.object(storage, 'write_probe') as write_probe, patch.object(storage, 'warn') as warn:
            storage.status({})
            write_probe.assert_not_called()
            self.assertIn('2.0 GiB', str(table.call_args))
            self.assertIn('solo copias', str(table.call_args))
            self.assertIn('disco del sistema', str(table.call_args))
            self.assertIn('/mnt/missing', str(warn.call_args_list))
            self.assertIn('Si falla un disco', str(warn.call_args_list))

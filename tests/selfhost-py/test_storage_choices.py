"""S2. Drive the real storage prompts and private settings writer with the S1 inventory."""
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chronicle_ops import __main__ as cli
from chronicle_ops import database_identity, storage
from chronicle_ops.envfile import read_env, value
from storage_inventory import Inventory


class StorageChoiceTests(unittest.TestCase):
    def exercise(self, answers, *, floor=5, failure=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            inventory = Inventory(root)
            # Relocate even / so no answer can select a real mount.
            inventory.mounts[0]['target'] = str(root / 'root')
            expected_mounts = [str(root / 'root') if path == '/' else path for path in inventory.fstab()]
            for row in inventory.mounts:
                Path(row['target']).mkdir()
            (root / 'disk-unmounted').mkdir()
            state = root / 'system/state'
            state.mkdir()
            database_identity.setup(state)
            settings = state / '.env'
            initial = f'COMPOSE_FILE=docker-compose.yml:overlays/backups.yml\nMIN_FREE_DISK_GIB={floor}\n'
            storage.write_text(settings, initial)
            owners = set()
            stat = Path.stat

            def command(*args, **kwargs):
                if args[0] == 'findmnt' and '-T' in args:
                    path = Path(args[-1])
                    if path in (Path('/'), root / 'disk-unmounted'):
                        args = (*args[:-1], str(root / 'root'))
                    else:
                        self.assertTrue(path.is_relative_to(root))
                return inventory.command(*args, **kwargs)

            def privileged(*args, **kwargs):
                if args[0] == 'lvs':
                    return inventory.command(*args, **kwargs)
                self.assertEqual(args[:3], ('chown', '-h', '26:26'))
                for name in args[3:]:
                    self.assertTrue(Path(name).is_relative_to(root))
                    if not Path(name).is_relative_to(root / 'usb-exfat'):
                        owners.add(Path(name))

            def metadata(path, **kwargs):
                result = stat(path, **kwargs)
                if path in owners:
                    return os.stat_result((*result[:4], 26, 26, *result[6:]))
                return result

            def optional(action, path, identity='', floor=''):
                return storage.optional_worker(action, path, identity, floor)

            stdin = io.StringIO('\n'.join(answers).replace('<root>', str(root)) + '\n')
            out = io.StringIO()
            stdin.isatty = out.isatty = lambda: True
            previous = Path.cwd()
            os.chdir(state)
            try:
                with patch.dict(os.environ, NO_COLOR='1', LC_ALL='C', COLUMNS='480', LINES='25',
                                CHRONICLE_OPS_STATE=str(state)), \
                        patch.object(storage, 'command', command), patch.object(storage, 'root_command', privileged), \
                        patch.object(storage, 'fstab', return_value=expected_mounts), patch.object(Path, 'stat', metadata), \
                        patch.object(storage, 'available', lambda path: inventory.free.get(path.name, 16 * storage.GIB)), \
                        patch.object(storage, 'database_volume_path', return_value=None), \
                        patch.object(storage, 'fresh_restic_supported', return_value=True), \
                        patch.object(storage, 'optional', optional), patch('signal.signal'), \
                        patch.object(sys, 'stdin', stdin), patch.object(sys, 'stdout', out), patch.object(sys, 'stderr', out):
                    result = cli.run_cli(['storage', 'setup'])
                    text = out.getvalue()
                    self.assertEqual(result, int(bool(failure)), text)
                    self.assertIn('1. Choose a local folder', text)
                    self.assertIn('2. Choose a backup folder', text)
                    self.assertNotIn('Press 1 for encrypted backups', text)
                    self.assertIn('3. Choose a second backup folder', text)
                    self.assertNotIn('\x1b', text)
                    if failure:
                        self.assertIn(failure, text)
                        self.assertEqual(settings.read_text(), initial)
                        self.assertFalse(list(root.glob('*/chronicle')))
                    else:
                        self.assertEqual(stdin.read(), '', text)
                    saved = read_env(settings)
                    storage.check(saved)
                    storage.check_optional(saved)
                    self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
                    return inventory, saved, text.replace(str(root), '<root>')
            finally:
                os.chdir(previous)

    def test_enter_and_cancel_keep_defaults(self):
        for answers in (['', '', '', ''], ['3', '7', '8', ''], ['3', '7', '8', 'b', 'q']):
            with self.subTest(answers=answers):
                _, settings, text = self.exercise(answers)
                self.assertEqual(set(settings), {'COMPOSE_FILE', 'MIN_FREE_DISK_GIB'})
                self.assertIn('postgres_data', text)
                self.assertIn('/system/state/backups', text)
                self.assertIn('One disk failure', text)

    def test_each_database_candidate(self):
        for number, name in enumerate(('root', 'system', 'separate', 'lvm', 'encrypted', 'usb-ext4',
                                       'nfs', 'smb', 'usb-exfat'), 1):
            failure = {'nfs': 'L1:', 'smb': 'L1:', 'usb-ext4': 'L4/P5:', 'usb-exfat': 'L1:'}.get(name)
            with self.subTest(name=name):
                inventory, saved, text = self.exercise([str(number), '', '', 'yes'], failure=failure)
                row = next(line for line in text.splitlines() if f'[{number}] <root>/{name}' in line)
                if name in ('system', 'root'):
                    self.assertIn('system disk', row)
                if name in ('nfs', 'smb'):
                    self.assertIn('backups only', row)
                if name.startswith('usb-'):
                    self.assertIn('removable', row)
                if name == 'lvm':
                    self.assertIn('LVM', row)
                    self.assertIn('sda', row)
                    self.assertIn('vdc', row)
                if failure:
                    self.assertIn(f'<root>/{name}', text.split('Details:')[-1])
                    continue
                mount = inventory.mounts[number - 1]
                self.assertEqual(value(saved, 'CHRONICLE_DATA_DIR'), mount['target'] + '/chronicle/postgres')
                self.assertEqual(value(saved, 'CHRONICLE_DATA_FS_UUID'), mount['uuid'])
                self.assertTrue(value(saved, 'CHRONICLE_DATA_GUARD').startswith('fed:'))
                self.assertTrue(value(saved, 'COMPOSE_FILE').endswith(':' + storage.OVERLAY))
                self.assertEqual('Disk encryption could not be confirmed' in text.split('3. Choose a second backup folder')[-1],
                                 name != 'encrypted')
        _, _, text = self.exercise(['6', '', '', 'yes'], floor=3)
        self.assertIn('Removing this disk will interrupt', text)
        self.exercise(['9', '', '', 'yes'], floor=3, failure='L1:')

    def test_backup_capacity_and_overlapping_physical_disks(self):
        for number in ('6', '9'):
            self.exercise(['', number, '', 'yes'], failure='L4/P5:')
            self.exercise(['', '', number, 'yes'], failure='L4/P5:')
        _, _, text = self.exercise(['4', '3', '5', 'yes'])
        review = text.split('3. Choose a second backup folder')[-1]
        self.assertIn('One disk failure', review)
        self.assertIn('shares a disk', review)
        self.exercise(['', '7', '7', 'yes'], failure='Use separate folders')

    def test_each_encrypted_backup_candidate_at_both_locations(self):
        for number in range(1, 10):
            for second in (False, True):
                with self.subTest(number=number, second=second):
                    choice = str(number)
                    answers = ['', '' if second else choice, choice if second else '', 'yes']
                    inventory, saved, text = self.exercise(answers, floor=3)
                    mount = inventory.mounts[number - 1]
                    prefix = 'CHRONICLE_OPTIONAL_BACKUP_' if second else 'CHRONICLE_BACKUP_'
                    self.assertEqual(value(saved, prefix + 'DIR'), mount['target'] + '/chronicle/backups')
                    self.assertEqual(value(saved, prefix + 'FS_ID'), storage.backup_identity(mount))
                    self.assertEqual(value(saved, 'CHRONICLE_BACKUP_ENGINE'), 'restic')
                    self.assertIn('3. Choose a second backup folder', text)
                    if number <= 2:
                        self.assertIn('shares a disk' if second else 'One disk failure', text.split('3. Choose a second backup folder')[-1])

    def test_unmounted_target_is_never_numbered_and_cannot_be_typed(self):
        for answers in (['<root>/disk-unmounted', '', ''], ['', '<root>/disk-unmounted', ''],
                        ['', '', '<root>/disk-unmounted']):
            with self.subTest(answers=answers):
                _, _, text = self.exercise(answers, failure='L2/P6:')
                self.assertNotRegex(text, r'\[\d+\] <root>/disk-unmounted')

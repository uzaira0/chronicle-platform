"""S1 exercises the real command parser and plain terminal renderer with recorded device rows."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from chronicle_ops import __main__, storage, storage_move
from storage_inventory import Inventory


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.inventory = Inventory('/srv')

    def display(self, state='/srv/system'):
        out, err = StringIO(), StringIO()
        with patch.dict(os.environ, CHRONICLE_OPS_STATE=state, LC_ALL='C'), \
                patch.object(storage, 'command', self.inventory.command), \
                patch.object(storage, 'fstab', self.inventory.fstab), \
                patch.object(storage, 'read_env', return_value={}), \
                patch.object(storage_move, 'report_copies'), \
                patch.object(Path, 'exists', return_value=True), \
                patch.object(__main__.signal, 'signal'), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(__main__.run_cli(['storage']), 0, err.getvalue())
        cells = [re.split(r' {2,}', line.strip()) for line in out.getvalue().splitlines()]
        return {key: row for key, *row in cells}, err.getvalue()

    def test_locations_and_disk_table(self):
        table, warnings = self.display()
        self.assertEqual(table['Backups'], ['/srv/system/backups', '1.00 GiB'])
        for use, volume in [('Database', 'postgres_data_19'), ('Key store', 'postgres_tde_keyring_19')]:
            self.assertEqual(table[use], [f'/srv/system/docker/volumes/chronicle-selfhost_{volume}/_data', '1.00 GiB'])
        self.assertIn('One disk failure', warnings)
        self.assertIn('system disk', table['/srv/system'][-1])
        self.assertEqual(table['/srv/separate'][-1], 'vdc, encryption unverified')
        self.assertEqual(table['/srv/encrypted'][-1], 'sda, encrypted')
        self.assertEqual(table['/srv/lvm'], ['xfs', 'rw,relatime', '8.8 GiB', 'sda, vdc, LVM, encryption unverified'])
        self.assertNotIn('LVM', warnings)
        self.assertNotIn('One disk failure', self.display('/srv/separate')[1])

    def test_recorded_thin_pool_counts_same_disk_only_once(self):
        pool = self.inventory.disks['/dev/mapper/DATA_VG-data']['children'][0]
        pool['children'][1]['children'] = [self.inventory.disks['/dev/sda']]
        table, warnings = self.display()
        self.assertEqual(table['/srv/lvm'][-1], 'sda, LVM, encryption unverified')
        self.assertNotIn('LVM', warnings)

    def test_both_usb_flags_and_network_shares(self):
        table, warnings = self.display('/srv/nfs')
        for name, fs, disk in [('usb-ext4', 'ext4', 'sdc'), ('usb-exfat', 'exfat', 'sdb')]:
            row = table['/srv/' + name]
            self.assertEqual(row[0], fs)
            self.assertIn(disk + ', USB, removable', row[-1])
        self.assertIn('backups only', table['/srv/usb-exfat'][-1])
        for name, fs in [('nfs', 'nfs4'), ('smb', 'cifs')]:
            row = table['/srv/' + name]
            self.assertEqual(row[0], fs)
            self.assertIn('backups only', row[-1])
        self.assertIn('Physical separation', warnings)
        self.assertNotIn('One disk failure', warnings)
        self.assertNotIn('127.0.0.1', str(table) + warnings)

    def test_missing_fstab_entry_only_suggests_targeted_recovery(self):
        table, warnings = self.display()
        self.assertNotIn('/srv/disk-unmounted', table)
        self.assertIn('lsblk', warnings)
        self.assertIn('sudo mount --target /srv/disk-unmounted', warnings)
        self.assertIn('findmnt --mountpoint /srv/disk-unmounted', warnings)
        self.assertNotIn('mkfs', warnings)
        self.assertNotIn('mount -a', warnings)

    def test_partial_disk_chain_cannot_confirm_encryption(self):
        encrypted = self.inventory.disks['/dev/mapper/secure']
        encrypted['children'].append(self.inventory.disks['/dev/loop0'])
        table, _ = self.display()
        self.assertIn('encryption unverified', table['/srv/encrypted'][-1])
        self.assertIn('backups only', table['/srv/encrypted'][-1])

    def test_mount_recovery_respects_literal_fstab_paths(self):
        self.inventory.fstab = lambda: ['/', '/srv/study data', '/srv/offline\nunsafe']
        _, warnings = self.display()
        self.assertIn("sudo mount --target '/srv/study data'", warnings)
        self.assertEqual(warnings.count('sudo mount --target'), 1)
        self.assertNotIn('offline\nunsafe', warnings)

"""S1/S2 replay, filtered to the columns Chronicle reads. All commands stay in memory.

linux-work/logs/52-vm-usb.log lines 4–69 supplied the lsblk rows (serial omitted).
The archive has text, not JSON, for findmnt. Rebuild the JSON shape from
40-guards-vm.log:10, 64-g0-vm.log:4, 70-selinux.log:18–20, 53-vm-usb-targets.log:41,128
and 35-l1-targets.log:19–34,67. Mount names are relocatable. UUIDs, unrecorded
options, Docker paths, sizes and the lvs report are synthetic. The recorded thin
pool uses sda twice. The second disk and crypt mapping are explicit S1 variants.
"""
import json
from pathlib import Path


class Inventory:
    def __init__(self, root):
        self.root = Path(root)
        disk = {row['name']: row for row in json.loads(
            (Path(__file__).parent / 'fixtures/storage-lsblk.json').read_text())['blockdevices']}

        def device(name, kind, *children):
            return dict(name=name, type=kind, tran=None, rm=False, hotplug=False, children=list(children))

        self.disks = {'/dev/' + name: row for name, row in disk.items()}
        self.disks['/dev/vda3'] = device('vda3', 'part', disk['vda'])
        self.disks['/dev/mapper/secure'] = device('secure', 'crypt', disk['sda'])
        self.disks['/dev/mapper/DATA_VG-data'] = device(
            'DATA_VG-data', 'lvm', device('DATA_VG-pool-tpool', 'lvm',
                                         device('DATA_VG-pool_tmeta', 'lvm', disk['sda']),
                                         device('DATA_VG-pool_tdata', 'lvm', disk['vdc'])))
        rows = [
            ('/', 'xfs', '/dev/vda3'),
            ('system', 'xfs', '/dev/vda3'),
            ('separate', 'xfs', '/dev/vdc'),
            ('lvm', 'xfs', '/dev/mapper/DATA_VG-data'),
            ('encrypted', 'ext4', '/dev/mapper/secure'),
            ('usb-ext4', 'ext4', '/dev/sdc'),
            ('nfs', 'nfs4', '127.0.0.1:/srv/exports/nrs'),
            ('smb', 'cifs', '//127.0.0.1/backups'),
            ('usb-exfat', 'exfat', '/dev/sdb'),
        ]
        self.mounts = [{'target': str(self.root / name), 'source': source, 'fstype': fs,
                        'uuid': 'fixture-' + Path(source).name if source.startswith('/dev/') else None,
                        'vfs-options': 'rw,relatime'} for name, fs, source in rows]
        self.free = {'usb-ext4': 3911069696, 'usb-exfat': 4291624960, 'lvm': 9493958656,
                     'nfs': 15006171136, 'smb': 19864473600}
        self.docker = self.root / 'system/docker'

    def fstab(self):
        return ['/', str(self.root / 'lvm'), str(self.root / 'disk-unmounted')]

    def command(self, *args, **kwargs):
        if args[0] == 'findmnt':
            rows = self.mounts
            if '-T' in args:
                path = Path(args[-1])
                rows = [max((m for m in rows if path.is_relative_to(m['target'])), key=lambda m: len(m['target']))]
            return json.dumps(dict(filesystems=rows))
        if args[0] == 'lsblk':
            return json.dumps(dict(blockdevices=[self.disks[args[-1]]]))
        if args[:2] == ('docker', 'info'):
            return str(self.docker)
        if args[:3] == ('docker', 'volume', 'inspect'):
            return str(self.docker / 'volumes' / args[-1] / '_data')
        if args[0] == 'du':
            return '1073741824 fixture'
        if args[0] == 'stat':
            if '%i' in args:
                return 'fed'
            count = self.free.get(Path(args[-1]).name, 16 * 1024**3)
            return f'{count // 4096} 4096'
        if args[0] == 'lvs':
            rows = [dict(vg_name='DATA_VG', lv_name=name, lv_dm_path='/dev/mapper/' + name, pool_lv='',
                         lv_size='12884901888', data_percent='10', metadata_percent='2')
                    for name in ('DATA_VG-data', 'DATA_VG-pool-tpool', 'DATA_VG-pool_tmeta', 'DATA_VG-pool_tdata')]
            rows[0]['pool_lv'] = rows[1]['lv_name']
            return json.dumps(dict(report=[dict(lv=rows)]))
        if args[0] == 'systemctl':
            return ''
        raise AssertionError(args)

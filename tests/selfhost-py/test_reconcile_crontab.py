"""The operator crontab edit leaves cronie a place for its backup of the previous crontab.

cronie 1.7 (Alpine, Fedora) saves the previous crontab to $XDG_CACHE_HOME/crontab/crontab.bak,
default ~/.cache/crontab, creating only the last directory. An operator account made with
`adduser` has no ~/.cache, so every rewrite printed
`$HOME/.cache/crontab: mkdir: No such file or directory` (the operator's home) and kept no backup. The fake
crontab here does what cronie does.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from chronicle_ops import reconcile

CRONIE = '''#!/bin/sh
# cronie's crontab, reduced to its backup step: one mkdir of the backup directory, not recursive.
table="$CRONTAB_FIXTURE"
if [ "$1" = -l ]; then
  [ -f "$table" ] || { echo "no crontab for $(id -un)" >&2; exit 1; }
  cat "$table"; exit 0
fi
if [ -f "$table" ]; then
  backup="${XDG_CACHE_HOME:-$HOME/.cache}/crontab"
  if [ ! -d "$backup" ] && ! mkdir "$backup" 2>/dev/null; then
    echo "$backup: mkdir: No such file or directory" >&2
  else
    cp "$table" "$backup/crontab.bak"
    echo "Backup of $(id -un)'s previous crontab saved to $backup/crontab.bak"
  fi
fi
cat >"$table"
'''


class CrontabBackupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='crontab-')
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        self.home, self.bin = folder / 'home', folder / 'bin'
        self.home.mkdir()
        self.bin.mkdir()
        (self.bin / 'crontab').write_text(CRONIE)
        (self.bin / 'crontab').chmod(0o755)
        self.table = folder / 'table'
        self.table.write_text('# an earlier schedule\n')
        environment = {key: value for key, value in os.environ.items() if key != 'XDG_CACHE_HOME'}
        environment.update(HOME=str(self.home), CRONTAB_FIXTURE=str(self.table),
                           PATH=str(self.bin) + os.pathsep + os.environ['PATH'])
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self):
        result = subprocess.run(['python3', '-s', '-c', 'from chronicle_ops.reconcile import write_crontab; '
                                 'write_crontab(b"# chronicle\\n")'], capture_output=True, text=True, timeout=30,
                                env=dict(os.environ, PYTHONPATH=str(Path(reconcile.__file__).resolve().parents[1])))
        self.assertEqual(0, result.returncode, result.stderr)
        return result.stdout + result.stderr

    def test_a_rewrite_on_an_account_without_a_cache_directory_keeps_cronies_backup(self):
        self.assertEqual('', self.write())
        self.assertEqual('# chronicle\n', self.table.read_text())
        self.assertEqual('# an earlier schedule\n', (self.home / '.cache/crontab/crontab.bak').read_text())
        self.assertEqual(0o700, (self.home / '.cache').stat().st_mode & 0o777)

    def test_an_xdg_cache_home_is_the_directory_prepared(self):
        cache = self.home / 'elsewhere'
        os.environ['XDG_CACHE_HOME'] = str(cache)
        self.assertEqual('', self.write())
        self.assertTrue((cache / 'crontab/crontab.bak').is_file())
        self.assertFalse((self.home / '.cache').exists())

    def test_a_failed_write_still_names_crontabs_own_message(self):
        (self.bin / 'crontab').write_text('#!/bin/sh\ncat >/dev/null\necho "crontab: permission denied" >&2\nexit 1\n')
        with self.assertRaisesRegex(ValueError, 'permission denied'):
            reconcile.write_crontab(b'# chronicle\n')

    def test_install_keeps_the_last_existing_entry_without_a_trailing_newline(self):
        existing = b'30 0 * * * /usr/local/bin/nightly-report  '
        self.table.write_bytes(existing)

        with patch('chronicle_ops.reconcile.platform.system', return_value='Linux'), \
             patch.dict(os.environ, {reconcile.ENABLED_ENV: 'true'}):
            reconcile.install(self.home / 'chronicle', self.home, 'pilot')

        lines = self.table.read_bytes().split(b'\n')
        self.assertEqual(existing, lines[0])
        self.assertTrue(lines[1].startswith(b'@reboot '))
        self.assertTrue(lines[2].startswith(f'*/{reconcile.INTERVAL_MINUTES} '.encode('ascii')))
        self.assertEqual(existing, (self.home / '.cache/crontab/crontab.bak').read_bytes())

    def test_scheduled_partition_process_gets_the_running_operators_ids(self):
        from selfhost_fixture import copy_selfhost_fixture
        copy_selfhost_fixture(self.home)
        (self.home / '.env').write_text('CHRONICLE_RECONCILE_ENABLED=true\n')
        launcher = self.home / 'chronicle'
        launcher.write_text('#!/bin/sh\nexit 0\n')
        launcher.chmod(0o700)
        # Observe the environment in the partition process without needing a live cluster or waiting until 03:10.
        (self.home / 'chronicle_ops/partitions.py').write_text(
            'import os\nprint(os.getenv("CHRONICLE_HOST_UID"), os.getenv("CHRONICLE_HOST_GID"))\n')
        with patch('chronicle_ops.reconcile.platform.system', return_value='Linux'), \
             patch.dict(os.environ, {reconcile.ENABLED_ENV: 'true'}):
            reconcile.install(launcher, self.home, 'pilot')

        for inherited in ({}, {'CHRONICLE_HOST_UID': 'stale', 'CHRONICLE_HOST_GID': 'stale'}):
            with self.subTest(inherited=inherited):
                subprocess.run(['bash', str(self.home / 'reconcile.sh')], check=True, timeout=10,
                               env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin', **inherited})
                self.assertEqual((self.home / 'reconcile.log').read_text().strip(), f'{os.geteuid()} {os.getegid()}')

    def test_uninstall_skips_the_write_without_a_matching_job(self):
        reconcile.uninstall(self.home, 'pilot')
        self.assertEqual(b'# an earlier schedule\n', self.table.read_bytes())
        self.assertFalse((self.home / '.cache').exists())

        self.table.unlink()
        reconcile.uninstall(self.home, 'pilot')
        self.assertFalse(self.table.exists())

    def test_uninstall_preserves_every_other_byte(self):
        preceding = (b'# operator comment \xff # chronicle-reconcile:pilot\r\n'
                     b'\n0 1 * * * other # chronicle-reconcile:pilot-backup\n')
        removed = b'@reboot old # chronicle-reconcile:pilot\r\n'
        remaining = b'\n30 0 * * * unrelated  \n'
        self.table.write_bytes(preceding + removed + remaining)

        reconcile.uninstall(self.home, 'pilot')

        self.assertEqual(preceding + remaining, self.table.read_bytes())
        self.assertEqual(preceding + removed + remaining, (self.home / '.cache/crontab/crontab.bak').read_bytes())


if __name__ == '__main__':
    unittest.main()

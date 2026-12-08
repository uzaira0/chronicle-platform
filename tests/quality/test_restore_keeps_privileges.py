"""No script restores or dumps a Chronicle database without its privileges.

restore-chronicle.sh loaded every dump with `pg_restore --no-acl` from its first commit: the restored
database carried none of the runtime roles' grants, chronicle_app could read none of the 71 tables, and
the backend never became ready (batch 2 full-stack drill, run-8). The Hetzner restores used
`--no-privileges` and then re-ran init-db-roles.sql, losing every grant and revoke a migration made
outside that file (V17's revoke of pg_stat_statements_reset). docker/restore-privileges.sh is how a
restore keeps them; this test fails on any tracked script, manifest or Python module that passes
--no-acl, --no-privileges or -x to pg_restore or pg_dump.

Blind spots: a flag assembled at run time (a variable holding "--no-acl") and a short -x flag on a
continuation line after the one naming pg_restore or pg_dump."""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SELF = Path(__file__).resolve().relative_to(ROOT).as_posix()
LONG_FLAGS = re.compile(r'--no-acl\b|--no-privileges\b')
SHORT_FLAG = re.compile(r'\bpg_(?:restore|dump)\b[^\n]*\s-x\b')
SUFFIXES = ('.sh', '.py', '.yml', '.yaml', '.bash')


def tracked_files():
    listing = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z'], check=True, capture_output=True).stdout
    for name in listing.decode().split('\0'):
        if name and name != SELF and not name.startswith('docs/') and (name.endswith(SUFFIXES) or '.' not in Path(name).name):
            path = ROOT / name
            if path.is_file():
                yield name, path


def findings():
    found = []
    for name, path in tracked_files():
        try:
            text = path.read_text(encoding='utf-8')
        except (UnicodeDecodeError, OSError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if LONG_FLAGS.search(line) or SHORT_FLAG.search(line):
                found.append(f'{name}:{number}: {line.strip()}')
    return found


class RestoreKeepsPrivilegesTest(unittest.TestCase):
    def test_no_script_restores_or_dumps_without_privileges(self):
        self.assertEqual([], findings(), 'these lines drop the privileges of a dump (see docker/restore-privileges.sh)')

    def test_the_check_sees_each_form(self):
        for line in ('pg_restore --exit-on-error --no-owner --no-acl "$dump"',
                     '    --exit-on-error --no-owner --no-privileges',
                     'pg_dump -Fc -x -d chronicle'):
            self.assertTrue(LONG_FLAGS.search(line) or SHORT_FLAG.search(line), line)
        self.assertFalse(LONG_FLAGS.search('pg_restore --exit-on-error --no-owner "$dump"'))
        self.assertFalse(SHORT_FLAG.search('set -x'))


if __name__ == '__main__':
    unittest.main()

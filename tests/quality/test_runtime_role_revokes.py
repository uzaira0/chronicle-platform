"""docker/init-db-roles.sql owns which privileges the runtime roles must not hold.

Two checks enforce those revokes on a live database: the restore's runtime-role check
(verify_runtime_role_privileges in docker/restore-privileges.sh, run by restore-chronicle.sh and the
Hetzner restores) and the self-host doctor's DATABASE_PRIVILEGES_SQL (selfhost/chronicle_ops/verify.py,
also run by selfhost/restore.sh). Each keeps its own list of (kind, object, role, privileges) rows, and
a revoke added to init-db-roles.sql had to be copied into both by hand. This test reads every REVOKE of
init-db-roles.sql (a REVOKE in a FOREACH loop once per array element, ALL expanded to the object's
privileges, a later GRANT taking back what it grants) and fails when either list misses one or holds one
init-db-roles.sql does not revoke, naming each (object, role, privilege).

The lists stay plain SQL in the scripts that run them rather than being derived from init-db-roles.sql
when a restore runs: deriving them would put a parser for PL/pgSQL (loops, EXECUTE format) into every
restore and doctor run, where a statement it failed to read would silently drop a check; here a
statement it cannot read fails the test.
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INIT_DB_ROLES = ROOT / 'docker/init-db-roles.sql'
RESTORE_LIST = ROOT / 'docker/restore-privileges.sh'
DOCTOR_LIST = ROOT / 'selfhost/chronicle_ops/verify.py'

ALL = {
    'table': ('SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER', 'MAINTAIN'),
    'schema': ('USAGE', 'CREATE'),
    'function': ('EXECUTE',),
}
STATEMENT = re.compile(
    r'(?<!IN SCHEMA public )\b(REVOKE|GRANT) ([A-Z][A-Z, ]*?) ON (?:(TABLE|SCHEMA|FUNCTION) )?'
    r'([A-Za-z_][\w.]*(?:\(\))?) (FROM|TO) ([\w, ]+?);')
LOOP = re.compile(r"FOREACH (\w+) IN ARRAY ARRAY\[(.*?)\] LOOP(.*?)END LOOP;", re.S)
FORMATTED = re.compile(r"EXECUTE format\('((?:REVOKE|GRANT) [^']*%I[^']*)', (\w+)\);")
ROW = re.compile(r"\('(table|schema|function)',\s*'([^']+)',\s*'([^']+)',\s*'([A-Z,]+)'")


def normalized(sql):
    """SQL without comments, whitespace runs folded, FOREACH loops over a literal array unrolled."""
    sql = re.sub(r'--[^\n]*', '', sql)

    def unroll(loop):
        variable, names, body = loop.group(1), re.findall(r"'(\w+)'", loop.group(2)), loop.group(3)
        statements = []
        for name in names:
            for template, argument in FORMATTED.findall(body):
                if argument != variable:
                    raise ValueError(f'a format() in the {variable} loop takes {argument}')
                statements.append(template.replace('%I', name) + ';')
        return ' '.join(statements)

    return re.sub(r'\s+', ' ', LOOP.sub(unroll, sql))


def object_of(kind, name):
    if kind == 'schema':
        return 'schema', name
    name = name.removeprefix('public.')
    return ('function', name) if kind == 'function' else ('table', name)


def revoked(sql):
    """{(kind, object, role, privilege)} init-db-roles.sql leaves revoked, in statement order."""
    atoms = set()
    for action, privileges, kind, name, _, roles in STATEMENT.findall(normalized(sql)):
        kind, name = object_of((kind or 'table').lower(), name)
        words = [word.strip() for word in privileges.split(',')]
        if words in (['ALL'], ['ALL PRIVILEGES']):
            words = list(ALL[kind])
        for role in (role.strip().lower() for role in roles.split(',')):
            for word in words:
                if word not in ALL[kind]:
                    raise ValueError(f'{action} {word} is not a {kind} privilege')
                atom = (kind, name, role, word)
                (atoms.add if action == 'REVOKE' else atoms.discard)(atom)
    # A GRANT of a privilege the roles never had revoked (USAGE on the schema) leaves nothing.
    return atoms


def listed(text):
    """{(kind, object, role, privilege)} of a list's ('kind', 'object', 'role', 'PRIVILEGES') rows."""
    return {(kind, name, role, word) for kind, name, role, privileges in ROW.findall(text)
            for word in privileges.split(',')}


def report(atoms):
    return [f'{kind} {name}: {role} {privilege}' for kind, name, role, privilege in sorted(atoms)]


class RuntimeRoleRevokesTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.expected = revoked(INIT_DB_ROLES.read_text(encoding='utf-8'))

    def test_init_db_roles_is_read(self):
        # Statements of each form the file uses: plain, guarded, in the audit-table loop, ALL, and
        # a REVOKE followed by a GRANT of part of it.
        for atom in (('schema', 'public', 'public', 'CREATE'),
                     ('table', 'chronicle_participant_token_key', 'chronicle_admin', 'MAINTAIN'),
                     ('table', 'study_settings_audit', 'chronicle_app', 'TRUNCATE'),
                     ('table', 'audit', 'chronicle_app', 'SELECT'),
                     ('table', 'restore_continuity_reconciliations', 'chronicle_app', 'REFERENCES'),
                     ('function', 'record_data_collection_settings_revision()', 'chronicle_admin', 'EXECUTE')):
            self.assertIn(atom, self.expected)
        self.assertNotIn(('table', 'restore_continuity_reconciliations', 'chronicle_admin', 'SELECT'), self.expected)

    def check(self, path):
        present = listed(path.read_text(encoding='utf-8'))
        relative = path.relative_to(ROOT)
        self.assertEqual([], report(self.expected - present),
                         f'{relative} does not check these revokes of docker/init-db-roles.sql')
        self.assertEqual([], report(present - self.expected),
                         f'{relative} checks these, which docker/init-db-roles.sql does not revoke')

    def test_restore_runtime_role_check_matches(self):
        self.check(RESTORE_LIST)

    def test_doctor_privilege_check_matches(self):
        self.check(DOCTOR_LIST)


if __name__ == '__main__':
    unittest.main()

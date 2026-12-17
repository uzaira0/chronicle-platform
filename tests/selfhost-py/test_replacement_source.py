"""Planned handoff guards with no real Docker or PostgreSQL access."""
import os
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'selfhost'))
from chronicle_ops import replacement_source as source
from chronicle_ops import replacement_target as target


class SourceTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.container = 'a' * 64
        self.digest = 'b' * 64
        self.request = ('state', 'site', '1234')
        stack.enter_context(patch.dict(os.environ, CHRONICLE_OPS_PROJECT='site', CHRONICLE_OPS_STATE='state'))
        config = {'services': {service: {'environment': {'POSTGRES_DB': 'study'}}
                               for service in ('postgres', 'db-backup')}}
        for name, value in {'recorded': '1234', 'restore_reservation': None, 'restore_fence': None,
                            'require_installed_storage': None, 'postgres_container': self.container, 'config_json': config,
                            'verify_container': 'running', 'volume_identity': '1234', 'keyring_identity': self.digest,
                            'verify_provider': None, 'postgres_sql': 'pg19-1'}.items():
            stack.enter_context(patch.object(source.db, name, return_value=value))
        stack.enter_context(patch.object(target, 'holds_operation_lock', return_value=True))
        stack.enter_context(patch.object(target.backup_setup, 'fresh_restic_supported', return_value=True))
        self.docker = stack.enter_context(patch.object(target, 'run'))
        self.docker.return_value.stdout = self.container + '|running|postgres\nother|exited|backend\n'
        self.sql = stack.enter_context(patch.object(source, 'maintenance', return_value='42|t|f'))

    def prepare(self, **kwargs):
        return source.prepare_source(*self.request, '42', self.digest, **kwargs)

    def test_read_only_preflight_then_guarded_revoke_and_readback(self):
        self.assertEqual(source.preflight_source(*self.request), (self.container, '42', self.digest))
        self.assertNotIn('REVOKE', self.sql.call_args.args[1])
        self.sql.side_effect = ['42|t|f', '', '42|t|t']
        self.assertFalse(self.prepare(pin=self.container))
        connection, sql = self.sql.call_args_list[-2].args
        self.assertEqual(connection, {'container': self.container, 'system_id': '1234'})
        for guard in ('pg_stat_activity', 'pg_prepared_xacts', 'oid = 42', 'd.datallowconn'):
            self.assertIn(guard, sql.split('REVOKE')[0])
            self.assertIn(guard, sql.split('END LOOP;')[1])
        self.assertIn('REVOKE CONNECT ON DATABASE "study" FROM PUBLIC', sql)
        self.assertIn('NOT rolsuper', sql)
        self.assertIn('FROM %I', sql)
        self.assertNotIn('pg_terminate_backend', sql)

    def test_active_orphan_or_missing_lock_stops_before_sql(self):
        self.docker.return_value.stdout += 'extra|restarting|db-backup\n'
        with self.assertRaisesRegex(ValueError, 'Only the verified'):
            self.prepare()
        target.holds_operation_lock.return_value = False
        with self.assertRaisesRegex(ValueError, 'lock'):
            self.prepare()
        self.sql.assert_not_called()

    def test_wrong_pins_or_busy_database_never_revoke(self):
        for row in ('', '43|t|f', '42|f|t', '42|t|f\n42|t|f'):
            self.sql.return_value = row
            with self.subTest(row=row), self.assertRaises(ValueError):
                self.prepare()
        self.sql.return_value = '42|t|f'
        for field, changed in [('recorded', '777'), ('keyring_identity', 'c' * 64),
                               ('volume_identity', '777'), ('postgres_sql', 'v17-converted')]:
            with self.subTest(field=field), patch.object(source.db, field, return_value=changed), self.assertRaises(ValueError):
                self.prepare()
        with self.assertRaises(ValueError):
            self.prepare(pin='f' * 64)
        self.assertTrue(all('REVOKE' not in call.args[1] for call in self.sql.call_args_list))

    def test_retry_preserves_seal_marker_and_ordinary_revocation(self):
        self.sql.return_value = '42|f|t'
        self.assertTrue(self.prepare(allow_sealed=True))
        source.db.postgres_sql.assert_not_called()
        source.db.verify_provider.assert_not_called()
        self.assertIn('d.xmin = s.xmin', self.sql.call_args.args[1])
        self.sql.return_value = '42|t|t'
        self.assertFalse(self.prepare())
        self.assertFalse(self.prepare(allow_sealed=True))
        for row in ('42|f|f', '42|t|f'):
            self.sql.return_value = row
            with self.assertRaisesRegex(ValueError, 'reopened'):
                self.prepare(allow_sealed=True)
        self.assertTrue(all('REVOKE' not in call.args[1] for call in self.sql.call_args_list))

    def test_recheck_after_commit(self):
        self.sql.side_effect = ['42|t|f', '', '']
        with self.assertRaisesRegex(ValueError, 'after revocation'):
            self.prepare()


if __name__ == '__main__':
    unittest.main()

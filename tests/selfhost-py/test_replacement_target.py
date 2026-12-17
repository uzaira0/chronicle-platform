"""Replacement bootstrap and interruption checks without running Docker."""
import json
import os
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'selfhost'))

from chronicle_ops import replacement_target as rt

CONTAINER = 'a' * 64
TARGET = dict(container=CONTAINER, bootstrap_oid='100', system_id='123', keyring_sha256='b' * 64)
PENDING = f"starting-{CONTAINER} {'c' * 64} data {CONTAINER[:12]} 123"
READY = PENDING + ' keyring-' + TARGET['keyring_sha256']


class ReplacementTargetTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.state = Path.cwd()
        stack.enter_context(patch.dict(os.environ, CHRONICLE_OPS_STATE=str(self.state), CHRONICLE_OPS_PROJECT='test'))
        for name in ('run', 'compose', 'holds_operation_lock'):
            stack.enter_context(patch.object(rt, name))
        for name in ('fresh_restic_supported', 'require_fresh_registration'):
            stack.enter_context(patch.object(rt.backup_setup, name))
        for name in ('recorded', 'restore_reservation', 'restore_fence', 'require_installed_storage',
                     'restore_preflight', 'config_json', 'restore_target', 'record_init_keyring',
                     'postgres_sql', 'postgres_container', 'volume_identity', 'verify_container', 'paired_keyring',
                     'bind_running', 'verify_provider'):
            stack.enter_context(patch.object(rt.db, name))
        rt.run.return_value.stdout = CONTAINER + '|running|postgres'
        rt.db.postgres_container.return_value = CONTAINER
        rt.db.restore_fence.return_value = None
        rt.db.recorded.return_value = rt.db.volume_identity.return_value = rt.db.restore_target.return_value = '123'
        rt.db.restore_reservation.return_value = None
        rt.db.verify_container.return_value = 'running'
        rt.db.config_json.return_value = {'services': {name: {'environment': {'POSTGRES_DB': 'chronicle'}}
                                                      for name in ('postgres', 'db-backup')}}
        rt.db.config_json.return_value['services']['db-init'] = {'environment': {
            'POSTGRES_DB': 'chronicle', 'CHRONICLE_BACKUP_ENGINE': 'restic', 'ENABLE_ENCRYPTION': 'true'}}
        rt.db.postgres_sql.return_value = '100'
        rt.db.restore_preflight.return_value = (None, True)

    def test_isolation_rejects_missing_changed_or_competing_containers(self):
        for rows in ('', 'wrong|running|postgres', CONTAINER + '|running|postgres\nother|paused|backend',
                     CONTAINER + '|running|postgres\nother|running|db-backup'):
            rt.run.return_value.stdout = rows
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                rt.require_isolated('test', CONTAINER)
        rt.run.return_value.stdout = CONTAINER + '|running|postgres\nother|exited|backend'
        rt.require_isolated('test', CONTAINER)

    def test_requires_lock_and_rejects_initialized_storage_even_on_retry(self):
        rt.holds_operation_lock.return_value = False
        with self.assertRaisesRegex(ValueError, 'lock'):
            rt.prepare_target(self.state)
        rt.holds_operation_lock.return_value = True
        for retry in (True, False):
            with self.assertRaises(ValueError):
                rt.prepare_target(self.state, resume=retry)
        rt.db.recorded.return_value = rt.db.FRESH
        rt.db.restore_preflight.return_value = ('123', False)
        with self.assertRaises(ValueError):
            rt.prepare_target(self.state)
        rt.compose.assert_not_called()
        rt.db.restore_target.assert_not_called()

    def test_unencrypted_or_misdirected_initialization_is_refused(self):
        rt.db.recorded.return_value = rt.db.FRESH
        env = rt.db.config_json.return_value['services']['db-init']['environment']
        for key in env:
            with self.subTest(key=key), patch.dict(env, {key: 'wrong'}), self.assertRaises(ValueError):
                rt.prepare_target(self.state)
        rt.compose.assert_not_called()
        rt.db.restore_target.assert_not_called()

    def test_registration_failure_blocks_cluster_creation(self):
        rt.db.recorded.return_value = rt.db.FRESH
        rt.backup_setup.require_fresh_registration.side_effect = ValueError('not enrolled')
        with self.assertRaisesRegex(ValueError, 'not enrolled'):
            rt.prepare_target(self.state)
        rt.db.restore_target.assert_not_called()

    def test_only_bootstrap_jobs_and_deferred_identity_publication(self):
        rt.db.recorded.return_value = rt.db.FRESH
        rt.db.restore_reservation.side_effect = [None, PENDING, READY]
        self.assertEqual(rt.prepare_target(self.state), TARGET)
        self.assertEqual([c.args for c in rt.compose.call_args_list], [
            ('run', '--rm', '--no-deps', 'secrets-init'),
            ('run', '--rm', '--no-deps', '-e', 'CHRONICLE_RESTORE_TARGET=123', 'db-init')])
        rt.db.record_init_keyring.assert_called_once_with(self.state, '123', CONTAINER)
        rt.db.bind_running.assert_not_called()
        self.assertIn('CREATE ROLE chronicle_maintenance NOLOGIN', rt.db.postgres_sql.call_args.args[1])

    def test_existing_schema_blocks_db_init(self):
        rt.db.recorded.return_value = rt.db.FRESH
        rt.db.restore_reservation.return_value = PENDING
        rt.db.postgres_sql.return_value = ''
        with self.assertRaisesRegex(ValueError, 'empty'):
            rt.prepare_target(self.state, resume=True)
        self.assertEqual([c.args[-1] for c in rt.compose.call_args_list], ['secrets-init'])
        self.assertIn('pg_class', rt.db.postgres_sql.call_args.args[1])

    def test_resume_does_not_repeat_db_init_and_rejects_changed_pins(self):
        rt.db.recorded.return_value = rt.db.FRESH
        rt.db.restore_reservation.return_value = READY
        self.assertEqual(rt.prepare_target(self.state, resume=True), TARGET)
        self.assertEqual([c.args[-1] for c in rt.compose.call_args_list], ['secrets-init'])
        for key, value in (('container', 'd'*64), ('keyring_sha256', 'd'*64),
                           ('bootstrap_oid', '200'), ('system_id', '321')):
            with self.subTest(key=key), self.assertRaises(ValueError):
                rt.confirm_target(self.state, dict(TARGET, **{key: value}))
        rt.db.bind_running.assert_not_called()
        rt.confirm_target(self.state, TARGET)
        rt.db.recorded.return_value = '123'
        rt.confirm_target(self.state, TARGET)
        rt.db.restore_reservation.return_value = None
        rt.confirm_target(self.state, TARGET)
        self.assertEqual(rt.db.bind_running.call_count, 3)

    @patch.object(rt, 'maintenance')
    def test_preserve_and_resume_both_rename_boundaries(self, sql):
        for status in ('chronicle|t', 'chronicle|f'):
            sql.side_effect = [status, '', 'absent']
            rt.preserve_bootstrap(self.state, TARGET)
            rename = sql.call_args_list[-2].args[1]
            self.assertIn('IS DISTINCT FROM 100::oid', rename)
            self.assertIn('ALLOW_CONNECTIONS false', rename)
            self.assertIn('RENAME TO "chronicle_bootstrap_100"', rename)
            self.assertNotIn('DROP', rename)
        sql.reset_mock()
        sql.side_effect = ['chronicle_bootstrap_100|f']
        rt.preserve_bootstrap(self.state, TARGET)
        sql.assert_called_once()
        sql.side_effect = ['']
        with self.assertRaises(ValueError):
            rt.preserve_bootstrap(self.state, TARGET)

    @patch.object(rt, 'maintenance')
    def test_absent_and_restored_database(self, sql):
        sql.side_effect = ['absent', '200', '', '100']
        self.assertIsNone(rt.verify_target(self.state, TARGET))
        rt.db.verify_provider.assert_not_called()
        self.assertEqual(rt.verify_target(self.state, TARGET), '200')
        rt.db.verify_provider.assert_called_once()
        for _ in range(2):
            with self.assertRaises(ValueError):
                rt.verify_target(self.state, TARGET)

    @patch.object(rt.db, 'read_identity')
    @patch.object(rt, 'maintenance')
    def test_only_journaled_recovery_scratch_can_resume(self, sql, read):
        scratch = 'chronicle_restore_selfcheck_' + '1' * 24
        sql.return_value = scratch + '|200'
        read.return_value = json.dumps(dict(request={'target': '123'}, scratch=scratch, oid=200))
        self.assertIsNone(rt.verify_target(self.state, TARGET))
        for value in (scratch + '|201', 'other|200'):
            sql.return_value = value
            with self.assertRaises(ValueError):
                rt.verify_target(self.state, TARGET)

    def test_maintenance_uses_guarded_postgres_connection(self):
        rt.maintenance(TARGET, 'SELECT 42;')
        args, kwargs = rt.run.call_args
        self.assertIn('-d postgres', args[0][-1])
        self.assertLess(kwargs['input'].index("IS DISTINCT FROM '123'"), kwargs['input'].index('SELECT 42;'))

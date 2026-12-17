"""Partition doctor and repair against synthetic catalog replies."""
from contextlib import ExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from chronicle_ops import common, database_identity, partitions, release


def catalog(*studies, **health):
    return json.dumps(dict(studies=studies, xid_age=0, invalid_indexes=0, wal_bytes=0,
                           wal_encrypted=True, wal_compression='zstd', clock_behind=False) | health)


def study(key, weeks, missing=0, **other):
    return dict(key=key, weeks=weeks, missing=missing, future=0, unsafe=0) | other


class PartitionTests(unittest.TestCase):
    def run_job(self, *results, repair=False):
        with patch.object(partitions, 'postgres_sql', side_effect=results) as query:
            report = partitions.maintain('fixture', repair=repair)
        self.assertEqual(query.call_count, len(results))
        return report

    def test_cap_and_partial_room(self):
        report = self.run_job(catalog(study(1, 415), study(2, 416), study(3, 519, 2),
                                      study(4, 520), study(5, 521)))
        self.assertEqual(report['backlog'], 2)
        self.assertEqual(report['alarms'], ['near_cap:2', 'cap:3', 'missing:3', 'cap:4', 'cap:5'])

    def test_contended_study_does_not_hide_success_or_block_other_studies(self):
        before = catalog(study(1, 0, 3), study(2, 1, 2), study(3, 520, 1))
        after = catalog(study(1, 0, 3), study(2, 3), study(3, 520, 1))
        report = self.run_job(before, 'busy', 'ok', after, repair=True)
        self.assertEqual(report['repaired'], [2])
        self.assertEqual(report['backlog'], 4)
        self.assertEqual(report['alarms'], ['busy:1', 'missing:1', 'cap:3', 'missing:3'])

    def test_failed_or_unconfirmed_work_never_counts_as_repaired(self):
        before = catalog(study(1, 0, 3), study(2, 2, 1))
        report = self.run_job(before, 'failed', 'ok', before, repair=True)
        self.assertFalse(report['repaired'])
        self.assertEqual(report['alarms'], ['failed:1', 'missing:1', 'missing:2'])

    def test_doctor_reports_a_reversed_or_unreadable_sensor_clock(self):
        from types import SimpleNamespace
        from chronicle_ops import verify

        data = json.dumps(dict(database_bytes=1, wal_bytes=0, max_wal_bytes=1, weekly_storage=True))
        usage = SimpleNamespace(stdout='disk 10 1 9 10% /pgdata\n' + data)
        for result, status, reason in [('t', 0, None), ('f', 0, 'behind'), ('', 1, 'Could not verify')]:
            with patch.object(verify, 'compose', side_effect=[usage, SimpleNamespace(stdout=result, returncode=status)]):
                rows = [r for r in verify.capacity_checks({}, '/unused') if r[0] == 'sensor-clock']
            if reason:
                self.assertEqual(rows[0][1], 'fail')
                self.assertIn(reason, rows[0][2])
            else:
                self.assertFalse(rows)

    def test_resource_and_storage_alarms(self):
        reply = catalog(study(1, 4, future=1, unsafe=1), xid_age=500_000_001,
                        invalid_indexes=1, wal_encrypted=False, wal_compression='off')
        self.assertEqual(self.run_job(reply)['alarms'],
                         ['xid_age', 'invalid_indexes', 'wal_encryption', 'wal_compression',
                          'future:1', 'unsafe:1'])

    def test_malformed_inventory_never_runs_ddl(self):
        for reply in ('', '{}', catalog(study(True, 0, 3)), catalog(study('1; SELECT 1', 0, 3)),
                      catalog(study(1, 1, -1))):
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                self.run_job(reply, repair=True)


class ScheduledPartitionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.state = Path(folder.name).resolve()
        self.marker = self.state / '.chronicle-database/partition-check'
        stack.enter_context(patch.dict(os.environ, CHRONICLE_OPS_STATE=str(self.state)))
        stack.enter_context(patch.object(Path, 'cwd', return_value=self.state))
        (self.state / '.env').write_text('COMPOSE_PROJECT_NAME=fixture\n')
        release.set_current_owner(self.state, self.state)
        database_identity.store_identity(self.state, '123')
        self.lock = common.acquire_operation_lock(self.state, blocking=False)
        self.addCleanup(common.release_operation_lock, self.lock)
        self.clock = stack.enter_context(patch.object(partitions, 'datetime'))
        self.clock.now.return_value = datetime(2026, 12, 13, 3, 10)
        self.container = stack.enter_context(patch.object(database_identity, 'postgres_container', return_value='pg'))
        stack.enter_context(patch.object(database_identity, 'config_json', return_value={}))
        self.verify = stack.enter_context(patch.object(database_identity, 'running_cluster', return_value='123'))
        self.sql = stack.enter_context(patch.object(partitions, 'postgres_sql', return_value='f'))
        self.job = stack.enter_context(patch.object(partitions, 'maintain',
                                     return_value=dict(repaired=[], backlog=0, alarms=[])))

    def test_once_after_due_time_and_again_after_change_of_identity(self):
        self.clock.now.return_value = datetime(2026, 12, 13, 3, 9)
        self.assertEqual(partitions.scheduled(), 0)
        self.container.assert_not_called()
        self.clock.now.return_value = datetime(2026, 12, 13, 3, 15)
        for _ in range(2):
            self.assertEqual(partitions.scheduled(), 0)
        self.verify.assert_called_once_with(self.state, {}, pin='pg')
        self.job.assert_called_once_with('pg', repair=True)
        self.assertEqual(self.marker.read_text(), '123 2026-12-13\n')
        database_identity.store_identity(self.state, '124')
        self.verify.return_value = '124'
        self.assertEqual(partitions.scheduled(), 0)
        self.assertEqual(self.job.call_count, 2)

    def test_lock_stop_and_owner_guards_run_before_sql(self):
        with patch.dict(os.environ, {common.LOCK_FD_ENV: ''}), self.assertRaisesRegex(ValueError, 'lock'):
            partitions.scheduled()
        stopped = self.state / '.chronicle-stopped'
        stopped.touch()
        self.assertEqual(partitions.scheduled(), 0)
        stopped.unlink()
        release.set_current_owner(self.state / 'other', self.state)
        with self.assertRaisesRegex(ValueError, 'active installation'):
            partitions.scheduled()
        self.container.assert_not_called()
        self.job.assert_not_called()

    def test_no_writes_on_legacy_unknown_layout_or_wrong_cluster(self):
        self.sql.return_value = 't'
        self.assertEqual(partitions.scheduled(), 0)
        self.sql.return_value = ''
        with self.assertRaisesRegex(ValueError, 'layout'):
            partitions.scheduled()
        self.sql.return_value = 'f'
        self.verify.side_effect = ValueError('wrong container')
        with self.assertRaisesRegex(ValueError, 'wrong container'):
            partitions.scheduled()
        self.job.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_interrupted_or_busy_job_retries_without_recording_success(self):
        self.job.side_effect = [ValueError('timed out'), dict(repaired=[], backlog=1, alarms=['busy:1']),
                                dict(repaired=[1], backlog=0, alarms=['near_cap:1'])]
        with self.assertRaisesRegex(ValueError, 'timed out'):
            partitions.scheduled()
        self.assertEqual(partitions.scheduled(), 1)
        self.assertFalse(self.marker.exists())
        self.assertEqual(partitions.scheduled(), 0)
        self.assertTrue(self.marker.exists())

    def test_budget_expiry_cannot_commit_daily_success(self):
        with patch('chronicle_ops.startup.time.monotonic', side_effect=[0, 1, 241]), \
                self.assertRaisesRegex(ValueError, 'timed out'):
            partitions.scheduled()
        self.assertFalse(self.marker.exists())

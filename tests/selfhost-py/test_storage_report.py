"""Storage reserve decisions are identical for host and daemon measurements."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from chronicle_ops import common


class StorageReportTests(unittest.TestCase):
    def test_stopped_cluster_measures_the_configured_volume_across_upgrade_rollback_and_move(self):
        old, new = 'demo_postgres_data', 'demo_postgres_data_19'
        moved = new + '_' + 'a' * 32
        for active in (old, new, moved):
            config = {'services': {'postgres': {'volumes': [
                {'type': 'volume', 'source': 'postgres_data', 'target': '/data/db'}]}},
                'volumes': {'postgres_data': {'name': active}}}
            volume = {'Mountpoint': '/docker/' + active}
            if active == moved:
                volume['Options'] = {'device': '/data/chronicle/postgres'}
            with self.subTest(active=active), patch.dict(common.os.environ, COMPOSE_FILE='docker-compose.yml'), \
                    patch.object(common, 'run', side_effect=[
                        SimpleNamespace(stdout=''), SimpleNamespace(stdout=f'{old} {new} {moved}'),
                        SimpleNamespace(stdout=json.dumps(config)), SimpleNamespace(stdout=json.dumps([volume]))
                    ]) as command:
                self.assertEqual(str(common.database_volume_path('demo')),
                                 '/data/chronicle/postgres' if active == moved else '/docker/' + active)
                self.assertEqual(command.call_args.args[0], ['docker', 'volume', 'inspect', active])

    def test_stopped_cluster_refuses_a_retained_volume_when_the_active_one_is_missing(self):
        config = {'services': {'postgres': {'volumes': [
            {'type': 'volume', 'source': 'postgres_data', 'target': '/data/db'}]}},
            'volumes': {'postgres_data': {'name': 'demo_postgres_data_19'}}}
        with patch.dict(common.os.environ, COMPOSE_FILE='docker-compose.yml'), \
                patch.object(common, 'run', side_effect=[SimpleNamespace(stdout=''),
                    SimpleNamespace(stdout='demo_postgres_data'), SimpleNamespace(stdout=json.dumps(config))]):
            self.assertRaisesRegex(ValueError, 'demo_postgres_data_19 is missing', common.database_volume_path, 'demo')

    def test_stopped_cluster_does_not_guess_without_compose_context(self):
        with patch.dict(common.os.environ, clear=True), patch.object(common.Path, 'is_file', return_value=False), \
                patch.object(common, 'run', side_effect=[SimpleNamespace(stdout=''),
                    SimpleNamespace(stdout='demo_postgres_data demo_postgres_data_19')]):
            self.assertRaisesRegex(ValueError, 'Multiple PostgreSQL volumes', common.database_volume_path, 'demo')

    def test_local_and_daemon_inode_and_byte_boundaries_agree(self):
        cases = (
            dict(total=0, available=0, free_gib=6, enough=True),
            dict(total=100_000, available=0, free_gib=6, enough=False),
            dict(total=100_000, available=9_999, free_gib=6, enough=False),
            dict(total=100_000, available=10_000, free_gib=6, enough=True),
            dict(total=0, available=0, free_gib=4, enough=False),
            dict(total=0, available=0, free_gib=5, enough=True),
        )
        for case in cases:
            disk = SimpleNamespace(f_bavail=case['free_gib'], f_frsize=common.GIB,
                                   f_files=case['total'], f_favail=case['available'])
            measured = SimpleNamespace(stdout=(
                'Filesystem 1024-blocks Used Available Capacity Mounted\n'
                f"disk 20000000 0 {case['free_gib'] * common.GIB // 1024} 0% /storage\n"
                'Filesystem Inodes IUsed IFree IUse% Mounted\n'
                f"disk {case['total']} 0 {case['available']} 0% /storage\n"))
            for remote in (False, True):
                with self.subTest(case=case, remote=remote), \
                     patch.object(common, 'database_volume_path', return_value=None), \
                     patch.object(common, 'run', side_effect=[SimpleNamespace(stdout='/docker'), measured]), \
                     patch.object(common.os, 'statvfs', side_effect=[disk, FileNotFoundError() if remote else disk]), \
                     patch.dict(common.os.environ, POSTGRES_IMAGE='fixture-image'):
                    rows = common.storage_report('/state', 'fixture')
                    self.assertEqual(case['enough'], rows[1][1])

    def test_daemon_measurement_fetches_a_missing_image(self):
        # A first `up` measures storage before Compose has pulled any image.
        disk = SimpleNamespace(f_bavail=6, f_frsize=common.GIB, f_files=0, f_favail=0)
        measured = SimpleNamespace(stdout='h\nd 1 0 7000000 0% /s\nh\nd 0 0 0 0% /s\n')
        with patch.object(common, 'database_volume_path', return_value=None), \
             patch.object(common, 'run', side_effect=[SimpleNamespace(stdout='/docker'), measured]) as run, \
             patch.object(common.os, 'statvfs', side_effect=[disk, FileNotFoundError()]), \
             patch.dict(common.os.environ, POSTGRES_IMAGE='fixture-image'):
            common.storage_report('/state', 'fixture')
        args, kwargs = run.call_args
        self.assertEqual('missing', args[0][args[0].index('--pull') + 1])
        self.assertEqual(common.transfer_timeout(), kwargs['timeout'])

    def test_malformed_daemon_capacity_is_rejected(self):
        disk = SimpleNamespace(f_bavail=6, f_frsize=common.GIB, f_files=100_000, f_favail=10_000)
        for output in ('truncated',
                       'header\ndisk 20000000 0 invalid 0% /storage\nheader\ndisk 100000 0 10000 0% /storage\n',
                       'header\ndisk 20000000 0 10000000 0% /storage\nheader\ndisk invalid 0 10000 0% /storage\n'):
            with self.subTest(output=output), \
                 patch.object(common, 'database_volume_path', return_value=None), \
                 patch.object(common, 'run', side_effect=[SimpleNamespace(stdout='/docker'), SimpleNamespace(stdout=output)]), \
                 patch.object(common.os, 'statvfs', side_effect=[disk, FileNotFoundError()]), \
                 patch.dict(common.os.environ, POSTGRES_IMAGE='fixture-image'), \
                 self.assertRaises((IndexError, ValueError)):
                common.storage_report('/state', 'fixture')

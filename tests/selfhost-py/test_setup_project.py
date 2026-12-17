"""Setup must distinguish another Chronicle installation from an ordinary PostgreSQL stack."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chronicle_ops import database_identity as identity, setup_env


class SetupProjectTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, CHRONICLE_SEPARATE_PROJECT='')
        environment.start()
        self.addCleanup(environment.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name).resolve()
        self.volumes = {}
        self.rows = []
        for mock in (patch.object(identity, 'docker_volumes', return_value=self.volumes.keys()),
                     patch('chronicle_ops.release.compose_projects', return_value=self.rows),
                     patch.object(setup_env, 'run', side_effect=self.inspect, create=True)):
            mock.start()
            self.addCleanup(mock.stop)

    def inspect(self, argv, **kwargs):
        self.assertEqual(argv[:-1], ['docker', 'volume', 'inspect', '--format', '{{json .Labels}}'])
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.volumes[argv[-1]]))

    def volume(self, project, role, suffix=''):
        prefix = 'io.chronicle' if role == identity.KEYRING_VOLUME and suffix == '_19' else 'com.docker.compose'
        self.volumes[f'{project}_{role}{suffix}'] = {prefix + '.project': project, prefix + '.volume': role}

    def check(self, project='chronicle-selfhost', *, rerun=False, explicit=False):
        setup_env.check_setup_project(self.state, project, rerun=rerun, explicit=explicit)

    def test_other_project_needs_intentional_separate_name(self):
        for suffix in ('', '_' + 'a' * 32, '_19', '_19_' + 'a' * 32):
            with self.subTest(suffix=suffix):
                self.volumes.clear()
                self.volume('study_a', 'postgres_tde_keyring', suffix)
                with self.assertRaisesRegex(ValueError, 'study_a.*chronicle up'):
                    self.check()
                with self.assertRaisesRegex(ValueError, 'study_a.*chronicle up'):
                    self.check('study_b', explicit=True)
                with patch.dict(os.environ, CHRONICLE_SEPARATE_PROJECT='study_b'):
                    self.check('study_b', explicit=True)
                    with self.assertRaisesRegex(ValueError, 'study_a'):
                        self.check('study_b')
                with patch.dict(os.environ, CHRONICLE_SEPARATE_PROJECT='study_a'), self.assertRaisesRegex(ValueError, 'study_a'):
                    self.check('study_a', explicit=True)
                self.assertIsNone(identity.recorded(self.state))

    def test_pg19_setup_recognizes_default_and_moved_volumes(self):
        for suffix in ('_19', '_19_' + 'a' * 32):
            with self.subTest(suffix=suffix):
                self.volumes.clear()
                self.volumes['pilot_postgres_data' + suffix] = {}
                with self.assertRaisesRegex(ValueError, 'Volume pilot_postgres_data'):
                    self.check('pilot', explicit=True)
                identity.store_identity(self.state, '123')
                self.volume('pilot', 'postgres_data', suffix)
                self.volume('pilot', 'postgres_tde_keyring', suffix)
                self.check('pilot', rerun=True)
                identity.store_identity(self.state, identity.FRESH)

    def test_data_with_other_chronicle_volumes_but_lost_keyring(self):
        self.volume('survey', 'postgres_data')
        self.volume('survey', 'guard_secrets')
        with self.assertRaisesRegex(ValueError, 'survey'):
            self.check()

    def test_unrelated_postgres_and_unlabelled_volumes_do_not_block(self):
        self.volume('wiki', 'postgres_data')
        self.volumes['other_postgres_tde_keyring'] = {}
        self.rows.append({'Name': 'wiki', 'ConfigFiles': str(self.state / 'wiki/compose.yml')})
        self.check()

    def test_marker_without_volumes_is_still_evidence(self):
        folder = self.state / 'other project'
        folder.mkdir()
        identity.store_identity(folder, '123')
        self.rows.append({'Name': 'pilot', 'ConfigFiles': str(folder / 'docker-compose.yml')})
        with self.assertRaisesRegex(ValueError, 'pilot.*chronicle up'):
            self.check()
        with self.assertRaisesRegex(ValueError, 'pilot.*chronicle up'):
            self.check('second', explicit=True)
        with patch.dict(os.environ, CHRONICLE_SEPARATE_PROJECT='second'):
            self.check('second', explicit=True)
        with self.assertRaisesRegex(ValueError, 'pilot'):
            self.check('pilot', explicit=True)

    @patch.dict(os.environ, CHRONICLE_SEPARATE_PROJECT='second')
    def test_distinct_name_cannot_reuse_a_directory_with_existing_state(self):
        self.rows.append({'Name': 'pilot', 'ConfigFiles': str(self.state / 'docker-compose.yml')})
        self.volume('pilot', 'postgres_tde_keyring')
        with self.assertRaisesRegex(ValueError, 'pilot'):
            self.check('second', explicit=True)
        self.rows.clear()
        self.volumes.clear()
        (self.state / 'chronicle').mkdir()
        (self.state / 'chronicle/cluster-id').write_text('123')
        with self.assertRaisesRegex(ValueError, r'Chronicle state.*chronicle up\b'):
            self.check('second', explicit=True)

    @patch.dict(os.environ, CHRONICLE_SEPARATE_PROJECT='second')
    def test_interrupted_setup_cannot_reassign_a_reserved_key_store(self):
        identity.store_identity(self.state, identity.FRESH)
        reservation = self.state / identity.KEYRING_RESERVATION
        identity.write_text(reservation, 'a' * 32 + '\n')
        with self.assertRaisesRegex(ValueError, r'Chronicle state.*chronicle up\b'):
            self.check('second', explicit=True)
        self.check('pilot', rerun=True)  # interrupted before volume creation
        self.volume('pilot', 'postgres_tde_keyring', '_19')
        self.volumes[identity.default_keyring('pilot')][identity.KEYRING_LABEL] = 'a' * 32
        with self.assertRaisesRegex(ValueError, r'pilot.*chronicle up\b'):
            self.check('second', explicit=True, rerun=True)
        self.check('pilot', rerun=True)
        self.assertEqual(identity.recorded(self.state), identity.FRESH)

    def test_unknown_volume_inventory_never_grants_first_start(self):
        with patch.object(identity, 'docker_volumes', side_effect=subprocess.TimeoutExpired('docker', 15)):
            with self.assertRaisesRegex(ValueError, 'Could not check Docker'):
                self.check('second', explicit=True)
        self.assertIsNone(identity.recorded(self.state))

    def test_valid_rerun_and_interrupted_first_setup(self):
        identity.store_identity(self.state, identity.FRESH)
        self.check()
        self.volume('other', 'postgres_tde_keyring')
        self.check('study', rerun=True)
        identity.store_identity(self.state, '123')
        self.volume('study', 'postgres_data')
        self.volume('study', 'postgres_tde_keyring')
        self.check('study', rerun=True)
        with self.assertRaises(ValueError):
            self.check('different', rerun=True)
        with self.assertRaises(ValueError):
            self.check('different', explicit=True)
        self.assertEqual('123', identity.recorded(self.state))

    def test_unrecognized_identity_or_existing_volume_is_not_a_fresh_install(self):
        self.volumes['chronicle-selfhost_postgres_data'] = {}
        with self.assertRaises(ValueError):
            self.check()
        self.volumes.clear()
        identity.store_identity(self.state, 'unknown')
        with self.assertRaisesRegex(ValueError, 'Invalid database identity'):
            self.check()

    def test_collision_suggestion_requires_a_typed_name_for_explicit_selection(self):
        launcher = Path(__file__).resolve().parents[2] / 'selfhost/chronicle'
        script = '''
source "$1"
say() { :; }
ui_text() { :; }
foreign_project() { if [[ "$1" == taken ]]; then echo other; fi; }
keep_project=
setup_project
echo "$project/$explicit_project"
'''
        for initial, answer, expected in [('taken', '', 'taken-2/no'), ('taken', 'trial', 'trial/yes'),
                                          ('trial', '', 'trial/yes'), ('', '', 'chronicle-selfhost/no')]:
            with self.subTest(initial=initial, answer=answer):
                result = subprocess.run(['bash', '-eu', '-c', script, 'test', launcher],
                                        env=dict(os.environ, COMPOSE_PROJECT_NAME=initial), input=answer + '\n',
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)

    def test_setup_stops_before_publishing_an_identity_or_settings(self):
        source = Path(__file__).resolve().parents[2] / 'selfhost'
        launcher = shutil.copy2(source / 'chronicle', self.state)
        (self.state / 'chronicle_ops').symlink_to(source / 'chronicle_ops')
        docker = self.state / 'docker'
        docker.write_text('''#!/bin/sh
case "$*" in
  'compose ls --all --format json') echo '[]' ;;
  'volume ls -q') echo 'survey_postgres_tde_keyring' ;;
  'volume inspect --format {{json .Labels}} survey_postgres_tde_keyring')
    echo '{"com.docker.compose.project":"survey","com.docker.compose.volume":"postgres_tde_keyring"}' ;;
  *) exit 93 ;;
esac
''')
        docker.chmod(0o700)
        script = '''
source "$1"
setup_existing_settings() { setup_outcome=write; env_snapshot=; keep_project=; setup_state_root=$PWD; }
for phase in setup_mode_and_domain setup_network_policy setup_dashboard_access setup_monitoring \
  setup_backup_retention setup_network_and_credentials setup_ports lock_operation \
  assert_no_incomplete_mutation preflight_architecture; do eval "$phase() { :; }"; done
setup_write_environment() { echo "$project" >.env; exit 0; }
cmd_setup setup
'''
        for project, confirmation in (('', ''), ('second', ''), ('second', 'wrong'), ('second', 'second')):
            environment = dict(os.environ, COMPOSE_PROJECT_NAME=project, CHRONICLE_SEPARATE_PROJECT=confirmation,
                               PATH=str(self.state) + ':' + os.environ['PATH'])
            result = subprocess.run(['bash', '-eu', '-c', script, 'test', launcher], env=environment,
                                    capture_output=True, text=True, timeout=20)
            settings = self.state / '.env'
            if not project or project != confirmation:
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('survey', result.stderr)
                self.assertIn('./chronicle up', result.stderr)
                self.assertFalse(settings.exists())
                self.assertIsNone(identity.recorded(self.state))
            else:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(settings.read_text().strip(), project)
                self.assertEqual(identity.recorded(self.state), identity.FRESH)

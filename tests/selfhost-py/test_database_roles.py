"""Runtime database credentials are independent of the migration owner."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

from chronicle_ops import credentials
from chronicle_ops.envfile import read_env, set_env_values, value
from selfhost_fixture import FIXTURE_POSTGRES_APP_PASSWORD, FIXTURE_POSTGRES_PASSWORD, rotation_fixture
from test_restore_schemas import PgTdeFixture


ROOT = Path(__file__).resolve().parents[2]
SECRETS_REFRESH = ('compose-up:up --no-deps --force-recreate --renew-anon-volumes '
                   '--exit-code-from secrets-init secrets-init')


class DatabasePoolConfigurationTests(unittest.TestCase):
    def test_tde_copy_preserves_the_last_backup_on_mount_or_digest_mismatch(self):
        for fault, failure in (
            ('keyring-mount', 'PostgreSQL and db-init must share a separate keyring volume'),
            ('keyring-digest', 'could not verify the keyring copy before publication'),
            ('keyring-stale', 'keyring backup differs from the live PostgreSQL keyring'),
        ):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                fixture = rotation_fixture(Path(directory))
                fixture.environment['SELFHOST_ROTATION_TEST_IDENTITY_FAULT'] = fault
                backup = Path(fixture.environment['SELFHOST_ROTATION_TEST_KEYRING_BACKUP_FILE'])
                backup.parent.mkdir(parents=True)
                backup.write_bytes(b'previous keyring')
                backup.chmod(0o600)
                result = subprocess.run(['bash', str(fixture.host / 'rotate-secret.sh'), '--yes', 'tde'],
                                        cwd=fixture.host, env=fixture.environment, capture_output=True, text=True,
                                        check=False, timeout=120)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(failure, result.stderr)
                self.assertEqual(backup.read_bytes(), b'previous keyring')
                self.assertFalse((fixture.host / 'operator-receipts/secret-rotations').exists())
                log = Path(fixture.environment['SELFHOST_ROTATION_TEST_ARGS_LOG']).read_text()
                self.assertEqual('mutation-identity:' in log, fault != 'keyring-mount')
                self.assertEqual('pinned-keyring-digest' in log, fault != 'keyring-mount')
                digest = hashlib.sha256(b'fixture-current-live-keyring\n').hexdigest()
                self.assertNotIn(digest, log + result.stdout + result.stderr)

    def test_rotation_stops_an_unresponsive_docker_client(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = rotation_fixture(Path(directory))
            (fixture.commands / 'docker').write_text('#!/bin/sh\nexec sleep 30\n')
            script = fixture.host / 'timeout.sh'
            script.write_text('source ./rotate-secret.sh\nrotation_docker 1 inspect test-container\n')
            result = subprocess.run(['bash', str(script)], cwd=fixture.host, env=fixture.environment,
                                    capture_output=True, text=True, check=False, timeout=10)
            self.assertEqual(124, result.returncode)
            self.assertIn('rotation timeout', result.stderr)

    def test_service_check_distinguishes_docker_failure_from_a_stopped_service(self):
        for fault, expected in (
            ('lookup', 'could not check the postgres service'),
            ('error', 'could not check the backend service'),
            ('timeout', 'rotation timeout'),
            ('inspect', 'could not check the backend service'),
            ('absent', 'backend is not running'),
            ('stopped', 'backend is not running'),
            ('running', 'This command asks a question'),
        ):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                fixture = rotation_fixture(Path(directory))
                docker = fixture.commands / 'docker'
                docker.rename(fixture.commands / 'docker-fixture')
                docker.write_text("""#!/bin/sh
case "$FAULT:$*" in
  'lookup:compose -p fixture ps --all -q postgres'|'error:compose -p fixture ps -q backend'|'inspect:inspect '*fixture-backend)
    echo synthetic-private >&2; echo true; exit 9 ;;
  'timeout:compose -p fixture ps -q backend') echo synthetic-private >&2; exit 124 ;;
  'absent:compose -p fixture ps -q backend') exit 0 ;;
  'stopped:inspect '*fixture-backend) echo false; exit 0 ;;
esac
exec docker-fixture "$@"
""")
                docker.chmod(0o700)
                settings = fixture.host / '.env'
                original = settings.read_bytes()
                result = subprocess.run(['bash', './rotate-secret.sh', 'metrics'], cwd=fixture.host,
                                        env=dict(fixture.environment, FAULT=fault), stdin=subprocess.DEVNULL,
                                        capture_output=True, text=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue('synthetic-private' not in result.stdout + result.stderr)
                self.assertTrue(expected in result.stderr, expected)
                if fault in ('lookup', 'error', 'timeout', 'inspect'):
                    self.assertTrue('docker info' in result.stderr)
                self.assertTrue(settings.read_bytes() == original)
                self.assertFalse((fixture.host / '.chronicle-secret-rotation').exists())
                self.assertFalse((fixture.host / 'operator-receipts/secret-rotations').exists())

    def test_mutation_checks_the_cluster_in_its_own_transaction(self):
        for kind in ('postgres', 'postgres-app', 'tde'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                fixture = rotation_fixture(Path(directory))
                fixture.environment['SELFHOST_ROTATION_TEST_IDENTITY_FAULT'] = 'at-mutation'
                result = subprocess.run(['bash', str(fixture.host / 'rotate-secret.sh'), '--yes', kind],
                                        cwd=fixture.host, env=fixture.environment, capture_output=True, text=True,
                                        check=False, timeout=120)
                log = Path(fixture.environment['SELFHOST_ROTATION_TEST_ARGS_LOG']).read_text()
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue('mutation-identity:456' in log)
                self.assertNotIn('alter-role:', log)
                self.assertNotIn('compose-up:', log)
                self.assertTrue((fixture.host / '.chronicle-secret-rotation/old.env').exists())
                self.assertEqual(Path(fixture.environment['SELFHOST_ROTATION_TEST_TDE_STATE_FILE']).read_text(),
                                 'chronicle_key|chronicle_keyring')

    def test_recovery_checks_existing_mount_and_live_cluster_before_writing(self):
        for fault in ('disk', 'mount', 'replaced', 'after-start', 'at-mutation', ''):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                fixture = rotation_fixture(Path(directory))
                fixture.environment.update(SELFHOST_ROTATION_TEST_STOPPED='true',
                                           SELFHOST_ROTATION_TEST_IDENTITY_FAULT=fault)
                journal = fixture.host / '.chronicle-secret-rotation'
                journal.mkdir(mode=0o700)
                settings = fixture.host / '.env'
                for name, text in (('kind', 'postgres'), ('action', 'rotate'), ('phase', 'env-published'),
                                   ('old.env', settings.read_text())):
                    (journal / name).write_text(text)
                    (journal / name).chmod(0o600)
                generated = Path(fixture.environment['SELFHOST_ROTATION_TEST_GENERATED_FILE']).read_text()
                published = set_env_values(settings.read_text(), {'POSTGRES_PASSWORD': generated}, require_existing=True)
                settings.write_text(published)
                result = subprocess.run(['bash', str(fixture.host / 'rotate-secret.sh'), '--yes', 'recover', '--forward'],
                                        cwd=fixture.host, env=fixture.environment, capture_output=True, text=True,
                                        check=False, timeout=120)
                log = Path(fixture.environment['SELFHOST_ROTATION_TEST_ARGS_LOG']).read_text()
                self.assertEqual(result.returncode == 0, not fault, result.stderr)
                self.assertEqual('start:postgres' in log, fault in ('after-start', 'at-mutation', ''))
                self.assertTrue(settings.read_text() == published)
                self.assertEqual(journal.exists(), bool(fault))
                if fault:
                    self.assertNotRegex(log, r'(?m)^(alter-role|compose-up|compose-run):')
                    if fault == 'at-mutation':
                        self.assertIn('mutation-identity:456', log)
                else:
                    self.assertLess(log.index('start:postgres'), log.index('password-identity:123'))
                    self.assertLess(log.index('password-identity:123'), log.index('alter-role:owner'))
                    # The saved init job rewrites the password before the mounted identity check.
                    mounted = log.index('mounted-identity:123')
                    self.assertEqual([line for line in log[:mounted].splitlines() if line.startswith('compose-up:')],
                                     [SECRETS_REFRESH])
                    self.assertIn('compose-up:up -d --wait', log[mounted:])
                    self.assertNotRegex(log, r'(?m)^compose-up:.*\bpostgres\b')
                for secret in (generated, FIXTURE_POSTGRES_PASSWORD):
                    self.assertTrue(secret not in result.stdout + result.stderr + log)

    def test_wrong_cluster_after_refresh_blocks_dependents_and_compensation(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = rotation_fixture(Path(directory))
            fixture.environment['SELFHOST_ROTATION_TEST_IDENTITY_FAULT'] = 'after-refresh'
            result = subprocess.run(['bash', str(fixture.host / 'rotate-secret.sh'), '--yes', 'postgres'],
                                    cwd=fixture.host, env=fixture.environment, capture_output=True, text=True,
                                    check=False, timeout=120)
            log = Path(fixture.environment['SELFHOST_ROTATION_TEST_ARGS_LOG']).read_text()
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(log.count('alter-role:owner'), 1)
            self.assertEqual([line for line in log.splitlines() if line.startswith('compose-up:')], [SECRETS_REFRESH])
            self.assertLess(log.index(SECRETS_REFRESH), log.index('mounted-identity:456'))
            self.assertTrue((fixture.host / '.chronicle-secret-rotation/old.env').exists())

    def test_setup_generates_and_preserves_a_separate_application_password(self):
        secrets = {secret.name: secret for secret in credentials.SETUP_SECRETS}
        self.assertIn('postgres-app', secrets)
        app = secrets['postgres-app']
        preserved = dict.fromkeys((secret.env_key for secret in secrets.values()), '')
        generated = credentials.setup_credentials({}, preserved)
        self.assertNotEqual(generated.values[app.env_key], generated.values[credentials.POSTGRES.env_key])
        self.assertTrue(generated.values[app.env_key])
        again = credentials.setup_credentials({}, generated.values)
        self.assertEqual(generated.values[app.env_key], again.values[app.env_key])

    def test_shipped_jdbc_templates_keep_owner_credentials_out_of_runtime(self):
        environment = dict(POSTGRES_USER='fixture_owner', POSTGRES_PASSWORD='fixture-owner-password',
                           POSTGRES_APP_PASSWORD='fixture-app-password')
        for template in ('selfhost/config/rhizome.yaml.template',):
            with self.subTest(template=template), patch.dict(os.environ, environment):
                config = yaml.safe_load(os.path.expandvars((ROOT / template).read_text()))
                self.assertEqual({'chronicle'}, set(config['datasources']))
                self.assertNotIn(environment['POSTGRES_PASSWORD'], json.dumps(config))
                self.assertNotIn(environment['POSTGRES_USER'], json.dumps(config))
                runtime = (config['postgres'], config['datasources']['chronicle'])
                for pool in runtime:
                    self.assertEqual(pool['hikari']['username'], 'chronicle_app')
                    self.assertEqual(pool['hikari']['password'], environment['POSTGRES_APP_PASSWORD'])
                    self.assertFalse(pool['initialize-tables'])
                    self.assertFalse(pool['initialize-indices'])
                    self.assertEqual(pool['hikari']['maximumPoolSize'], 20)
                    self.assertEqual(pool['hikari']['minimumIdle'], 5)

    def test_application_password_rotation_commits_or_rolls_back_independently(self):
        for failure in ('success', 'lost-ack', 'startup-failure'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                fixture = rotation_fixture(Path(directory))
                if failure == 'lost-ack':
                    fixture.environment['SELFHOST_ROTATION_TEST_LOSE_ALTER_ACK'] = 'true'
                elif failure == 'startup-failure':
                    fixture.environment['SELFHOST_ROTATION_TEST_FAIL_FIRST_UP_FILE'] = str(Path(directory) / 'fail-up')
                result = subprocess.run(['bash', str(fixture.host / 'rotate-secret.sh'), '--yes', 'postgres-app'],
                                        cwd=fixture.host, env=fixture.environment, capture_output=True, text=True,
                                        check=False, timeout=120)
                self.assertEqual(result.returncode == 0, failure == 'success', result.stdout + result.stderr)
                settings = read_env(fixture.host / '.env')
                expected = 'a' * 64 if failure == 'success' else FIXTURE_POSTGRES_APP_PASSWORD
                self.assertEqual(value(settings, credentials.POSTGRES_APP.env_key), expected)
                self.assertEqual(value(settings, credentials.POSTGRES.env_key), FIXTURE_POSTGRES_PASSWORD)
                self.assertEqual(Path(fixture.environment['SELFHOST_ROTATION_TEST_DB_APP_PASSWORD_FILE']).read_text(), expected)
                self.assertFalse((fixture.host / '.chronicle-secret-rotation').exists())
                for secret in (FIXTURE_POSTGRES_APP_PASSWORD, FIXTURE_POSTGRES_PASSWORD, expected):
                    self.assertNotIn(secret, result.stdout + result.stderr)


class ApplicationDatabaseRoleTests(PgTdeFixture):
    def test_shipped_provisioning_creates_a_restricted_physical_login(self):
        hba = self.sql('SHOW hba_file;')
        self.docker('exec', '--user', '0', self.container, 'sed', '-i',
                    '1i host all chronicle_app 127.0.0.1/32 scram-sha-256', hba)
        self.sql('SELECT pg_reload_conf();')
        self.sql("CREATE ROLE chronicle_app NOLOGIN; "
                 "CREATE TABLE runtime_owner_probe (value text); INSERT INTO runtime_owner_probe VALUES ('private'); "
                 "ALTER TABLE runtime_owner_probe ENABLE ROW LEVEL SECURITY; "
                 "ALTER TABLE runtime_owner_probe FORCE ROW LEVEL SECURITY; "
                 "GRANT SELECT ON runtime_owner_probe TO chronicle_app; "
                 "CREATE POLICY deny_probe ON runtime_owner_probe USING (false);")
        self.docker('exec', '-e', 'POSTGRES_APP_PASSWORD=' + FIXTURE_POSTGRES_APP_PASSWORD, self.container,
                    'psql', '-Xq', '-v', 'ON_ERROR_STOP=1', '-U', self.database_user, '-d', 'chronicle',
                    '-f', '/selfhost/database-app-role.sql')
        self.assertEqual('t', self.sql("SELECT rolcanlogin AND NOT rolsuper AND NOT rolbypassrls "
                                      "AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication "
                                      "AND rolpassword IS NOT NULL FROM pg_authid WHERE rolname = 'chronicle_app';"))
        rows = self.docker('exec', '-e', 'PGPASSWORD=' + FIXTURE_POSTGRES_APP_PASSWORD, self.container,
                           'psql', '-XqAt', '-v', 'ON_ERROR_STOP=1', '-h', '127.0.0.1', '-U', 'chronicle_app',
                           '-d', 'chronicle', '-c', 'SELECT session_user; SELECT count(*) FROM runtime_owner_probe;')
        self.assertEqual('chronicle_app\n0', rows.decode().strip())
        with self.assertRaisesRegex(AssertionError, 'password authentication failed'):
            self.docker('exec', '-e', 'PGPASSWORD=wrong-fixture-password', self.container,
                        'psql', '-XqAt', '-h', '127.0.0.1', '-U', 'chronicle_app', '-d', 'chronicle', '-c', 'SELECT 1;')
        with self.assertRaisesRegex(AssertionError, 'permission denied to set role'):
            self.docker('exec', '-e', 'PGPASSWORD=' + FIXTURE_POSTGRES_APP_PASSWORD, self.container,
                        'psql', '-XqAt', '-v', 'ON_ERROR_STOP=1', '-h', '127.0.0.1', '-U', 'chronicle_app',
                        '-d', 'chronicle', '-c', 'SET ROLE ' + self.database_user)

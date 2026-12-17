"""PG19 restart gates, including the launcher before any restart advice."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chronicle_ops import key_readiness as keys
from chronicle_ops.ui import OperatorError
from selfhost_fixture import copy_selfhost_fixture


class KeyReadinessTests(unittest.TestCase):
    def test_generated_command_requires_exactly_one_preload_with_pg_tde_first(self):
        good = ['postgres', '-c', 'shared_preload_libraries=pg_tde,pg_stat_statements']
        keys.check_command({'command': good})
        for command in (None, ' '.join(good), ['postgres'], good + good[1:],
                        good + ['--shared-preload-libraries=pg_stat_statements'],
                        ['postgres', '-c', 'shared_preload_libraries=pg_tde_other'],
                        ['postgres', '-c', 'shared_preload_libraries=pg_stat_statements,pg_tde']):
            with self.subTest(command=command), self.assertRaises(OperatorError):
                keys.check_command({'command': command})

    def test_void_verification_without_expected_provider_is_not_enough(self):
        for results, label in [(['pg_tde', ''], 'database'), (['pg_tde', 'verified', ''], 'WAL')]:
            with self.subTest(results=results), patch.object(keys, 'run'), \
                 patch.object(keys, 'postgres_sql', side_effect=[*results, 'active_key']):
                with self.assertRaises(OperatorError) as refused:
                    keys.check_keys('fixture')
                self.assertIn(f'Expected {label} generation active_key.', refused.exception.fields['detail'])

    def test_provider_mismatch_with_unavailable_or_unsafe_generation_still_refuses(self):
        for result in (subprocess.TimeoutExpired('psql', 30), 'bad\nname', 'X' * 101):
            with self.subTest(result=result), patch.object(keys, 'run'), \
                 patch.object(keys, 'postgres_sql', side_effect=['pg_tde', '', result]):
                with self.assertRaises(OperatorError) as refused:
                    keys.check_keys('fixture')
                self.assertEqual(refused.exception.fields['detail'],
                                 'Cannot verify the database key against the chronicle_keyring file provider.')

    def test_version_probe_checks_the_stamp_rpm_or_exact_published_binary(self):
        with tempfile.TemporaryDirectory() as folder:
            stamp = Path(folder) / 'version'

            def probe(major, digest='', rpm=''):
                def docker(args, **kwargs):
                    # Run the actual probe with an isolated stamp and stand-ins for image utilities.
                    shell, script, name, version = args[-4:]
                    script = script.replace('/usr/share/chronicle-pg-tde-version', str(stamp))
                    return subprocess.run(['/bin/sh', shell, """
                        rpm() { [ -n "$RPM" ] && printf '%s' "$RPM"; }
                        sha256sum() { echo "$DIGEST  $1"; }
                    """ + script, name, version], env={**os.environ, 'RPM': rpm, 'DIGEST': digest},
                        capture_output=True, text=True, check=True, timeout=5)

                with patch.object(keys, 'run', side_effect=docker):
                    return keys.package_version('fixture', major, image=major == 19)

            for digest in ('0cf305aa0c6309423cda852b080a9a704f9074a7039237093c6c6c6746fb9634',
                           'ab4d7caf1bd896d2bc025cbf75e782d651bfa6d144969dd34b4cdf7c19015dd5'):
                self.assertEqual(probe(18, digest), '0:2.2.2-9.4.el9')
            with self.assertRaises(ValueError):
                probe(18, '0' * 64)
            with self.assertRaises(subprocess.CalledProcessError):
                probe(19, digest)
            self.assertEqual(probe(18, rpm='0:2.2.1-2.el9'), '0:2.2.1-2.el9')
            self.assertEqual(probe(19, rpm='0:2.3.0-5.3.el9'), '0:2.3.0-5.3.el9')
            stamp.write_text('0:2.3.0-5.3.el9\n')
            self.assertEqual(probe(19), '0:2.3.0-5.3.el9')
            stamp.write_text('2.3')
            with self.assertRaises(ValueError):
                probe(19, rpm='0:2.3.0-5.3.el9')

    def test_version_gate_tracks_the_running_cluster_and_allows_rpm_rebuilds(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            (state / '.chronicle-database').mkdir(mode=0o700)
            current = '0:2.10.0-2.el9'
            rebuilt = '0:2.10.0-1.1.el9'
            older = '0:2.9.0-5.el9'
            newer = '0:2.10.1-1.el9'

            def attempt(running, candidate, old=19, new=19):
                with patch.object(keys, 'package_version', side_effect=[running, candidate]):
                    keys.check_versions(state, '1234', 'container', 'image', old, new)

            attempt(current, rebuilt)
            with self.assertRaisesRegex(ValueError, 'Cannot downgrade'):
                attempt(current, older)
            with self.assertRaisesRegex(ValueError, 'Cannot downgrade'):
                attempt(older, older)  # A running image older than the recorded version.
            with self.assertRaisesRegex(ValueError, 'shared volumes'):
                attempt(current, newer)
            attempt(current, newer, old=18)
            self.assertEqual(current, (state / '.chronicle-database/pg-tde-1234').read_text().strip())
            for invalid in ('', '2.3.0', '0:2.4.0-rc1.el9', '0:2.3.0-2.el9\n0:2.4.0-1.el9'):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'package version'):
                    attempt(current, invalid)

    def test_doctor_reports_file_problem_before_any_restart_advice(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            copy_selfhost_fixture(root)
            settings = root / '.env'
            settings.write_text('COMPOSE_FILE=docker-compose.yml\n')
            settings.chmod(0o600)
            docker = root / 'docker'
            docker.write_text("""#!/bin/sh
case "$*" in
  *"ps -q postgres") echo fixture ;;
  "exec -i fixture "*) grep -q 'SHOW server_version_num' && echo 190001 ;;
  "exec -u 26 fixture "*) exec /bin/bash -euc "$7" check-key-file "$PWD/${FILE_NAME:-empty}" ;;
  *) exit 91 ;;
esac
""")
            docker.chmod(0o700)
            (root / "empty").touch()
            result = subprocess.run(['bash', 'chronicle', 'doctor', '--json'], check=False, cwd=root, text=True,
                                    env={**os.environ, 'PATH': f'{root}:{os.environ["PATH"]}'},
                                    capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 1, result.stderr)
            checks = json.loads(result.stdout)
            self.assertEqual(checks['overall'], 'fail')
            [problem] = checks['checks']
            self.assertEqual(problem['check'], 'encryption-keys')
            self.assertIn('uid 26', problem['likelyCause'])
            self.assertIn('before any restart', problem['recoveryCommand'])
            self.assertIn('./chronicle keys restore-from-backup', problem['recoveryCommand'])
            for name, badge in [('empty', 'ACTION NEEDED'), ('missing', 'ALARM')]:
                with self.subTest(file_name=name):
                    output = subprocess.run(['bash', 'chronicle', 'doctor'], cwd=root, text=True, capture_output=True,
                                            env={**os.environ, 'PATH': f'{root}:{os.environ["PATH"]}',
                                                 'FILE_NAME': name, 'LC_ALL': 'C', 'NO_COLOR': '1'}, timeout=20)
                    self.assertEqual(output.returncode, 1, output.stderr)
                    self.assertIn(badge, output.stdout)
                    self.assertNotIn('\x1f', output.stdout)

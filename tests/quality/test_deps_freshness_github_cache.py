#!/usr/bin/env python3
"""scripts/deps-freshness.sh --fetch-github: the dependency gate's sandbox has no gh login, so the runner
fetches the GitHub release lookups with this checkout's script and the sandbox reads them from a directory.

Every GitHub lookup the report makes must come from that directory (gh is never called), and the fetch
must cover every lookup the report makes."""
from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/deps-freshness.sh'

# A stand-in gh: `gh api PATH` answers like the GitHub API and logs PATH; FlywayDB has no releases.
FAKE_GH = '''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ['GH_LOG'], 'a') as log:
    log.write(' '.join(args) + '\\n')
if os.environ.get('GH_FORBIDDEN'):
    sys.exit(99)
path = args[1]
if path.endswith('/releases/latest'):
    if 'flyway/flyway' in path:
        print('{"message": "Not Found"}'); sys.exit(1)
    tag = 'jdk-25.0.9+10' if 'temurin25' in path else 'v77.1.0'
    print(json.dumps({'tag_name': tag}))
elif '/tags' in path:
    names = ['v3.15.2', 'v3.14.9'] if 'cpython' in path else ['v77.0.1', 'v76.9.9']
    print(json.dumps([{'name': name} for name in names]))
else:
    sys.exit(2)
'''
FAKE_CURL = '#!/bin/sh\nexit 7\n'


class GithubCacheTests(unittest.TestCase):
    def run_script(self, bin_dir: Path, *args: str, script: Path = SCRIPT, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(['bash', str(script), *args], capture_output=True, text=True, timeout=120, check=False,
                              env=dict(os.environ, PATH=f'{bin_dir}{os.pathsep}{os.environ["PATH"]}', **env))

    def test_the_report_reads_every_github_lookup_from_the_fetched_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            bin_dir = base / 'bin'
            bin_dir.mkdir()
            for name, text in (('gh', FAKE_GH), ('curl', FAKE_CURL)):
                (bin_dir / name).write_text(text)
                (bin_dir / name).chmod(0o755)
            cache = base / 'github-api'
            cache.mkdir()
            fetched_log = base / 'fetch.log'
            fetch = self.run_script(bin_dir, '--fetch-github', str(cache), GH_LOG=str(fetched_log))
            self.assertEqual(0, fetch.returncode, fetch.stderr)
            fetched = {line.split()[1] for line in fetched_log.read_text().splitlines()}
            self.assertTrue(any(name.endswith('.json') for name in os.listdir(cache)))

            report_log = base / 'report.log'
            report = self.run_script(bin_dir, '--json', GH_LOG=str(report_log), GH_FORBIDDEN='1',
                                     CHRONICLE_GITHUB_API_CACHE=str(cache))
            self.assertFalse(report_log.exists(), 'the report called gh although the lookups were fetched')
            rows = {row['name']: row for row in json.JSONDecoder().raw_decode(report.stdout)[0]}
            self.assertEqual('v77.1.0', rows['kotlin']['latest'])
            self.assertEqual('v77.0.1', rows['flyway']['latest'])  # no release: the newest matching tag
            self.assertEqual('25', rows['jdk']['latest'])
            self.assertEqual('v77.1.0', rows['victoria-logs']['latest'])
            self.assertEqual('v3.15.2', rows['python']['latest'])

            # Without the directory the report asks gh for exactly what --fetch-github fetched.
            direct_log = base / 'direct.log'
            self.run_script(bin_dir, '--json', GH_LOG=str(direct_log))
            asked = {line.split()[1] for line in direct_log.read_text().splitlines()}
            self.assertLessEqual(asked, fetched)

    def test_a_missing_lookup_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            bin_dir = base / 'bin'
            bin_dir.mkdir()
            for name, text in (('gh', FAKE_GH), ('curl', FAKE_CURL)):
                (bin_dir / name).write_text(text)
                (bin_dir / name).chmod(0o755)
            empty = base / 'empty'
            empty.mkdir()
            report = self.run_script(bin_dir, '--json', GH_LOG=str(base / 'log'), GH_FORBIDDEN='1',
                                     CHRONICLE_GITHUB_API_CACHE=str(empty))
            self.assertNotEqual(0, report.returncode)
            rows = {row['name']: row for row in json.JSONDecoder().raw_decode(report.stdout)[0]}
            self.assertEqual('unknown', rows['kotlin']['status'])

    def test_an_expired_override_is_reported_in_json_and_fails_the_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for folder in ('bin', 'scripts', 'config', 'selfhost', 'chronicle', 'chronicle-web', 'gradles'):
                (root / folder).mkdir()
            for name in (SCRIPT.name, 'check-dependency-overrides.py', 'os_packages.py',
                         'database_image_lag.py', 'web_dependency_age.py'):
                shutil.copyfile(SCRIPT.parent / name, root / 'scripts' / name)
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            (root / 'chronicle-web/package.json').write_text('{}')
            (root / 'chronicle/build.gradle').write_text("classpath 'com.android.tools.build:gradle:1.0.0'\n")
            (root / 'gradles/chronicle.gradle').write_text("ext.spring_framework_version='1.0.0'\next.hazelcast_version='1.0.0'\n")
            fork = 'a' * 40
            (root / 'selfhost/Dockerfile.backup').write_text(f'# Commit: {fork}\n')
            for name in ('caddy', 'grafana', 'postgres'):
                (root / f'selfhost/Dockerfile.{name}').write_text('FROM scratch\n')
            (root / 'toolchain-manifest.yaml').write_text(json.dumps({
                'jdk': {'build_runtime': '25'}, 'gradle': {'wrapper': '77.1.0', 'android_wrapper': '77.1.0'},
                'kotlin': '77.1.0', 'bun': '77.1.0', 'python': '3.15.2', 'flyway': {'version': '77.0.1'},
                'postgres': {'image': 'percona/percona-distribution-postgresql:1.0.0-1'},
                'keycloak_postgres': {'image': 'postgres:1.0-alpine'},
                'selfhost_images': {name: 'fixture:77.1.0' for name in
                                    ('grafana', 'victoria_metrics', 'victoria_logs', 'fluent_bit', 'cadvisor', 'keycloak')},
                'freshness': {'database_max_lag_days': 7, 'web_max_release_age_days': 365},
            }))
            curl = '''#!/bin/sh
case "$*" in
  *percona/percona-distribution-postgresql*) printf '%s\\n' '{"results":[{"name":"1.0.0-1"}]}' ;;
  *library/postgres*) printf '%s\\n' '{"results":[{"name":"1.0-alpine"}]}' ;;
  *) printf '%s\\n' '<version>1.0.0</version>' ;;
esac
'''
            for name, text in (('gh', FAKE_GH), ('curl', curl)):
                command = root / 'bin' / name
                command.write_text(text)
                command.chmod(0o755)
            today = datetime.datetime.now(datetime.timezone.utc).date()
            for days in (0, 1):
                deadline = (today + datetime.timedelta(days=days)).isoformat()
                (root / 'config/dependency-overrides.json').write_text(json.dumps({'selfhost/backup-image::fork': {
                    'pin': fork, 'reason': 'fixture', 'remove_when': 'fixture retired',
                    'reviewed_on': today.isoformat(), 'review_after': deadline,
                }}))
                with self.subTest(expired=days == 0):
                    report = self.run_script(root / 'bin', '--json', script=root / 'scripts' / SCRIPT.name,
                                             GH_LOG=str(root / 'gh.log'), CHRONICLE_GITHUB_API_CACHE='')
                    self.assertEqual(int(days == 0), report.returncode, report.stderr + report.stdout)
                    rows = {row['name']: row for row in json.loads(report.stdout)}
                    self.assertEqual('current', rows['kotlin']['status'])
                    if days == 0:
                        failure = rows['dependency-overrides']
                        self.assertEqual('failed', failure['status'])
                        self.assertIn(f'selfhost/backup-image::fork: removal review is due ({deadline})', failure['note'])
                    else:
                        self.assertNotIn('dependency-overrides', rows)


if __name__ == '__main__':
    unittest.main()

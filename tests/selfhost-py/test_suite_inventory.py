"""Exercise native suite and setting inventories with alternate identifier spellings."""
import importlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tests/security'))
suites = importlib.import_module('check-suite-inventory')
settings = importlib.import_module('check-setting-readers')


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class SuiteInventoryTests(unittest.TestCase):
    def test_a_quoted_message_spanning_lines_is_one_command(self):
        # tests/security/deploy-migration-failclosed.sh fails with a message that names
        # restore-chronicle.sh on its first line and closes its quote three lines later.
        statement = 'fail "$label: the printed restore command runs restore-chronicle.sh with\n  $received\nnot\n  $expected"\nnext_command'
        self.assertEqual(['fail', '$label: the printed restore command runs restore-chronicle.sh with\n  $received\nnot\n  $expected'],
                         suites.command_words(statement))
        self.assertEqual(['bash', '$ROOT_DIR/scripts/x.sh', 'a b'], suites.command_words('bash "$ROOT_DIR/scripts/x.sh" "a b"\ncat <<EOF\nit\'s\nEOF'))
        with self.assertRaises(ValueError):
            suites.command_words('fail "never closed\nstill open')

    def test_missing_dispatch_or_orphaned_files_fail_independently_of_iterator_names(self):
        for iterator in ('suite', 'candidate', 'script'):
            with self.subTest(iterator=iterator), tempfile.TemporaryDirectory() as directory:
                # check-suite-inventory runs on a resolved ROOT; macOS temp folders sit behind /var -> /private/var.
                root = Path(directory).resolve()
                ci = '''fast_jobs=(browser)
security_jobs=()
containers_jobs=()
all_jobs=(fast load)
job_browser() { bash "$ROOT_DIR/scripts/browser.sh"; }
job_deployed() { CHRONICLE_E2E_SELFHOST=1 bunx playwright test e2e/selfhost-journey.spec.ts; }
job_load() { for ITERATOR in "$ROOT_DIR"/tests/load/*.js; do k6 run "$ITERATOR"; done; }
dispatch_job() { case "$1" in
 browser) job_browser ;;
 deployed) job_deployed ;;
 load) job_load ;;
 esac; }
'''.replace('ITERATOR', iterator)
                ci_path = write(root, 'scripts/local-ci.sh', ci)
                write(root, 'scripts/browser.sh', 'bunx playwright test --project=desktop-chromium\n')
                write(root, 'tests/smoke/selfhost-release-smoke.sh', '"$ROOT_DIR/scripts/local-ci.sh" deployed\n')
                load = write(root, 'tests/load/probe.js', 'import http from "k6/http";\n')
                normal = write(root, 'chronicle-web/e2e/normal.spec.ts', '')
                write(root, 'chronicle-web/e2e/selfhost-journey.spec.ts', '')
                command = write(root, 'commands/bunx', '''#!/usr/bin/env python3
import json,os
name='selfhost-journey.spec.ts' if os.getenv('CHRONICLE_E2E_SELFHOST')=='1' else 'normal.spec.ts'
print(json.dumps({'suites':[{'file':name}]}))
''')
                command.chmod(0o755)
                with patch.dict(os.environ, PATH=str(command.parent) + os.pathsep + os.environ['PATH']):
                    self.assertEqual(set(), suites.coverage(root))
                    security_probe = write(root, 'tests/security/renamed-probe.js', 'import transport from "k6/http";\n')
                    self.assertEqual({security_probe}, suites.coverage(root))
                    load.write_text('export { default } from "../security/renamed-probe.js";\n')
                    self.assertEqual(set(), suites.coverage(root))
                    load.write_text('import http from "k6/http";\n')
                    security_probe.unlink()
                    for extension, source in (('mjs', 'const alias = require("k6\\x2fhttp");'),
                                              ('cjs', 'import("k6/crypto");')):
                        alternate = write(root, 'tests/security/other-probe.' + extension, source)
                        self.assertEqual({alternate}, suites.coverage(root))
                        alternate.unlink()
                    ci_path.write_text(ci.replace('k6 run "$' + iterator + '";', ': # k6 run "$' + iterator + '"\n'))
                    self.assertEqual({load}, suites.coverage(root))
                    ci_path.write_text(ci)
                    orphan = write(root, 'chronicle-web/e2e/alternate.spec.ts', '')
                    self.assertEqual({orphan}, suites.coverage(root))
                    orphan.unlink()
                    ci_path.write_text(ci.replace('all_jobs=(fast load)', 'all_jobs=(fast)'))
                    self.assertEqual({load}, suites.coverage(root))
                    ci_path.write_text(ci.replace('fast_jobs=(browser)', 'fast_jobs=()'))
                    self.assertIn(normal, suites.coverage(root))

    def test_drill_table_owns_dynamic_shell_reachability(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = write(root, 'selfhost-release-smoke.sh', 'drill_alpha() { echo proof; }\n')
            driver = write(root, 'selfhost_smoke.py', "DRILLS = [dict(function='drill_alpha')]\n")
            self.assertEqual([None, 'drill_alpha'], suites.layers.smoke_entry_points(script))
            commands = suites.reachable_commands(script, suites.layers.smoke_entry_points(script), {})
            self.assertEqual(['echo proof'], [node['text'] for node in commands])
            driver.write_text('DRILLS = []\n')
            self.assertEqual([], suites.reachable_commands(script, suites.layers.smoke_entry_points(script), {}))

    def test_unread_setting_detection_includes_property_references_and_safe_navigation(self):
        for field in ('deviceUsageThresholdInSeconds', 'otherThreshold', 'alternate_setting'):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                write(root, 'chronicle-models/src/main/kotlin/Settings.kt',
                      f'data class Settings(val {field}: Int = 1) : StudySetting')
                for relative in ('chronicle-server/src/main', 'chronicle/app/src/main', 'chronicle-web/src/modern'):
                    (root / relative).mkdir(parents=True)
                self.assertEqual([field], [name for _, name in settings.unread_settings(root)])
                source = write(root, 'chronicle-server/src/main/Read.kt', f'val reader = Settings::{field}')
                self.assertEqual([], settings.unread_settings(root))
                source.write_text(f'fun read(settings: Settings?) = settings?.{field}')
                self.assertEqual([], settings.unread_settings(root))


if __name__ == '__main__':
    unittest.main()


class SubmodulePreflightTests(unittest.TestCase):
    """RD-N2: without the chronicle-server and chronicle-api submodules, 41 forward-update and 2
    topology tests failed on missing files. The runner now stops first and says what to run."""

    def test_missing_submodule_inputs_stop_the_run_with_the_command_to_fix_it(self):
        import run_suite
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = run_suite.missing_inputs(root)
            self.assertEqual({'chronicle-server', 'chronicle-api'}, {name for name, _ in missing})
            for name, inputs in run_suite.REQUIRED_SUBMODULE_INPUTS.items():
                for relative in inputs:
                    (root / name / relative).mkdir(parents=True)
            self.assertEqual([], run_suite.missing_inputs(root))
        self.assertEqual([], run_suite.missing_inputs(ROOT))
        self.assertIn('git worktree add', run_suite.preflight_message([('chronicle-server', 'src')]))


class HostProcessIsolationTests(unittest.TestCase):
    def run_probe(self, body):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            commands = root / 'commands'
            ambient_home = root / 'ambient-home'
            ambient_home.mkdir()
            fallback = root / 'unguarded-command'
            for name in ('crontab', 'launchctl', 'systemctl', 'timedatectl', 'logger'):
                command = write(commands, name, '#!/bin/sh\n: > "$UNGUARDED_COMMAND"\n')
                command.chmod(0o700)
            write(root / 'cases', 'test_probe.py',
                  'import os, subprocess, tempfile, unittest\nfrom pathlib import Path\n'
                  'class Probe(unittest.TestCase):\n    def test_probe(self):\n' + body)
            environment = dict(os.environ, PATH=str(commands) + os.pathsep + os.environ['PATH'],
                               HOME=str(ambient_home), TMPDIR=str(root),
                               XDG_CACHE_HOME=str(root / 'ambient-cache'),
                               UNGUARDED_COMMAND=str(fallback), CHRONICLE_RECONCILE_ENABLED='true')
            environment.pop('UV_CACHE_DIR', None)
            result = subprocess.run([sys.executable, str(ROOT / 'tests/selfhost-py/run_suite.py'),
                                     'discover', '-s', str(root / 'cases')],
                                    env=environment, capture_output=True, text=True, timeout=60)
            self.assertFalse(fallback.exists(), 'a test reached an unguarded host command')
            self.assertEqual([], list(ambient_home.iterdir()))
            return result

    def test_refused_host_commands_fail_the_suite_even_if_the_test_ignores_their_status(self):
        result = self.run_probe('''        for command in ('crontab -', 'launchctl load', 'systemctl start',
                        'timedatectl set-ntp', 'logger fixture'):
            subprocess.run(command.split(), input='', text=True, capture_output=True)
''')
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        for name in ('crontab', 'launchctl', 'systemctl', 'timedatectl', 'logger'):
            self.assertIn(name, result.stderr)
        self.assertIn('Unexpected host actions in operator tests', result.stderr)

    def test_the_harness_defaults_to_disabled_and_a_test_can_opt_in_with_its_own_crontab(self):
        result = self.run_probe('''        self.assertEqual(os.environ['CHRONICLE_RECONCILE_ENABLED'], 'false')
        self.assertTrue(Path.home().is_relative_to(Path(os.environ['TMPDIR'])))
        self.assertTrue(Path(os.environ['XDG_CACHE_HOME']).is_relative_to(Path.home()))
        ambient = Path(os.environ['UNGUARDED_COMMAND']).parent
        self.assertEqual(ambient / 'ambient-cache/uv', Path(os.environ['UV_CACHE_DIR']))
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / 'crontab'
            fake.write_text('#!/bin/sh\\nprintf "fixture crontab\\\\n"\\n')
            fake.chmod(0o700)
            os.environ['PATH'] = directory + os.pathsep + os.environ['PATH']
            os.environ['CHRONICLE_RECONCILE_ENABLED'] = 'true'
            self.assertEqual(subprocess.check_output(['crontab', '-l'], text=True), 'fixture crontab\\n')
''')
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

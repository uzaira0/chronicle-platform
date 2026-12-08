"""The scheduled intake refreshes its trusted policy before running Renovate."""

import json
import os
import runpy
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


class IntakeTests(unittest.TestCase):
    def test_renovate_does_not_propose_gate_tools_or_reviewed_npm_overrides(self):
        rules = json.loads((ROOT / 'renovate.json').read_text())['packageRules']
        for dep_type in ('gate_tool', 'overrides'):
            self.assertTrue(any(rule.get('enabled') is False and dep_type in rule.get('matchDepTypes', [])
                                for rule in rules), dep_type)

    def test_renovate_waits_fourteen_days_for_pre_one_minor_updates(self):
        rules = json.loads((ROOT / 'renovate.json').read_text())['packageRules']
        self.assertTrue(any(rule.get('matchCurrentVersion') == '<1.0.0'
                            and rule.get('matchUpdateTypes') == ['minor']
                            and rule.get('minimumReleaseAge') == '14 days' for rule in rules))

    def test_release_subprocesses_reject_hostile_values_before_running_git(self):
        release = runpy.run_path(str(ROOT / 'scripts/dependency-intake-release.py'))
        pin = 'a' * 40
        hostile = '--unexpected-option'
        cases = (
            ('fetch_tip', (ROOT, release['ROOT_URL'], f'refs/heads/rel/2026.12.7 {hostile}')),
            ('fetch_tip', (ROOT, hostile, 'refs/heads/deps/auto')),
            ('reconcile', (ROOT, hostile, pin, pin)),
            ('reconcile', (ROOT, pin, pin, hostile)),
            ('reconcile', (ROOT, pin, pin, pin, {'../chronicle-web': pin})),
            ('gitlink', (ROOT, pin, '../chronicle-web')),
            ('command', (Path('/checkout/../outside'), ['git', 'status'], 'cannot read checkout')),
            ('command', (ROOT, ['git', 'status', 'unsafe\nvalue'], 'cannot read checkout')),
        )
        for name, args in cases:
            with self.subTest(operation=name, args=args), mock.patch.object(subprocess, 'run') as run:
                with self.assertRaisesRegex(SystemExit, 'invalid'):
                    release[name](*args)
                run.assert_not_called()

    def test_release_discovery_rejects_hostile_revisions_and_uses_argv_without_a_shell(self):
        release = runpy.run_path(str(ROOT / 'scripts/dependency-intake-release.py'))
        refs = '--unexpected-option\trefs/heads/rel/2026.12.7\n'
        scan = subprocess.CompletedProcess([], 0, stdout=refs)
        tags = subprocess.CompletedProcess([], 0, stdout='v2026.12.7\n')
        with (mock.patch.object(subprocess, 'run', side_effect=[scan, tags]) as run,
              self.assertRaisesRegex(SystemExit, 'invalid')):
            release['published_heads'](ROOT)
        self.assertEqual(2, run.call_count)
        for call in run.call_args_list:
            self.assertIsInstance(call.args[0], list)
            self.assertIs(call.kwargs['shell'], False)

    def test_prefers_highest_published_branch_and_checks_out_its_tip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return subprocess.check_output(['git', '-C', directory, *args], text=True, stderr=subprocess.PIPE).strip()

            git('init', '-q')
            git('config', 'user.name', 'Intake test')
            git('config', 'user.email', 'intake@example.invalid')
            launcher = root / 'dependency-intake.sh'
            launcher.write_text('before\n')
            policy = root / 'scripts/dependency-intake-release.py'
            policy.parent.mkdir()
            policy.write_text('# scheduled release handling\n')
            git('add', '.')
            git('commit', '-qm', 'before')
            before = git('rev-parse', 'HEAD')
            launcher.write_text('after\n')
            git('commit', '-qam', 'after')
            after = git('rev-parse', 'HEAD')
            git('branch', 'rel/2026.12.9', before)
            git('branch', 'rel/2026.12.10', after)
            git('branch', 'rel/2026.12.11', after)
            git('checkout', '--detach', before)
            release = runpy.run_path(str(ROOT / 'scripts/dependency-intake-release.py'))
            with mock.patch.dict(release['refresh'].__globals__,
                                 ROOT_URL=directory, published_versions=lambda _root: {'2026.12.9', '2026.12.10'}):
                self.assertEqual('rel/2026.12.10', release['refresh'](root))
                self.assertEqual(after, git('rev-parse', 'HEAD'))
                self.assertEqual('after\n', launcher.read_text())
                launcher.write_text('local work\n')
                with self.assertRaisesRegex(SystemExit, 'tracked changes'):
                    release['refresh'](root)
                self.assertEqual('local work\n', launcher.read_text())

            launcher.write_text('after\n')
            git('rm', 'scripts/dependency-intake-release.py')
            git('commit', '-qm', 'release assembled without intake support')
            git('branch', '-f', 'rel/2026.12.11', 'HEAD')
            git('checkout', '--detach', after)
            with mock.patch.dict(release['refresh'].__globals__,
                                 ROOT_URL=directory, published_versions=lambda _root: {'2026.12.10', '2026.12.11'}):
                with self.assertRaisesRegex(SystemExit, 'does not contain the dependency intake launcher'):
                    release['refresh'](root)
                self.assertEqual(after, git('rev-parse', 'HEAD'))

    def test_reconcile_preserves_intake_changes_and_takes_newer_release_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return subprocess.check_output(['git', '-C', directory, *args], text=True, stderr=subprocess.PIPE).strip()

            git('init', '-q')
            git('config', 'user.name', 'Intake test')
            git('config', 'user.email', 'intake@example.invalid')
            (root / 'policy').write_text('november\n')
            (root / 'dependency').write_text('1\n')
            git('add', '.')
            git('commit', '-qm', 'common')
            common = git('rev-parse', 'HEAD')
            (root / 'policy').write_text('december 4\n')
            git('commit', '-qam', 'old release')
            old_release = git('rev-parse', 'HEAD')
            (root / 'dependency').write_text('2\n')
            git('commit', '-qam', 'accepted update')
            intake = git('rev-parse', 'HEAD')
            git('checkout', '--detach', common)
            (root / 'policy').write_text('december 7\n')
            git('commit', '-qam', 'new release on release line')
            new_release = git('rev-parse', 'HEAD')

            release = runpy.run_path(str(ROOT / 'scripts/dependency-intake-release.py'))
            result = release['reconcile'](root, old_release, intake, new_release, {'chronicle-web': common})
            self.assertEqual('2', git('show', f'{result}:dependency'))
            self.assertEqual('december 7', git('show', f'{result}:policy'))
            self.assertEqual(f'160000 commit {common}\tchronicle-web', git('ls-tree', result, 'chronicle-web'))
            self.assertEqual([intake, new_release], git('show', '-s', '--format=%P', result).split())
            self.assertEqual(new_release, git('rev-parse', 'HEAD'))

    def test_starts_with_current_policy_and_stops_on_red_base(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / 'scripts'
            scripts.mkdir()
            shutil.copy(ROOT / 'scripts/dependency-intake.sh', scripts)
            (scripts / 'dependency-intake-release.py').write_text(
                'import os, sys\nfrom pathlib import Path\n'
                'if "--sync" in sys.argv:\n'
                '    if os.environ.get("CHRONICLE_DEPENDENCY_INTAKE_RELEASE") != "rel/2026.12.7":\n'
                '        sys.exit(8)\n'
                '    if "RED_BASE" in os.environ:\n'
                '        print("dependency-gate: base red: detekt, engineering")\n'
                '        sys.exit(1)\n'
                'else:\n'
                '    Path("scripts/renovate-run.sh").write_text("echo refreshed-policy\\n")\n'
                '    print("rel/2026.12.7")\n')
            (scripts / 'renovate-run.sh').write_text('echo stale-policy\n')
            (scripts / 'dependency-gate-runner.py').write_text(
                'import sys\n'
                'if "--check-disk" not in sys.argv:\n'
                '    print("dependency-gate: 0 passed, 0 failed, 0s")\n')
            env = dict(os.environ, CHRONICLE_DEPENDENCY_INTAKE_LOCKED='1', CHRONICLE_RENOVATE_LOG_DIR=directory)
            command = ['bash', str(scripts / 'dependency-intake.sh')]
            result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(0, result.returncode, result.stderr + result.stdout)
            self.assertIn('refreshed-policy\n', result.stdout)
            self.assertIn('end, exit 0', result.stdout)
            red = subprocess.run(command, cwd=root, env=dict(env, RED_BASE='1'), capture_output=True, text=True, check=False)
            self.assertEqual(1, red.returncode, red.stderr + red.stdout)
            self.assertEqual(1, red.stdout.count('base red: detekt, engineering'))
            self.assertNotIn('refreshed-policy', red.stdout)


if __name__ == '__main__':
    unittest.main()

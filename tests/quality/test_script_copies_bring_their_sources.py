"""A test that copies an operator script into a scratch tree also provides every file it sources.

scripts/deploy.sh sources docker/deployment-state.sh and docker/backup-format.sh, and
docker/restore-chronicle.sh and docker/backup-chronicle.sh source their siblings, each by a path
relative to its own location. A copy without them stops at the `source` line with "No such file
or directory", whatever the test meant to check. Seen 2026-12-07:
tests/selfhost-py/test_secret_generation.py copied deploy.sh alone, and
test_root_deploy_uses_the_same_retired_mobile_policy failed in the release's selfhost-python
stage once deploy.sh began sourcing deployment-state.sh.

The sourced files are read from the scripts themselves, so a new `source` line is covered without
editing this test. A test provides a sourced file when it names it (a copy or a link of it)."""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ('scripts/deploy.sh', 'docker/restore-chronicle.sh', 'docker/backup-chronicle.sh')
# `source "${DOCKER_DIR}/deployment-state.sh"`, `source "$(dirname "${BASH_SOURCE[0]}")/backup-format.sh"`.
SOURCE = re.compile(r'''^\s*(?:source|\.)\s+\S[^\n]*/([A-Za-z0-9._-]+\.sh)"?\s*$''', re.MULTILINE)
# A line that copies the script: shutil.copy/copy2/copyfile, cp, install.
COPY = r'(?:\bcopy(?:2|file)?\(|(?:^|[\s;(])(?:/bin/)?cp\s|\binstall\s)'


def sourced(script):
    return sorted(set(SOURCE.findall((ROOT / script).read_text(errors='replace'))))


def copies(text, script):
    return any(script in line and re.search(COPY, line) for line in text.splitlines())


def missing_sources(text):
    return [(script, name) for script in SCRIPTS if copies(text, script)
            for name in sourced(script) if name not in text]


class ScriptCopiesBringTheirSourcesTests(unittest.TestCase):
    def test_the_sourced_files_are_read_from_the_scripts(self):
        self.assertIn('deployment-state.sh', sourced('scripts/deploy.sh'))
        self.assertIn('backup-format.sh', sourced('scripts/deploy.sh'))
        self.assertIn('backup-format.sh', sourced('docker/restore-chronicle.sh'))

    def test_the_check_finds_a_copy_without_its_sources(self):
        alone = "shutil.copy2(ROOT / 'scripts/deploy.sh', scripts / 'deploy.sh')\n"
        self.assertEqual(sorted(('scripts/deploy.sh', name) for name in sourced('scripts/deploy.sh')),
                         sorted(missing_sources(alone)))
        provided = alone + ''.join(f"shutil.copy2(ROOT / 'docker/{name}', docker / '{name}')\n"
                                   for name in sourced('scripts/deploy.sh'))
        self.assertEqual([], missing_sources(provided))
        self.assertEqual([], missing_sources("source = ROOT / 'scripts/deploy.sh'\nfunction_source('scripts/deploy.sh')\n"))

    def test_every_test_that_copies_a_script_provides_what_it_sources(self):
        names = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z', '--', 'tests', '*.py', '*.sh'],
                               capture_output=True, text=True, check=True).stdout.split('\0')
        found = []
        for name in sorted(set(filter(None, names))):
            path = ROOT / name
            if not name.startswith('tests/') or name == 'tests/quality/test_script_copies_bring_their_sources.py' \
                    or not path.is_file():
                continue
            found += [f'{name}: copies {script} without {source}'
                      for script, source in missing_sources(path.read_text(errors='replace'))]
        self.assertEqual([], found)


if __name__ == '__main__':
    unittest.main()

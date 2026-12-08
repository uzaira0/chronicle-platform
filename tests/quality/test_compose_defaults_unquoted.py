"""No Compose interpolation default carries quotes: Compose keeps them as part of the value.

`${BACKEND_XMS:-"-Xms1g"}` interpolates to the seven characters `"-Xms1g"` when BACKEND_XMS is
unset, and the JVM then exits with `Could not find or load main class "-Xms1g"`. Seen 2026-12-07 by
the full-stack restore drill (tests/drill/restore-drill.sh) on docker-compose.production.yml, whose
defaults only ever ran with docker/.env.production setting both values. `${CORS_ORIGINS:-"https://..."}`
in docker-compose.prod.yml had the same defect: the allowed origin would carry the quotes. The
fix is the bare default, `${BACKEND_XMS:--Xms1g}`, as docker-compose.traefik.yml writes it.

Checked as text over every tracked Compose file, so a file no test renders is covered too."""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# ${NAME:-"..."}, ${NAME-'...'}, ${NAME:+"..."}: a default or alternative value opening with a quote (the text after :? is an error message, not a value).
QUOTED_DEFAULT = re.compile(r"""\$\{[A-Za-z_][A-Za-z0-9_]*:?[-+]["']""")


def compose_files():
    names = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z', '--', '*.yml', '*.yaml'],
                           capture_output=True, text=True, check=True).stdout.split('\0')
    for name in filter(None, names):
        path = ROOT / name
        if path.is_file() and ('compose' in path.name or name.startswith(('docker/', 'selfhost/'))):
            yield name, path


def quoted_defaults(text):
    return [(number, line.strip()) for number, line in enumerate(text.splitlines(), 1)
            if not line.lstrip().startswith('#') and QUOTED_DEFAULT.search(line)]


class ComposeDefaultsUnquotedTests(unittest.TestCase):
    def test_the_check_finds_a_quoted_default_and_passes_a_bare_one(self):
        for line in ('X: ${BACKEND_XMS:-"-Xms1g"}', "X: ${A-'b'}", 'X: ${CORS_ORIGINS:-"https://${DOMAIN}"}',
                     '- "${PORT:-"8080"}:80"'):
            with self.subTest(line=line):
                self.assertEqual(1, len(quoted_defaults(line)))
        for line in ('X: ${BACKEND_XMS:--Xms1g}', 'X: "${A:-b}"', "X: '${A:-b c}'", '# ${A:-"b"}', 'X: ${A:?"set A"}'):
            with self.subTest(line=line):
                self.assertEqual([], quoted_defaults(line))

    def test_no_compose_file_quotes_an_interpolation_default(self):
        found = [f'{name}:{number}: {line}' for name, path in compose_files()
                 for number, line in quoted_defaults(path.read_text(errors='replace'))]
        self.assertEqual([], found)


if __name__ == '__main__':
    unittest.main()

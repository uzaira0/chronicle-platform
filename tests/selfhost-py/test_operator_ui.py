"""Exercise the renderer used by the launcher and the Python commands."""

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "selfhost"))

from chronicle_ops import ui
from operator_screens import screens
from operator_screens_actions import TABLE

WIDTHS = (60, 80, 120)
SGR = re.compile(r"\x1b\[[\d;]*m")
PACKAGE_ROOT = Path(ui.__file__).resolve().parents[1]


def compact(text):
    """Compare copy across terminal wrapping, including wraps within a long word or path."""
    return "".join(text.split())


class OperatorUITests(unittest.TestCase):
    def test_es_cl_help_keeps_command_names(self):
        def help_text(locale, *args):
            env = {**os.environ, "LC_ALL": "", "LC_MESSAGES": locale, "TERM": "dumb", "NO_COLOR": "1"}
            return subprocess.run(["bash", "chronicle", *args, "--help"], cwd=PACKAGE_ROOT,
                                  env=env, input="", text=True, capture_output=True, check=True, timeout=15).stdout

        english = help_text("en_US")
        spanish = help_text("es_CL")
        self.assertIn("Chronicle commands", english)
        self.assertIn("Comandos de Chronicle", spanish)
        self.assertNotIn("\x1b", spanish)
        commands = r"(?m)^ +chronicle [a-z-]+"
        self.assertIn("chronicle setup", spanish)
        self.assertEqual(re.findall(commands, english), re.findall(commands, spanish))
        for command in ("setup", "storage", "replacement", "doctor"):
            with self.subTest(command=command):
                self.assertIn("Para ejecutar", help_text("es_CL", command))
        for locale in ("en_US", "es_CL"):
            restore = help_text(locale, "restore")
            self.assertIn(".sql.gz", restore)
            self.assertIn("chronicle help replacement", restore)
            self.assertIn("--recover", restore)
            self.assertEqual(restore, help_text(locale, "restore", "--recover"))
            replacement = help_text(locale, "replacement")
            self.assertEqual(replacement, help_text(locale, "replacement", "seal"))
            self.assertEqual(replacement, help_text(locale, "replacement", "seal", "project"))

    def test_launcher_preserves_interrupted_move_and_explains_recovery(self):
        from selfhost_fixture import copy_selfhost_fixture

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            copy_selfhost_fixture(root)
            settings = root / '.env'
            settings.write_text('COMPOSE_FILE=docker-compose.yml\nCHRONICLE_DATA_DIR=/missing\n')
            settings.chmod(0o600)
            original = settings.read_bytes()
            marker = root / '.chronicle-database/storage-move.json'
            marker.parent.mkdir(mode=0o700)
            marker.write_text('{}')
            docker = root / 'docker'
            docker.write_text('#!/bin/sh\nexit 93\n')
            docker.chmod(0o700)
            env = {**os.environ, 'PATH': f'{root}:{os.environ["PATH"]}'}

            def launch(*args):
                return subprocess.run(['bash', 'chronicle', *args], cwd=root, env=env, check=False,
                                      text=True, capture_output=True, timeout=15)

            result = launch('doctor', '--json')
            self.assertEqual(result.returncode, 1, result.stderr)
            checks = json.loads(result.stdout)
            self.assertEqual(checks['overall'], 'fail')
            self.assertEqual(checks['checks'][0]['recoveryCommand'], 'chronicle storage recover')
            result = launch('up')
            self.assertEqual(result.returncode, 1)
            self.assertIn('chronicle storage recover', result.stderr)
            result = launch('storage', 'recover')
            self.assertEqual(result.returncode, 1)
            self.assertIn('Could not check which release', result.stderr)
            self.assertNotIn('interrupted storage move', result.stderr)
            self.assertNotIn('Traceback', result.stderr)
            docker.write_text('#!/bin/sh\necho "[]"\n')
            hold = root / '.chronicle-secret-rotation'
            hold.mkdir()
            (hold / 'journal').write_text('pending')
            result = launch('storage', 'recover')
            self.assertEqual(result.returncode, 1)
            self.assertIn('rotate-secret', result.stderr)
            self.assertEqual(marker.read_text(), '{}')
            self.assertEqual(settings.read_bytes(), original)

    def test_storage_commands_and_pending_move_guard(self):
        from chronicle_ops import __main__ as cli
        from chronicle_ops import common, storage

        for args in (['move', 'database', '/two words'], ['move', 'backups', '/backup'],
                     ['cleanup'], ['cleanup', '--backups'], ['recover']):
            with self.subTest(args=args), patch.object(storage, 'main', return_value=0) as run, \
                    patch('signal.signal'), patch.object(sys.stdin, 'isatty', return_value=False) as terminal, \
                    patch.object(sys.stdout, 'isatty', return_value=True), patch.object(sys.stderr, 'isatty', return_value=True):
                if args != ['recover']:
                    with self.assertRaisesRegex(ValueError, 'interactive terminal'):
                        cli.main(['storage', *args])
                    run.assert_not_called()
                    terminal.return_value = True
                self.assertEqual(cli.main(['storage', *args]), 0)
                run.assert_called_once_with(args)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory).resolve()
            journal = state / '.chronicle-database/storage-move.json'
            journal.parent.mkdir(mode=0o700)
            journal.symlink_to('absent')
            with self.assertRaisesRegex(ValueError, 'storage move'):
                common.acquire_operation_lock(state)
            lock = common.acquire_operation_lock(state, blocking=False, storage_recovery=True)
            try:
                self.assertTrue(common.holds_operation_lock(state))
                with self.assertRaisesRegex(ValueError, 'storage move'):
                    common.acquire_operation_lock(state)
            finally:
                common.release_operation_lock(lock)

    def test_numbered_storage_answers_return_one_question_at_a_time(self):
        from chronicle_ops import storage
        mount = {'target': '/data', 'uuid': 'original'}
        with patch('builtins.input', side_effect=['1', '/first', 'b', '/second', '/third',
                                                 'B', '/second', '', 'q']) as ask, \
                patch.object(storage, 'mounts', return_value=[mount]), \
                patch('sys.stdout', new_callable=io.StringIO) as output, \
                patch.object(storage, 'fresh_restic_supported', return_value=True):
            choices = storage.storage_choices({}, {'1': mount})
            self.assertEqual(next(choices), ('/data', '/second', 'restic', '/third'))
            self.assertEqual(next(choices), ('/data', '/second', 'restic', ''))
            self.assertIsNone(next(choices, None))
            self.assertEqual(ask.call_count, 9)
            self.assertNotIn('\x1b', output.getvalue())
        with patch.object(storage, 'ask', side_effect=['1', '']), \
                patch.object(storage, 'fresh_restic_supported', return_value=False), \
                patch.object(storage, 'mounts', return_value=[{'target': '/data', 'uuid': 'new'}]), \
                self.assertRaisesRegex(ValueError, 'Storage has changed'):
            next(storage.storage_choices({}, {'1': mount}))

    def test_password_screens_in_both_languages_with_and_without_color(self):
        script = """
from chronicle_ops import ui
from chronicle_ops.doctor_view import Row, screen
import sys
changed = ui.one_line('doctor.passwords.keys-changed', number=2)
summary, fields = screen([
    Row('\x1f'.join(('service-db-backup', 'fail', 'Offline', 'chronicle up', 'doctor.db-backup.missing'))),
    Row('\x1f'.join(('backup-passwords-2', 'fail', changed, 'none', 'doctor.passwords.conflict',
                     'severity=recovery\x1esummary=' + changed))),
])
if sys.argv[1] == 'rich':
    print(ui.export(summary, 40, **fields)[0])
    print(ui.export('doctor.passwords.restore', 40, summary='Missing')[0])
    print(ui.export('doctor.passwords.server', 40, summary='Unverified')[0])
    print(ui.export('storage.data', 40)[0])
    print(ui.export('passwords.confirm', 40, first='one.txt', second='two.txt')[0])
else:
    ui.show(summary, **fields)
    ui.show('doctor.passwords.restore', summary='Missing')
    ui.show('doctor.passwords.server', summary='Unverified')
    ui.show('storage.data')
    ui.show('passwords.confirm', first='one.txt', second='two.txt')
for key in ('passwords.consent-unconfirmed', 'passwords.consent-matched', 'doctor.keys.unsafe'):
    if sys.argv[1] == 'rich':
        print(ui.export(key, 40)[0])
    else:
        ui.show(key)
"""
        for language, title in [('es', '¿Guardaste los dos archivos?'), ('en', 'Did you save both files?')]:
            for mode in ('rich', 'plain'):
                env = dict(os.environ, LC_ALL=language, PYTHONPATH=str(PACKAGE_ROOT))
                result = subprocess.run([sys.executable, '-B', '-c', script, mode], env=env, check=True,
                                        text=True, capture_output=True, timeout=10)
                self.assertEqual('\x1b' in result.stdout, mode == 'rich')
                words = compact(SGR.sub('', result.stdout))
                self.assertIn('Carpeta' if language == 'es' else 'studydata', words)
                lines = [line.strip() for line in SGR.sub('', result.stdout).splitlines()]
                self.assertEqual(1, lines.count('chronicle passwords restore 1'))
                self.assertIn(compact('misma cuenta' if language == 'es' else 'same account'), words)
                self.assertIn('sudo -v', lines)
                self.assertIn('chronicle doctor', lines)
                self.assertNotIn('chroniclepasswordscheck', words)
                self.assertEqual(1, lines.count('chronicle keys restore-from-backup'))
                self.assertNotIn('chronicleup', words)
                self.assertIn(compact('Resuelve la alarma de recuperación' if language == 'es'
                                      else 'Resolve the recovery alarm'), words)
                self.assertIn(compact('entradas de contraseña del destino 2' if language == 'es'
                                      else 'password entries at location 2'), words)
                self.assertIn(compact('Solo si falta el archivo' if language == 'es'
                                      else 'Only if the file is missing'), words)
                self.assertIn(compact(title), words)
                self.assertIn('one.txttwo.txt', words)
                self.assertIn(compact('Verifica los consentimientos y retiros' if language == 'es'
                                      else 'Verify consent and withdrawals'), words)
                self.assertIn(compact('coincidieron con el registro independiente' if language == 'es'
                                      else 'matched the independent record'), words)

    def test_partition_commands_require_verified_cluster_and_report_alarms(self):
        from chronicle_ops import __main__ as cli
        from chronicle_ops import common, partitions
        from chronicle_ops import database_identity as identity

        report = {'studies': [{'key': 5, 'weeks': 2, 'missing': 1, 'unsafe': 0, 'future': 0}],
                  'backlog': 1, 'alarms': ['missing:5'], 'repaired': []}
        with patch('signal.signal'), patch.dict(os.environ, CHRONICLE_OPS_STATE='/study'), \
                patch.object(common, 'holds_operation_lock', return_value=False) as locked, \
                patch.object(identity, 'postgres_container', return_value='pinned'), \
                patch.object(identity, 'recorded', return_value='123'), patch.object(identity, 'config_json'), \
                patch.object(identity, 'running_cluster') as verify, \
                patch.object(partitions, 'maintain', return_value=report) as maintain, \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            with self.assertRaisesRegex(ValueError, 'lock the installation'):
                cli.main(['partitions', 'repair'])
            locked.return_value = True
            verify.side_effect = ValueError('wrong cluster')
            with self.assertRaisesRegex(ValueError, 'wrong cluster'):
                cli.main(['partitions', 'repair'])
            maintain.assert_not_called()
            verify.side_effect = None
            for action in ('status', 'repair'):
                self.assertEqual(cli.main(['partitions', action]), 1)
                self.assertEqual(verify.call_args.kwargs['pin'], 'pinned')
                maintain.assert_called_with('pinned', repair=action == 'repair')
            self.assertIn('missing:5', out.getvalue())
            self.assertNotIn('ALL GOOD', out.getvalue())
            report.update(alarms=[], backlog=0, studies=[])
            self.assertEqual(cli.main(['partitions', 'status']), 0)
            self.assertIn('ALL GOOD', out.getvalue())

    def test_recovery_alarm_distinguishes_missing_keys_from_unreadable_locations(self):
        from chronicle_ops.doctor_view import Row, screen

        for group, message in [('encryption-keys', 'doctor.keys.unsafe'), ('backup-passwords-1', 'doctor.passwords')]:
            for flag, status, expected in [('recovery', 'fail', 'alarm'), ('', 'fail', 'action'), ('', 'warn', 'action')]:
                with self.subTest(group=group, flag=flag, status=status):
                    row = Row('\x1f'.join((group, status, 'Problem', 'none', message, 'severity=' + flag)))
                    summary, _ = screen([row])
                    self.assertEqual(expected, ui.message(summary).state)

    def test_offline_backup_does_not_prompt_restart_before_password_recovery(self):
        from chronicle_ops.doctor_view import Row, screen
        for kind in ('restore', 'conflict'):
            rows = [Row('\x1f'.join(('service-db-backup', 'fail', 'Offline', 'none', 'doctor.db-backup.missing'))),
                    Row('\x1f'.join(('service-postgres', 'fail', 'Missing', 'chronicle up',
                                   'doctor.service.missing', 'service=postgres'))),
                    Row('\x1f'.join(('service-web', 'fail', 'Stopped', 'chronicle up',
                                   'doctor.service.stopped', 'service=web'))),
                    Row('\x1f'.join(('reconciliation', 'warn', 'Paused', 'Run ./chronicle up',
                                   'doctor.reconciliation.paused'))),
                    Row('\x1f'.join(('backup-passwords-1', 'fail', 'Problem', 'none',
                                   'doctor.passwords.' + kind, 'severity=recovery\x1esummary=Problem')))]
            summary, fields = screen(rows)
            out = io.StringIO()
            ui.render(summary, out, **fields)
            text = SGR.sub('', out.getvalue())
            self.assertLess(text.index('Problem'), text.index('postgres'))
            self.assertIn('web', text)
            self.assertNotIn('chronicle up', text)
            self.assertEqual('chronicle passwords restore 1' in text, kind == 'restore')

    def test_second_location_conflict_blocks_shared_password_repair(self):
        from chronicle_ops.doctor_view import Row, screen

        rows = [Row('\x1f'.join(('backup-passwords-' + number, 'fail', detail, 'chronicle passwords restore 1',
                                'doctor.passwords.' + kind, 'severity=recovery\x1esummary=' + detail)))
                for number, kind, detail in [('1', 'restore', 'Missing'), ('2', 'conflict', 'Changed keys')]]
        summary, fields = screen(rows)
        out = io.StringIO()
        ui.render(summary, out, **fields)
        self.assertIn('Changed keys', out.getvalue())
        self.assertNotIn('chronicle passwords restore 1', out.getvalue())

    def test_narrow_recovery_keeps_badge_separate_and_command_copyable(self):
        ansi, _ = ui.export('launcher.move-pending', 32, launcher='/study/active/chronicle')
        lines = [line.strip() for line in SGR.sub('', ansi).splitlines()]
        self.assertIn('▲  ACTION NEEDED', lines)
        self.assertIn('/study/active/chronicle storage recover', lines)
        self.assertIn(compact('Finish the interrupted storage move'), compact(''.join(lines)))
        usage = 'chronicle storage move backups DIR\nchronicle storage recover'
        forms = ui.command_line('{usage}', {'usage': usage, 'launcher': '/study/active/chronicle'})
        self.assertEqual(forms, '/study/active/chronicle storage move backups DIR\n/study/active/chronicle storage recover')

    def test_vendored_rich_works_without_pip_or_optional_packages(self):
        script = """
import importlib.util
import io
import sys
from pathlib import Path

assert sys.flags.isolated
assert sys.prefix != sys.base_prefix
sys.path.insert(0, sys.argv[1])
from chronicle_ops import ui
assert ui.load_rich()
import rich
assert Path(rich.__file__).is_relative_to(ui.VENDOR / ui.RICH_WHEEL)
for name in ('pip', 'markdown_it', 'mdurl', 'pygments'):
    assert importlib.util.find_spec(name) is None, name
ansi, html = ui.export('update.recovery-key-refused', 60, version='2026.12.8')
assert '\\x1b[' in ansi
assert 'recover-slh-key' in html
console = ui.console_for(io.StringIO(), width=60, record=True)
console.print(ui.Responsive(('Location', 'Result'), (('Research storage', 'Saved'),)))
assert '<svg' in console.export_svg()
assert not {'markdown_it', 'mdurl', 'pygments'}.intersection(sys.modules)
"""
        with tempfile.TemporaryDirectory(prefix="chronicle-ui-") as directory:
            subprocess.run([sys.executable, "-I", "-B", "-m", "venv", "--without-pip", directory],
                           check=True, capture_output=True, text=True, timeout=30)
            python = str(Path(directory) / "bin" / "python")
            result = subprocess.run([python, "-I", "-B", "-c", script, str(PACKAGE_ROOT)],
                                    check=False, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_launcher_renderer_modes_and_exit_status(self):
        message_id = "update.check-current"
        fields = {"current": "2026.12.8", "version": "2026.12.8"}
        args = [sys.executable, "-B", "-m", "chronicle_ops.ui", "--err", "--exit", "9", message_id,
                *(f"{name}={value}" for name, value in fields.items())]
        env = dict(os.environ, PYTHONPATH=str(PACKAGE_ROOT), TERM="xterm-256color")
        for variable in ("NO_COLOR", "FORCE_COLOR", "TTY_COMPATIBLE", "TTY_INTERACTIVE"):
            env.pop(variable, None)
        expected = ui.render_plain(ui.message(message_id), fields)

        for terminal, overrides, plain in (
            (False, {}, True),
            (True, {"NO_COLOR": "1"}, True),
            (True, {"TERM": "dumb"}, True),
            (True, {"NO_COLOR": ""}, False),
            (True, {}, False),
        ):
            with self.subTest(terminal=terminal, overrides=overrides):
                if terminal:
                    master, slave = os.openpty()
                    try:
                        with os.fdopen(slave, "wb") as tty:
                            result = subprocess.run(args, check=False, stdout=subprocess.PIPE, stderr=tty,
                                                    env={**env, **overrides}, timeout=10)
                            os.set_blocking(master, False)
                            actual = os.read(master, 4096).decode().replace("\r\n", "\n")
                    finally:
                        os.close(master)
                else:
                    result = subprocess.run(args, check=False, capture_output=True, env=env, timeout=10)
                    actual = result.stderr.decode()
                self.assertEqual(result.returncode, 9, actual)
                self.assertEqual(result.stdout, b"")
                if plain:
                    self.assertEqual(actual, expected)
                else:
                    self.assertNotEqual(SGR.sub("", actual), actual)
                    self.assertIn("ALL GOOD", actual)

    def test_screen_composition_at_terminal_widths(self):
        cases = screens()
        self.assertTrue(cases)
        self.assertEqual(len(cases), len({name for name, _, _ in cases}))
        for name, message_id, fields in cases:
            msg = ui.message(message_id)
            plain = ui.render_plain(msg, fields)
            for width in WIDTHS:
                with self.subTest(name=name, width=width), patch.dict(os.environ, TERM="dumb", NO_COLOR="1"):
                    ansi, dark = ui.export(message_id, width, "dark", **fields)
                    light_ansi, light = ui.export(message_id, width, "light", **fields)
                    self.assertEqual(ansi, light_ansi)
                    self.assertIn("background-color: #0c0c0c", dark)
                    self.assertIn("background-color: #ffffff", light)
                    self.assertNotEqual(SGR.sub("", ansi), ansi)

                    content = SGR.sub("", ansi)
                    lines = content.splitlines()
                    body_content = content
                    if msg.form == "screen":
                        self.assertEqual(lines[0], "─" * width)
                        self.assertEqual(lines[-1], "─" * width)
                        self.assertNotIn("│", content)
                        if msg.state:
                            _, symbol, badge = ui.STATE[msg.state]
                            self.assertIn(f"{symbol}  {badge}", content)
                            body_content = content.replace(f"{symbol}  {badge}", "", 1)
                    fragments = [msg.title, *msg.lead, *msg.notes, *(text for _, text in msg.keys)]
                    fragments.extend(text for text, _ in ui._steps(msg.steps))
                    for label, explanation in msg.why:
                        fragments.extend((label, explanation))
                    visible = compact(body_content)
                    for fragment in fragments:
                        self.assertIn(compact(ui.plain(fragment, fields)), visible)
                    for item, row_fields in fields.get("list_items", ()):
                        row = item if isinstance(item, ui.Message) else ui.message(item)
                        self.assertIn(compact(ui.plain(row.title, row_fields)), visible)
                    for key, _ in msg.keys:
                        self.assertIn(f"[{key}]", content)
                    expected_commands = [line.strip() for line in plain.splitlines()
                                         if line.startswith(" " * ui.COMMAND_INDENT)]
                    if msg.form == "text":
                        expected_commands.extend(line for paragraph in msg.lead if ui.is_command_paragraph(paragraph)
                                                 for line in ui.command_line(paragraph, fields).splitlines())
                    # Copyable commands keep their exact text. The terminal wraps them visually.
                    actual_commands = [line.strip() for line in lines]
                    for command in expected_commands:
                        self.assertIn(command, actual_commands)
                    for line in lines:
                        if line.strip() not in expected_commands:
                            self.assertLessEqual(len(line.rstrip()), width, line)
                        self.assertNotRegex(line.strip(), r"^[.:;,?!]$")
                    if msg.calm:
                        body_start = lines.index("─" * width, 1) + 1
                        body = " ".join(" ".join(lines[body_start:]).split())
                        self.assertTrue(body.startswith(ui.CALM), body)
                    if len(msg.steps) > 1:
                        numbered = [index for index, line in enumerate(lines) if re.match(r"^\d+\. ", line)]
                        self.assertEqual(len(numbered), len(msg.steps))
                        for index in numbered[1:]:
                            self.assertFalse(lines[index - 1].strip())

    def test_storage_location_gets_spare_width_before_short_labels(self):
        self.assertTrue(ui.load_rich())
        stream = io.StringIO()
        path = "/var/lib/docker/volumes/chronicle_postgres_data/_data"
        ui.console_for(stream, width=80).print(ui.Responsive(
            ("Use", "Location", "Size"), [("Database", path, "25 GiB")]))
        self.assertIn(path, stream.getvalue())

    def test_storage_mounts_stack_on_small_terminals_and_stay_tabular_in_pipes(self):
        columns = ("Montaje", "Tipo", "Opciones", "Disponible", "Discos")
        path = "/mnt/[backup]/estudios/" + "a" * 54
        row = (path, "nfs4", "rw,nosuid,nodev", "12.3 GiB", "solo copias, cifrado sin verificar")
        for width, plain in ((40, False), (80, False), (40, True)):
            with self.subTest(width=width, plain=plain), patch.dict(
                    os.environ, TERM="xterm", COLUMNS=str(width), LINES="25", NO_COLOR="1" if plain else ""):
                stream = io.StringIO()
                stream.isatty = lambda: True
                ui.table(columns, [row], stream)
                output = stream.getvalue()
                self.assertEqual("\x1b" not in output, plain)
                lines = SGR.sub("", output).splitlines()
                self.assertTrue(all(len(line) <= width for line in lines), lines)
                self.assertIn("Disponible 12.3 GiB", [" ".join(line.split()) for line in lines])
                for cell in row:
                    self.assertIn(compact(cell), compact("".join(lines)))
        with patch.dict(os.environ, COLUMNS="40", TERM="xterm", NO_COLOR=""):
            stream = io.StringIO()
            ui.table(columns, [row], stream)
            header, data = stream.getvalue().splitlines()
            self.assertEqual(header.split(), list(columns))
            self.assertEqual(" ".join(data.split()), " ".join(row))

    def test_narrow_tables_keep_each_label_with_its_value(self):
        columns, rows, styles = TABLE
        self.assertTrue(ui.load_rich())
        for width in (60, 67, 68, 80, 120):
            with self.subTest(width=width):
                stream = io.StringIO()
                console = ui.console_for(stream, width=width, record=True)
                console.print(ui.Responsive(columns, rows, styles))
                lines = SGR.sub("", stream.getvalue()).splitlines()
                normalized = [" ".join(line.split()) for line in lines]
                if width < 68:
                    self.assertEqual(normalized, ["On this server", "Last backup 9 Dec 2026, 03:01",
                                                  "Result ✔ saved", "", "Research storage",
                                                  "Last backup 8 Dec 2026, 03:04", "Result ✖ failed"])
                else:
                    self.assertEqual(normalized[0], "Backup location Last backup Result")
                    self.assertIn("On this server 9 Dec 2026, 03:01 ✔ saved", normalized)
                    self.assertIn("Research storage 8 Dec 2026, 03:04 ✖ failed", normalized)
                self.assertTrue(all(len(line.rstrip()) <= width for line in lines))

                path = "/srv/chronicle/chronicle-selfhost-2026.12.8/state/backups/daily/chronicle-20261209.sql.gz"
                console.print(ui.Responsive(("Location", "Path"), (("Research storage", path),)))
                self.assertIn(path, compact(SGR.sub("", stream.getvalue())))


if __name__ == "__main__":
    unittest.main()

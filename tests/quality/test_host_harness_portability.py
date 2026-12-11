"""Host-side test scripts must run on macOS as well as Linux.

The 2026.11.12 release smoke ran on a Mac and stopped at `setsid: command not found` (util-linux only);
the next steps used `ps --sid` (procps only) and `sed -i 's/…/' FILE`, which BSD sed reads as a backup
suffix followed by a script. The same forms sat in the topology, setup-secrets and backup self-check
suites. Use `python3 -c 'import os, sys; os.setsid(); os.execvp(...)'`, `ps -A -o pgid=`/`pgrep -P`,
and `perl -pi -e` (which also keeps the file's mode) instead.

The deploy security layer then ran on the same Mac and four more suites stopped on a host command:
`touch -d '40 days ago'` (BSD touch: illegal time specification), `env --default-signal=…` (BSD env:
illegal option), `/usr/bin/date`, `/usr/bin/ln` and `/usr/bin/mv` (macOS has them in /bin only), and
`stat -c '%a'` with no BSD form beside it. Use `python3 -c '… os.utime(…)'`, `perl -e '$SIG{…} =
"DEFAULT" …; exec …'`, `$(command -v ln)`, and `stat -c '%a' FILE 2>/dev/null || stat -f '%Lp' FILE`.

The order of that pair matters. The 2026.12.8 gate ran tests/security/deployment-state-lock.sh on Linux
and failed with "has mode … 600, not 600": its `mode_of` tried `stat -f '%Lp' FILE` first. GNU `stat -f`
means file-system status; it prints the file system of FILE, fails on the operand '%Lp', and the GNU
fallback then appends "600" to that output. scripts/deploy.sh's `file_mode` had the same order. Try the
GNU form first: BSD stat refuses `-c` with nothing on stdout, so the BSD fallback's answer stands alone.

The same gate then failed postgres-fresh-init, restore-identifiers-keyring and restore-drill-privileges
on Linux: each sets `umask 077` and copies docker/ (or files from it) with plain `cp`, so the copies of
init-db-roles.sql and the other init scripts were 0600, and the PostgreSQL container's postgres user
could not read them through the bind mount ("Permission denied"). Docker Desktop on macOS maps the file's
owner to the container user and hides this. Copy those files with `cp -p`, which keeps the tracked modes
(0644/0755, the modes scripts/build-selfhost-release.py gives them in the release bundle).

deploy-migration-failclosed.sh failed eight cases on Linux with every fake Docker call exiting 0:
scripts/deploy.sh's EXIT trap (on_fenced_exit, after `die`) called compose_cmd, which ends in
`docker compose …; return`. Bash 5.2 (Debian 13, the gate's Linux) gives a bare `return` in a function
run from a trap handler the status from before the trap, here the 1 of `exit 1`; bash 5.3 and 3.2 (this
Mac) give the last command's. So stop_backend reported a failed stop and read_schema_state an unknown
schema. Write `return $?`, which means the same thing everywhere and is right in a trap on every bash."""
import os
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN = {
    'util-linux setsid': re.compile(r'(?m)(?:^|[;&|(]|\bthen|\bdo)\s*setsid\s'),
    'procps ps --sid/--ppid/--pid': re.compile(r'\bps\b[^|\n]*\s--(?:sid|ppid|pid)\b'),
    'GNU sed -i without a suffix': re.compile(r'\bsed\s+-i\s+(?:-E\s+)?[\'"]'),
    'GNU touch -d with a relative date': re.compile(r'\btouch\s+(?:-[A-Za-z]+\s+)*-d\s+[\'"][^\'"\n]*\bago\b'),
    'GNU env signal options': re.compile(r'\benv\s+--(?:default|ignore|block)-signal\b'),
    # /bin on macOS, /usr/bin and /bin on Linux: name the tool through PATH or `command -v`.
    'a /usr/bin path for a tool macOS keeps in /bin': re.compile(
        r'/usr/bin/(?:cat|chmod|cp|date|dd|df|echo|expr|hostname|kill|ln|ls|mkdir|mv|ps|pwd|rm|rmdir|sleep|stty|'
        r'sync|test|bash|sh)\b'),
}
# The suites the deploy security layer runs on the host (tests/security/run-all-security.sh). Scripts
# that run inside a container, or `docker exec … stat -c`, are outside these globs.
HOST_HARNESSES = ('tests/security/selfhost-*.sh', 'tests/security/*-guardrails.sh', 'tests/security/lib/*.sh')
GNU_STAT = re.compile(r'\bstat\s+-c\b')
BSD_STAT = re.compile(r'\bstat\s+-f\b')
# A stat invocation (also /usr/bin/stat; not netstat or gstat) with BSD `-f FORMAT` or GNU `-c FORMAT`.
BSD_STAT_CALL = re.compile(r'(?<![\w-])stat\s+(?:-[A-Za-z]+\s+)*-[A-Za-z]*f\b')
GNU_STAT_CALL = re.compile(r'(?<![\w-])stat\s+(?:-[A-Za-z]+\s+)*(?:-[A-Za-z]*c\b|--(?:format|printf)\b)')
# A line ending in one of these continues the same command on the next line.
CONTINUED = re.compile(r'(?:\|\||&&|\||\\)\s*$')
SHELL_SHEBANG = re.compile(r'#!.*\b(?:ba|da|z)?sh\b')
# The shipped Compose files; their short-syntax bind mounts (`- ./file:/target`) name the repository
# files containers read. (A git pathspec `*` also matches `/`, so these reach subdirectories.)
COMPOSE_FILES = ('docker/*compose*.yml', 'selfhost/*.yml')
BIND_SOURCE = re.compile(r'(?m)^\s*-\s*["\']?(\.{1,2}/[^:"\'\s]+):')
PRIVATE_UMASK = re.compile(r'(?m)^\s*umask\s+0?077\b')
# A cp command: its flags, then the rest of the command up to the next `;`, `&&` or `||`.
CP_COMMAND = re.compile(r'(?:^|[;&|(]|\bthen|\bdo)\s*(?:/bin/)?cp\s+((?:-[A-Za-z]+\s+)*)((?:[^;&|]|\|(?!\|))*)')
REPO_SOURCE = re.compile(r'\$\{?(?:ROOT_DIR|ROOT|REPO_ROOT|PROJECT_ROOT)\}?/([^"\s]*)')
# `return` with no status, as a command: after a line start, a separator or a keyword, and followed by
# the end of the command.
BARE_RETURN = re.compile(r'(?:^|[;&|{(]|\bthen|\belse|\bdo)\s*return\s*(?:$|[;&|)}]|#)')
HEREDOC = re.compile(r'<<-?\s*([\'"]?)([A-Za-z_][A-Za-z0-9_]*)\1')


def findings(text):
    return [label for label, pattern in FORBIDDEN.items() if pattern.search(text)]


def stat_without_bsd_form(text):
    """Lines that read a file's attributes with GNU `stat -c` and offer no BSD `stat -f` on the same line."""
    return [line.strip() for line in text.splitlines() if GNU_STAT.search(line) and not BSD_STAT.search(line)]


def bsd_stat_before_gnu(text):
    """Commands that run BSD `stat -f` without first trying GNU `stat -c` in the same command.

    A command is one line plus the lines it continues onto (a trailing `||`, `&&`, `|` or backslash).
    Comment lines are skipped."""
    commands, current = [], ''
    for line in text.splitlines():
        if line.lstrip().startswith('#'):
            continue
        current = f'{current} {line.strip()}' if current else line.strip()
        if not CONTINUED.search(line):
            commands.append(current)
            current = ''
    if current:
        commands.append(current)
    offenders = []
    for command in commands:
        gnu = GNU_STAT_CALL.search(command)
        for bsd in BSD_STAT_CALL.finditer(command):
            if gnu is None or gnu.start() > bsd.start():
                offenders.append(command)
                break
    return offenders


def bind_mount_sources():
    """Repository paths the shipped Compose files bind-mount, and every directory above them."""
    files = set()
    for name in tracked(*COMPOSE_FILES):
        base = os.path.dirname(name)
        for source in BIND_SOURCE.findall((ROOT / name).read_text(errors='replace')):
            files.add(os.path.normpath(os.path.join(base, source)))
    directories = {str(parent) for path in files for parent in Path(path).parents if str(parent) != '.'}
    return files, directories


def private_umask_copies_of_mounted_files(text, mounted, mounted_dirs):
    """In a script under `umask 077`, plain `cp` commands that copy a bind-mounted repository file, a
    directory holding one, or a `$variable` member of such a directory: the copy is 0600."""
    if not PRIVATE_UMASK.search(text):
        return []
    offenders = []
    for line in text.splitlines():
        if line.lstrip().startswith('#'):
            continue
        for flags, arguments in CP_COMMAND.findall(line):
            if re.search(r'-[A-Za-z]*[pa]', flags):
                continue
            for source in REPO_SOURCE.findall(arguments):
                source = source.rstrip('/')
                if '$' in source:
                    hit = source.split('$', 1)[0].rstrip('/') in mounted_dirs
                else:
                    hit = source in mounted or source in mounted_dirs
                if hit:
                    offenders.append(line.strip())
                    break
    return offenders


def bare_returns(text):
    """Shell lines with a `return` that names no status. Heredoc bodies (Python, SQL, fixtures) and
    comment lines are skipped."""
    offenders, terminator = [], None
    for line in text.splitlines():
        if terminator is not None:
            if line.strip() == terminator:
                terminator = None
            continue
        if line.lstrip().startswith('#'):
            continue
        heredoc = HEREDOC.search(line)
        if heredoc:
            terminator = heredoc.group(2)
        if BARE_RETURN.search(line[:heredoc.start()] if heredoc else line):
            offenders.append(line.strip())
    return offenders


def tracked(*patterns):
    names = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z', '--', *patterns],
                           capture_output=True, text=True, check=True).stdout.split('\0')
    return [name for name in names if name and (ROOT / name).is_file()]


def tracked_shell_scripts():
    """Every tracked `*.sh` file and every tracked file whose first line is a shell shebang."""
    scripts = []
    for name in tracked():
        path = ROOT / name
        if name.endswith('.sh'):
            scripts.append(name)
            continue
        with path.open('rb') as handle:
            first = handle.readline(200).decode('utf-8', errors='replace')
        if SHELL_SHEBANG.match(first):
            scripts.append(name)
    return scripts


class HostHarnessPortabilityTests(unittest.TestCase):
    maxDiff = None

    def test_no_tracked_shell_script_uses_linux_only_host_commands(self):
        offenders = {}
        for name in tracked('*.sh'):
            found = findings((ROOT / name).read_text(errors='replace'))
            if found:
                offenders[name] = found
        self.assertEqual({}, offenders)

    def test_the_patterns_catch_the_2026_11_6_lines(self):
        # Negative control: each form that failed or would have failed on the Mac is reported.
        for line, label in (
                ('setsid ./chronicle up --no-reconcile >"$RUN_DIR/x.log" 2>&1 &', 'util-linux setsid'),
                ('until ! ps -o pid= --sid "$interrupted_up" >/dev/null; do', 'procps ps --sid/--ppid/--pid'),
                ('  for child in $(ps -o pid= --ppid "$1"); do kill_tree "$child"; done', 'procps ps --sid/--ppid/--pid'),
                ("sed -i 's/^RATE_LIMIT_GUARD_EVENTS=.*/RATE_LIMIT_GUARD_EVENTS=5/' .env", 'GNU sed -i without a suffix'),
                ('sed -i -E "s~^(A|B)=.*~\\1=x~" .env', 'GNU sed -i without a suffix'),
                ('  : >"${PRUNE_DIR}/${name}"; touch -d \'40 days ago\' "${PRUNE_DIR}/${name}"',
                 'GNU touch -d with a relative date'),
                ('    exec /usr/bin/env --default-signal=HUP,INT,TERM "$ROOT_DIR/scripts/flyway-migrate.sh" validate',
                 'GNU env signal options'),
                ('exec /usr/bin/date -u -d "@$FIXTURE_EPOCH" "$@"', 'a /usr/bin path for a tool macOS keeps in /bin'),
                ('exec /usr/bin/${tool} "\\$@"'.replace('${tool}', 'ln'), 'a /usr/bin path for a tool macOS keeps in /bin')):
            with self.subTest(line=line):
                self.assertIn(label, findings(line))
        self.assertEqual([], findings("python3 -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])'"))
        self.assertEqual([], findings("perl -pi -e 's/^A=.*/A=5/' .env"))
        self.assertEqual([], findings('#!/usr/bin/env bash\ntouch -r "$reference" "$file"\n/usr/bin/mktemp -d "$parent/run.XXXXXX"\n'
                                      'exec /usr/bin/perl -e \'exec @ARGV\' "$script"\nexec $(command -v ln) "$@"\n'))

    def test_host_suites_read_file_modes_with_both_stat_forms(self):
        offenders = {}
        for name in tracked(*HOST_HARNESSES):
            found = stat_without_bsd_form((ROOT / name).read_text(errors='replace'))
            if found:
                offenders[name] = found
        self.assertEqual({}, offenders)

    def test_the_stat_check_catches_the_2026_11_6_line(self):
        self.assertEqual(["mode() { stat -c '%a' \"$1\"; }"], stat_without_bsd_form("mode() { stat -c '%a' \"$1\"; }\n"))
        self.assertEqual([], stat_without_bsd_form(
            "mode() { stat -c '%a' \"$1\" 2>/dev/null || stat -f '%Lp' \"$1\"; }\n"
            "[[ \"$(stat -c '%a' \"$file\" 2>/dev/null || stat -f '%Lp' \"$file\")\" == 600 ]]\n"))
        self.assertIn('tests/security/selfhost-cert-init.sh', tracked(*HOST_HARNESSES))

    def test_no_tracked_shell_script_tries_bsd_stat_before_gnu_stat(self):
        offenders = {}
        for name in tracked_shell_scripts():
            found = bsd_stat_before_gnu((ROOT / name).read_text(errors='replace'))
            if found:
                offenders[name] = found
        self.assertEqual({}, offenders)

    def test_no_private_umask_script_copies_a_bind_mounted_file_without_its_mode(self):
        mounted, mounted_dirs = bind_mount_sources()
        offenders = {}
        for name in tracked_shell_scripts():
            found = private_umask_copies_of_mounted_files((ROOT / name).read_text(errors='replace'),
                                                          mounted, mounted_dirs)
            if found:
                offenders[name] = found
        self.assertEqual({}, offenders)

    def test_the_mount_copy_check_catches_the_2026_12_8_lines(self):
        mounted, mounted_dirs = bind_mount_sources()
        # The Compose files are read: the init files the postgres service runs are among the sources.
        self.assertIn('docker/init-db-roles.sql', mounted)
        self.assertIn('selfhost/database-app-role.sql', mounted)
        self.assertIn('docker', mounted_dirs)
        # Negative control: the d3e5c267 lines of the three suites that failed on Linux.
        for line in ('/bin/cp -R "$ROOT_DIR/docker" "$RUN_DIR/docker"',
                     '  /bin/cp -R "$ROOT_DIR/docker" "$DEPLOY/docker"',
                     '    [[ ! -f "$ROOT_DIR/docker/$file" ]] || /bin/cp "$ROOT_DIR/docker/$file" "$root/docker/$file"',
                     '  /bin/cp "$ROOT_DIR/selfhost/database-app-role.sql" "$root/selfhost/database-app-role.sql"',
                     '  for file in a b; do /bin/cp "$ROOT_DIR/docker/postgres-ssl/$file" "$ssl/$file"; done'):
            with self.subTest(line=line):
                self.assertEqual([line.strip()], private_umask_copies_of_mounted_files(
                    'umask 077\n' + line + '\n', mounted, mounted_dirs))
        # The same copies with -p, a copy of a file no container mounts, a copy from outside the
        # repository, a comment, and a plain copy in a script without umask 077.
        self.assertEqual([], private_umask_copies_of_mounted_files(
            'umask 077\n/bin/cp -pR "$ROOT_DIR/docker" "$RUN_DIR/docker"\n'
            '/bin/cp -p "$ROOT_DIR/selfhost/database-app-role.sql" "$root/selfhost/database-app-role.sql"\n'
            '/bin/cp "$ROOT_DIR/scripts/deploy.sh" "$case_dir/project/scripts/deploy.sh"\n'
            '/bin/cp -R "$1" "$2"\n'
            '# /bin/cp -R "$ROOT_DIR/docker" "$RUN_DIR/docker"\n', mounted, mounted_dirs))
        self.assertEqual([], private_umask_copies_of_mounted_files(
            '/bin/cp -R "$ROOT_DIR/docker" "$RUN_DIR/docker"\n', mounted, mounted_dirs))

    def test_no_tracked_shell_script_returns_without_a_status(self):
        offenders = {}
        for name in tracked_shell_scripts():
            found = bare_returns((ROOT / name).read_text(errors='replace'))
            if found:
                offenders[name] = found
        self.assertEqual({}, offenders)

    def test_the_return_check_catches_the_2026_12_8_lines(self):
        # Negative control: scripts/deploy.sh's compose_cmd and backend_container_state at d3e5c267,
        # an early return after a failed command, and one inside braces.
        for line in ('    docker compose "${compose_options[@]}" "$@"\n    return\n',
                     "      true) printf 'running'; return ;;\n",
                     '  run_job unit-fast || return\n',
                     '  [[ -n "$v" ]] && { printf \'%s\' "$v"; return; }\n',
                     '  if [[ -z "$id" ]]; then echo error; return; fi\n'):
            with self.subTest(line=line):
                self.assertEqual(1, len(bare_returns(line)))
        self.assertEqual([], bare_returns(
            '    return $?\n  run_job unit-fast || return $?\n  return 0\n  return "$status"\n'
            '# a comment that says return\n  echo "return to the menu"\n'
            "python3 - <<'PY'\ndef f():\n    return\nPY\n"
            '  return_code=1\n  returns=2\n'))
        # Bash itself: a bare return in a function run from an EXIT trap after `exit 1`. On bash 5.2
        # it gives 1 (the pre-trap status), on 5.3 and 3.2 it gives 0; `return $?` gives 0 on all.
        probe = ('f() { true; return; }; g() { true; return $?; }\n'
                 'trap \'f; a=$?; g; printf "%s %s" "$a" "$?"\' EXIT\nexit 1\n')
        bare, explicit = subprocess.run(['bash', '-c', probe], check=False, capture_output=True, text=True).stdout.split()
        self.assertEqual('0', explicit)
        self.assertIn(bare, ('0', '1'))

    def test_the_stat_order_check_catches_the_2026_12_8_line(self):
        # Negative control: tests/security/deployment-state-lock.sh:131 at d3e5c267, scripts/deploy.sh's
        # file_mode, a BSD probe in an `if`, and a lone `stat -f`.
        for text in (
                "mode_of() { stat -f '%Lp' \"$1\" 2>/dev/null || stat -c '%a' \"$1\" 2>/dev/null; }\n",
                'file_mode() {\n  stat -f "%Lp" "$1" 2>/dev/null || stat -c "%a" "$1"\n}\n',
                "if stat -f '%Sm %N' \"$lock_file\" >/dev/null 2>&1; then\n",
                "  token_mode=\"$(stat -f '%Lp' \"$file\")\"\n",
                "mode=\"$(/usr/bin/stat -Lf '%Lp' \"$file\" 2>/dev/null ||\n  stat -c '%a' \"$file\")\"\n"):
            with self.subTest(text=text):
                self.assertEqual(1, len(bsd_stat_before_gnu(text)))
        self.assertEqual([], bsd_stat_before_gnu(
            "mode_of() { stat -c '%a' \"$1\" 2>/dev/null || stat -f '%Lp' \"$1\"; }\n"
            "mode=\"$(stat -c '%a' \"$f\" 2>/dev/null ||\n    stat -f '%Lp' \"$f\")\"\n"
            "  stat -c \"$1\" \"$3\" 2>/dev/null || stat -f \"$2\" \"$3\" 2>/dev/null\n"
            "# GNU form first: GNU stat -f reads '%Lp' as a path.\n"
            "netstat -f inet; docker stats --no-stream\n"))
        self.assertIn('selfhost/chronicle', tracked_shell_scripts())


if __name__ == '__main__':
    unittest.main()

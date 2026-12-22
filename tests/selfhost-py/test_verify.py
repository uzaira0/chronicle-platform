from dataclasses import dataclass, field
from functools import partial
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from types import SimpleNamespace
import io
import re
from pathlib import Path
import shutil
import ssl
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "selfhost"))
from chronicle_ops.verify import verify_backup, curl_config, failed_checks
from test_restore import DUMP
from selfhost_fixture import MobileCanaryFixture, run_cert_init


class VerifyBackupTests(unittest.TestCase):
    def test_full_backup_validation_has_a_deadline(self):
        import time
        from chronicle_ops.dump import DumpError, validate_backup_dump
        with patch.dict('os.environ', BACKUP_VERIFY_TIMEOUT_SECONDS='1'), \
             patch('chronicle_ops.dump.validate_dump', side_effect=lambda *_: time.sleep(5)):
            with self.assertRaisesRegex(DumpError, 'timed out'):
                validate_backup_dump(Path('unused'))

    def test_fresh_and_cached_backups_must_match_enrolled_cluster(self):
        import tempfile
        from chronicle_ops import database_identity, dump
        with tempfile.TemporaryDirectory() as folder, patch.dict('os.environ', CHRONICLE_OPS_STATE=folder), \
             patch('sys.stdout', io.StringIO()):
            backups = Path(folder) / 'backups'
            path = backups / 'last/chronicle-1.sql.gz'
            path.parent.mkdir(parents=True)
            path.write_bytes(gzip.compress(DUMP))
            dump.publish_backup(path, 'chronicle', {'system_identifier': '123'})
            cache = backups / dump.BACKUP_VERIFICATION_CACHE
            for identity in (None, '123', '456'):
                if identity:
                    database_identity.store_identity(folder, identity)
                self.assertEqual(int(identity != '123'), verify_backup(backups, 'chronicle', '@daily'))
                if identity == '123':
                    self.assertEqual(path, dump.cached_verified_backup(backups, 'chronicle', cache, '@daily').path)
                else:
                    with self.assertRaises(ValueError):
                        dump.cached_verified_backup(backups, 'chronicle', cache, '@daily')

    def test_restored_privileges_report_preserved_violated_and_unavailable(self):
        from types import SimpleNamespace
        from chronicle_ops.verify import DATABASE_PRIVILEGES_SQL, DATABASE_PRIVILEGES_VIOLATION, DATABASE_PRIVILEGES_UNAVAILABLE, verify_database_privileges
        for answer, expected, message in (('t', 0, 'retain'), ('f', DATABASE_PRIVILEGES_VIOLATION, 'least privilege'),
                                          ('', DATABASE_PRIVILEGES_UNAVAILABLE, 'Could not check'),
                                          ('malformed', DATABASE_PRIVILEGES_UNAVAILABLE, 'Could not check')):
            with patch('chronicle_ops.verify.compose', return_value=SimpleNamespace(stdout='postgres-id')), \
                 patch('chronicle_ops.verify.postgres_sql', return_value=answer) as query:
                status, shown = verify_database_privileges()
                self.assertEqual(status, expected)
                self.assertIn(message, shown)
                self.assertEqual('preserves ACLs' in shown, answer == 'f')
                query.assert_called_once_with('postgres-id', DATABASE_PRIVILEGES_SQL)

    def check(self, contents):
        files = {Path(f"/backups/last/{i}.sql.gz"): data for i, data in enumerate(contents)}
        opened = []
        def stream(path, _mode):
            opened.append(path)
            return gzip.GzipFile(fileobj=io.BytesIO(files[path]))
        output = io.StringIO()
        with patch.object(Path, "glob", return_value=reversed(list(files))), \
             patch("chronicle_ops.dump.gzip.open", stream), patch("sys.stdout", output):
            status = verify_backup("/backups")
        return status, output.getvalue(), opened

    def test_no_backup_retains_exact_message(self):
        status, output, opened = self.check([])
        self.assertEqual(status, 1)
        self.assertIn("✖ No backup exists yet", output)
        self.assertEqual(failed_checks(output), ["no SQL dump yet — nothing recoverable if the keyring is lost"])
        self.assertEqual(opened, [])

    def test_complete_dump_directs_operator_to_guarded_restore(self):
        status, output, _ = self.check([gzip.compress(DUMP)])
        self.assertEqual(status, 0)
        self.assertIn("✔ A backup exists that chronicle restore can restore", output)
        self.assertEqual([], failed_checks(output))

    def test_normal_pg_dump_footer_needs_no_rewriting(self):
        dump = DUMP.replace(b"\\unrestrict fixture\n-- PostgreSQL database dump complete\n",
                            b"-- PostgreSQL database dump complete\n\n--\n\n\\unrestrict fixture\n")
        self.assertEqual(self.check([gzip.compress(dump)])[0], 0)

    def test_b5_rejects_invalid_gzip_and_truncated_crc(self):
        for content in (b"fixture-dump\n", gzip.compress(DUMP)[:-3]):
            with self.subTest(content=content):
                status, output, _ = self.check([content])
                self.assertEqual(status, 1)
                self.assertIn("SQL dump failed gzip integrity verification", output)

    def test_b5_rejects_incomplete_empty_or_nonfinal_marker(self):
        for content in (DUMP.replace(b"-- PostgreSQL database dump complete\n", b""), b"", DUMP + b"SELECT 2;\n",
                        DUMP.replace(b"-- PostgreSQL database dump complete\n", b"-- PostgreSQL database dump complete\r\n")):
            with self.subTest(content=content):
                status, output, _ = self.check([gzip.compress(content)])
                self.assertEqual(status, 1)
                self.assertIn("lacks the final PostgreSQL database dump complete marker", output)

    def test_read_failure_is_indeterminate(self):
        with patch.object(Path, "glob", return_value=[Path("unreadable.sql.gz")]), \
             patch("chronicle_ops.dump.gzip.open", side_effect=PermissionError()), patch("sys.stdout", io.StringIO()):
            self.assertEqual(verify_backup("/backups"), 1)

    def test_all_candidates_are_checked_in_stable_order(self):
        complete = gzip.compress(DUMP)
        status, _, opened = self.check([complete, complete])
        self.assertEqual(status, 0)
        self.assertEqual(opened, [Path("/backups/last/0.sql.gz"), Path("/backups/last/1.sql.gz")])
        status, output, _ = self.check([complete, b"bad"])
        self.assertEqual(status, 1)
        self.assertIn("/backups/last/1.sql.gz", output)

    def test_credentials_are_curl_config_escaped_and_line_breaks_rejected(self):
        self.assertEqual(curl_config("user", 'researcher:one"two\\three'),
                         'user = "researcher:one\\"two\\\\three"\n')
        for value in ("one\ntwo", "one\rtwo"):
            with self.assertRaises(ValueError):
                curl_config("user", value)


@dataclass
class VerifyCommandState:
    password: str
    postgres: str
    reviewer: str
    canary: MobileCanaryFixture
    capacity: int
    bind: str = ''
    denied: bool = False
    uploads: int = 0
    calls: list = field(default_factory=list)


class VerifyCredentialsTests(unittest.TestCase):
    def test_backup_restore_verification_uses_the_configured_database(self):
        import os
        from chronicle_ops.verify import verify_configured_backups
        settings = {'COMPOSE_FILE': 'overlays/backups.yml', 'POSTGRES_DB': 'custom', 'BACKUP_SCHEDULE': '@weekly'}
        results = []
        with patch.dict(os.environ, {'CHRONICLE_OPS_BACKUPS': '/fixture/absent-backups'}, clear=True), \
             patch('chronicle_ops.verify.verify_backup_storage', return_value=0), \
             patch('chronicle_ops.verify.enrolled_backup_identity', return_value='123'), \
             patch('chronicle_ops.verify.verified_backup', side_effect=OSError) as check:
            verify_configured_backups(settings, lambda ok, message, **_: results.append((ok, message)))
        check.assert_called_once_with(Path('/fixture/absent-backups'), 'custom', '@weekly', expected_system_identifier='123')
        self.assertIn((False, 'Backup restore verification'), results)

    def test_backup_directory_failures_survive_successful_dump_check(self):
        import os
        import shlex
        import tempfile
        from contextlib import ExitStack
        from chronicle_ops.verify import verify
        from chronicle_ops.dump import publish_backup
        from chronicle_ops.database_identity import store_identity
        with tempfile.TemporaryDirectory() as folder:
            store_identity(folder, '123')
            backups = Path(folder) / 'backups'
            child = backups / 'last'
            child.mkdir(parents=True)
            with gzip.open(child / 'chronicle-dump.sql.gz', 'wb') as output:
                output.write(DUMP)
            publish_backup(child / 'chronicle-dump.sql.gz', 'chronicle', {'system_identifier': '123'})
            settings = dict(COMPOSE_FILE='overlays/backups.yml', ENABLE_ENCRYPTION='false', RATE_LIMIT_RETRY_SLEEP='0')
            for mode, writable, expected in ((0o700, True, 0), (0o755, True, 1), (0o700, False, 1)):
                backups.chmod(mode)
                child.chmod(0o700 if writable else 0o500)
                with self.subTest(mode=mode, writable=writable), ExitStack() as stack:
                    stack.enter_context(patch.dict(os.environ, {'CHRONICLE_OPS_BACKUPS': str(backups)}, clear=True))
                    stack.enter_context(patch('chronicle_ops.verify.read_env', return_value=settings))
                    for name in ('verify_public_surface', 'verify_mobile_bootstrap', 'verify_mobile_rate_limit'):
                        stack.enter_context(patch('chronicle_ops.verify.' + name))
                    stack.enter_context(patch('chronicle_ops.verify.verify_database_privileges', return_value=(0, 'ok')))
                    stack.enter_context(patch('chronicle_ops.verify.verify_backup_storage', return_value=0))
                    stack.enter_context(patch('chronicle_ops.verify.verify_database_storage', return_value=0))
                    stack.enter_context(patch('chronicle_ops.verify.verify_core_network'))
                    stack.enter_context(patch('chronicle_ops.verify.os.access', side_effect=lambda directory, _: writable or directory != child))
                    output = stack.enter_context(patch('sys.stdout', io.StringIO()))
                    self.assertEqual(expected, verify([]), output.getvalue())
                    if mode != 0o700:
                        [repair] = [line for line in output.getvalue().splitlines() if line.startswith('       chmod ')]
                        self.assertEqual(['chmod', '700', str(backups)], shlex.split(repair))

    def test_verify_rejects_changed_lock_identity_before_probing(self):
        import os
        from chronicle_ops.verify import verify
        environment = {"CHRONICLE_OPS_STATE": "/state", "CHRONICLE_OPS_PROJECT": "pilot"}
        for settings in ({"CHRONICLE_STATE_DIR": "/other", "COMPOSE_PROJECT_NAME": "pilot"},
                         {"CHRONICLE_STATE_DIR": "/state", "COMPOSE_PROJECT_NAME": "other"}):
            with self.subTest(settings=settings), patch.dict(os.environ, environment, clear=True), \
                 patch("chronicle_ops.verify.read_env", return_value=settings), \
                 patch("chronicle_ops.verify.curl") as curl, self.assertRaisesRegex(ValueError, "changed"):
                verify([])
            curl.assert_not_called()

    def test_rate_limit_guardrail_and_documented_settings_match_caddy(self):
        import os
        import subprocess
        import tempfile
        from chronicle_ops.envfile import read_env, value
        root = Path(__file__).resolve().parents[2]
        settings = read_env(root / "selfhost/.env.example")
        readme = (root / "selfhost/README.md").read_text()
        zones = re.findall(r"events \{\$(RATE_LIMIT_(?:MOBILE|WEB)_ABUSE_EVENTS):(\d+)\}",
                           (root / "selfhost/caddy/snippets.caddy").read_text())
        self.assertEqual(len(zones), 2)
        from fnmatch import fnmatchcase
        from chronicle_ops.verify import MOBILE_RATE_PROBE
        snippets = (root / "selfhost/caddy/snippets.caddy").read_text()
        quota_paths = re.search(r"\(chronicle_mobile_rate_match\) \{\s*path ([^\n]+)", snippets).group(1).split()
        self.assertTrue(any(fnmatchcase(MOBILE_RATE_PROBE, path) for path in quota_paths), quota_paths)
        for key, default in zones:
            self.assertEqual(value(settings, key), default)
            self.assertIn(key, readme)
        compose = (root / "selfhost/docker-compose.yml").read_text()
        self.assertIsNone(re.search(r"RATE_LIMIT_(?:MOBILE|WEB)_EVENTS", readme + str(settings) + compose))
        source = (root / "tests/security/selfhost-verify-secrets.sh").read_text()
        guard = source.split('/bin/chmod 0755 "${FIXTURE_SELFHOST}/chronicle"\n', 1)[1].split('\nPASSWORD=', 1)[0]
        result = subprocess.run(["bash", "-eu", "-c", 'fail() { echo "$*" >&2; exit 1; };\n' + guard],
                                env=dict(os.environ, ROOT_DIR=str(root)), capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        # The script refuses a run parent in the system temporary directory, which is where
        # tempfile puts one unless an earlier test in the process moved tempfile.tempdir.
        runs = root / "build/operator-test-runs"
        runs.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=runs) as folder:
            result = subprocess.run(["bash", str(root / "tests/security/selfhost-verify-secrets.sh")],
                env=dict(os.environ, SELFHOST_VERIFY_TEST_ROOT=str(Path(folder) / "runs")),
                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def credential_command(self, state: VerifyCommandState, args, **kwargs):
        self.assertTrue(all(secret not in " ".join(args) for secret in (state.password, state.postgres, state.reviewer)))
        for key in ("DASHBOARD_PASSWORD", "POSTGRES_PASSWORD", "CHRONICLE_REVIEWER_ACCESS_SECRET"):
            self.assertNotIn(key, os.environ)
        state.calls.append((args, kwargs))
        url = args[-1]
        for name, request in state.canary.requests.items():
            if url == request['url']:
                response = {'apiKey': state.canary.credential} if name == 'enrollment' else len(request['body'])
                return SimpleNamespace(returncode=0, stdout=json.dumps(response) + '\n200')
        code = "404"
        if url.endswith("/health"):
            code = "204"
        if url.endswith(("/chronicle", "/chronicle/", "/chronicle/survey")):
            code = "200"
        if url.startswith("https://" + state.bind + ":") and url.endswith("/chronicle/api/web/study"):
            code = "403" if state.denied else "401"
        if "participant/reviewer/enroll" in url:
            code = "401"
        if url.endswith("/chronicle/v4/mobile/reviewer-enrollment"):
            code = "200" if state.reviewer in (kwargs.get("input") or "") else "401"
        if url.endswith("/chronicle/v4/study/x/participant/x/enrollment-preview"):
            state.uploads += 1
            code = "401" if state.uploads <= state.capacity else "429"
        if url.endswith("/chronicle/v3/auth/dashboard-login"):
            self.assertIn('data-binary = ', kwargs["input"])
            code = "200" if state.password in kwargs["input"] else "401"
        if url.endswith("/chronicle/v3/auth/session") and "--cookie" in args:
            code = "200"
        output = code
        if "-sI" in args:
            output = "WWW-Authenticate: Basic realm=chronicle\r\n"
        if "--cookie" in args or "--cookie-jar" in args:
            # Like the backend, each answer sets a fresh CSRF cookie and returns that token.
            csrf = "fixture-" + url.rsplit("/", 1)[1]
            if "--cookie-jar" in args:
                Path(args[args.index("--cookie-jar") + 1]).write_text(
                    "# Netscape HTTP Cookie File\n127.0.0.1\tFALSE\t/chronicle\tTRUE\t0\tol_csrf_token\t" + csrf + "\n")
            output = '{"authenticated": ' + str(code == '200').lower() + ', "csrfToken": "' + csrf + '"}\n' + code
        elif "-w" in args:
            fmt = args[args.index("-w") + 1]
            if "url_effective" in fmt:
                output = f"200|{url.rsplit('/', 1)[0]}/chronicle/reviewer|128"
            elif "size_download" in fmt:
                output = code + " 128"
        if url == "http://example.test/health":
            output = "HTTP/1.1 308\r\nLocation: https://example.test/health\r\n\r\n\n308"
        return SimpleNamespace(returncode=0, stdout=output)

    def test_real_verify_keeps_credentials_in_stdin_and_proves_session(self):
        import os
        from types import SimpleNamespace
        from chronicle_ops.verify import verify
        password, postgres, reviewer = "dashboard-sentinel", "postgres-sentinel", "reviewer-sentinel"
        settings = {"DOMAIN": "example.test", "POSTGRES_PASSWORD": postgres,
                    "CHRONICLE_INTERNAL_WEB_SECRET": "synthetic-update-verifier",
                    "HTTP_BIND": "10.0.0.5", "CADDY_TRUSTED_PROXIES": "127.0.0.1/32",
                    "CHRONICLE_REVIEWER_ACCESS_ENABLED": "true", "CHRONICLE_REVIEWER_ACCESS_SECRET": reviewer,
                    "RATE_LIMIT_RETRY_SLEEP": "0"}
        # F5 SNAT admits this whole probe at the edge. The backend's bucket for failed
        # unauthenticated attempts must be exhausted instead; derive it from the shipped configuration.
        config = (Path(__file__).resolve().parents[2] / "chronicle-server/src/main/resources/rate-limit.yaml").read_text()
        capacity = int(int(re.search(r"^auth-requests-per-minute: (\d+)$", config, re.M)[1]) *
                       float(re.search(r"^burst-capacity-multiplier: ([\d.]+)$", config, re.M)[1]))
        import tempfile
        from selfhost_fixture import mobile_canary_fixture
        from chronicle_ops.mobile_canary import CANARY_FILE_SETTING
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        canary = mobile_canary_fixture(folder.name, 'https://example.test')
        settings[CANARY_FILE_SETTING] = str(canary.path)
        original_stat = Path.stat
        state = VerifyCommandState(password=password, postgres=postgres, reviewer=reviewer, canary=canary, capacity=capacity)
        calls = state.calls
        def database(*args, **kwargs):
            if "postgres" in args:
                self.assertTrue(kwargs["input"].startswith(postgres + "\0"))
                return SimpleNamespace(returncode=0, stdout="0" if "<>" in kwargs["input"] else "7")
            return SimpleNamespace(returncode=0, stdout="")
        environment = {"DASHBOARD_PASSWORD": password,
                       "CHRONICLE_OPS_TLS_MODE": "own-tls", "CHRONICLE_OPS_EXPOSURE": "internal",
                       "CHRONICLE_OPS_BACKUPS": "/backups", "DOMAIN": "stale.test",
                       "CHRONICLE_PUBLIC_BASE_URL": "https://stale.test", "ENABLE_ENCRYPTION": "false",
                       "COMPOSE_FILE": "docker-compose.yml"}
        for mode, bind, denied, expected in (("own-tls", "127.0.0.1", False, 0),
                                           ("behind-proxy", "127.0.0.1", False, 0),
                                           ("own-tls", "127.0.0.1", True, 1),
                                           ("own-tls", "10.0.0.5", True, 0)):
            environment["CHRONICLE_OPS_TLS_MODE"] = mode
            settings["INTERNAL_BIND"] = bind
            settings["COMPOSE_FILE"] = f"docker-compose.yml:overlays/mode-{mode}-internal.yml:overlays/backups.yml"
            calls.clear()
            state.uploads = 0
            state.bind, state.denied = bind, denied
            with self.subTest(mode=mode), patch.dict(os.environ, environment, clear=True), \
                 patch("chronicle_ops.verify.read_env", return_value=settings), \
                 patch("chronicle_ops.verify.dashboard_ca", return_value=Path("/tls/dashboard-cert.pem")), \
                 patch("chronicle_ops.verify.run", side_effect=partial(self.credential_command, state)), patch("chronicle_ops.verify.compose", side_effect=database), \
                 patch("chronicle_ops.verify.verify_backup", return_value=0), \
                 patch("chronicle_ops.verify.verify_database_privileges", return_value=(0, "Privileges verified")), \
                 patch("chronicle_ops.verify.verify_backup_storage", return_value=0), patch("chronicle_ops.verify.time.sleep"), \
                 patch("chronicle_ops.verify.verify_database_storage", return_value=0), patch("chronicle_ops.verify.verify_core_network"), \
                 patch.object(Path, "is_dir", return_value=True), patch.object(Path, "is_file", return_value=True), \
                 patch.object(Path, "iterdir", return_value=[]), patch("chronicle_ops.verify.os.access", return_value=True), patch.object(Path, "stat", lambda path, *a, **kw: original_stat(path, *a, **kw) if path == canary.path else SimpleNamespace(st_mode=0o40700, st_size=1)), \
                 patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(verify([]), expected, output.getvalue())
                self.assertGreater(state.uploads, capacity)
                self.assertIn("Encryption of the stored study data", output.getvalue())
                self.assertEqual(os.environ["COMPOSE_FILE"], settings["COMPOSE_FILE"])
                self.assertNotIn(password, output.getvalue())
                # Upgrade acceptance runs verify after the rollback dump: a minted invitation would outlive it.
                self.assertEqual([], [args for args, kwargs in calls if reviewer in (kwargs.get("input") or "")])
                if not denied:
                    self.assertIn("Signing in with the dashboard password works", output.getvalue())
                if denied and bind == "127.0.0.1":
                    # This host's own request was refused at the source allowlist: nothing was answered.
                    self.assertNotIn("answered without an app session", output.getvalue())
                    self.assertIn("dashboard API was refused by the source allowlist before the app session check (403)",
                                  output.getvalue())
                authenticated = [kwargs["input"] for _, kwargs in calls if password in (kwargs.get("input") or "")]
                self.assertEqual(len(authenticated), 0 if denied and bind != "127.0.0.1" else 1)
                self.assertNotIn("tests/deployment/", output.getvalue())
                if mode == "behind-proxy":
                    self.assertIn("These checks ran from this computer", output.getvalue())
                    self.assertTrue(any(args[-1] == "https://example.test/health" for args, _ in calls))

    def test_real_verify_runs_every_probe_while_update_ingress_is_closed(self):
        from chronicle_ops.ingress import VERIFY_HEADER, VERIFY_SCHEME
        original = self.credential_command
        def checked(state, args, **kwargs):
            self.assertIn(VERIFY_HEADER + ': ' + VERIFY_SCHEME + ' synthetic-update-verifier', kwargs.get('input') or '')
            self.assertNotIn('synthetic-update-verifier', str(args))
            return original(state, args, **kwargs)
        with patch('chronicle_ops.ingress.fence_path', return_value=SimpleNamespace(exists=lambda: True)), \
             patch.object(self, 'credential_command', checked):
            self.test_real_verify_keeps_credentials_in_stdin_and_proves_session()



class VerifyMessagesTests(unittest.TestCase):
    def test_probe_classification_names_a_forbidden_answer_apart_from_acceptance(self):
        from chronicle_ops.verify import ProbeStatus, probe_status, report_refusal
        for code, refused, expected in (("401", ("401",), ProbeStatus.REFUSED), ("403", ("401", "403"), ProbeStatus.REFUSED),
                                        ("403", ("401",), ProbeStatus.FORBIDDEN), ("429", ("401",), ProbeStatus.RATE_LIMITED),
                                        ("000", ("401",), ProbeStatus.UNREACHABLE), ("502", ("401",), ProbeStatus.SERVER_ERROR),
                                        ("200", ("401",), ProbeStatus.ACCEPTED)):
            with self.subTest(code=code, refused=refused):
                self.assertIs(expected, probe_status(code, refused))
        reports = []
        report_refusal(lambda ok, text, **_: reports.append((ok, text)), "dashboard API", "403", None, ("401",),
                       "requires an app session", "answered without an app session", say="verify.internal.session")
        self.assertEqual([(False, "dashboard API was refused by the source allowlist before the app session check (403)")], reports)

    def test_operator_verification_never_replays_a_mutating_mobile_canary(self):
        from chronicle_ops.mobile_canary import CANARY_FILE_SETTING
        from chronicle_ops.verify import verify_mobile_bootstrap
        for recipe in ('', '/private/fixture-recipe'):
            with self.subTest(recipe=recipe), patch('chronicle_ops.verify.curl', return_value=(0, '403')), \
                 patch('chronicle_ops.verify.send_canary') as replay, patch('sys.stdout', io.StringIO()) as output:
                verify_mobile_bootstrap({CANARY_FILE_SETTING: recipe}, 'https://fixture.invalid', lambda *_args, **_: None)
                replay.assert_not_called()
                self.assertIn('release smoke', output.getvalue())

    def test_rate_limited_anonymous_probes_are_inconclusive_with_the_servers_retry_action(self):
        from chronicle_ops.verify import verify_mobile_bootstrap
        for retry_after, action in (('37', 'after 37 s'), ('0', 'after 0 s'),
                                    ('Sun, 01 Nov 2026 12:00:00 GMT', 'after 2026-11-01T12:00:00+00:00'),
                                    (None, 'wait for the rate-limit window'), ('garbage', 'wait for the rate-limit window')):
            def curl(url, *args, **kwargs):
                # Answers like curl itself: -D - prints the response headers, then the -w format.
                limited = url.endswith(('/settings/collection/android', '/settings/collection/ios',
                                        '/participant/reviewer/enroll', '/mobile/reviewer-enrollment'))
                code = '429' if limited else '404'
                headers = f'HTTP/1.1 {code}\r\n' + (f'Retry-After: {retry_after}\r\n' if limited and retry_after else '') + '\r\n'
                fmt = args[args.index('-w') + 1] if '-w' in args else ''
                if 'url_effective' in fmt:
                    return 0, '200|https://fixture.invalid/chronicle/reviewer|128'
                dumped = '-D' in args and args[args.index('-D') + 1] == '-'
                return 0, ((headers if dumped else '') + fmt.replace('%{http_code}', code).replace('%{size_download}', '128')).rstrip('\n')
            reports = []
            with self.subTest(retry_after=retry_after), patch('chronicle_ops.verify.curl', curl), patch('sys.stdout', io.StringIO()):
                verify_mobile_bootstrap({}, 'https://fixture.invalid', lambda ok, message, **_: reports.append((ok, message)))
                probes = [(ok, message) for ok, message in reports
                          if any(subject in message for subject in ('collection settings', 'one-time code', 'reviewer route'))]
                self.assertEqual(4, len(probes), reports)
                for ok, message in probes:
                    self.assertFalse(ok, message)
                    self.assertIn('rate limited', message)
                    self.assertIn(action, message)
                    self.assertNotIn('accepted', message)
                    self.assertNotIn('not refused', message)

    def test_database_privileges_cli_distinguishes_unavailable_from_violation(self):
        import subprocess
        from types import SimpleNamespace
        from chronicle_ops.__main__ import main
        from chronicle_ops.verify import DATABASE_PRIVILEGES_UNAVAILABLE, DATABASE_PRIVILEGES_VIOLATION
        for container, answer, error, expected in (
            ('postgres-id', 't', None, 0),
            ('postgres-id', 'f', None, DATABASE_PRIVILEGES_VIOLATION),
            ('', 't', None, DATABASE_PRIVILEGES_UNAVAILABLE),
            ('postgres-id', '', None, DATABASE_PRIVILEGES_UNAVAILABLE),
            ('postgres-id', 'malformed', None, DATABASE_PRIVILEGES_UNAVAILABLE),
            ('postgres-id', '', subprocess.CalledProcessError(1, 'psql'), DATABASE_PRIVILEGES_UNAVAILABLE),
            ('postgres-id', '', subprocess.TimeoutExpired('psql', 10), DATABASE_PRIVILEGES_UNAVAILABLE),
            ('postgres-id', '', PermissionError('query unavailable'), DATABASE_PRIVILEGES_UNAVAILABLE),
        ):
            with self.subTest(container=container, answer=answer, error=error), \
                 patch('chronicle_ops.__main__.signal.signal'), \
                 patch('chronicle_ops.verify.compose', return_value=SimpleNamespace(stdout=container)), \
                 patch('chronicle_ops.verify.postgres_sql', return_value=answer, side_effect=error) as query, \
                 patch('sys.stdout', new_callable=io.StringIO) as output:
                self.assertEqual(main(['database-privileges']), expected)
                shown = output.getvalue()
                self.assertEqual('preserves ACLs' in shown, expected == DATABASE_PRIVILEGES_VIOLATION)
                if expected == DATABASE_PRIVILEGES_UNAVAILABLE:
                    self.assertIn('Could not check database privileges', shown)
                    self.assertIn('Restore database connectivity and rerun doctor', shown)
                if not container:
                    query.assert_not_called()
        with patch('chronicle_ops.verify.compose', side_effect=subprocess.CalledProcessError(1, 'docker')), \
             patch('chronicle_ops.__main__.signal.signal'), patch('sys.stdout', io.StringIO()) as output:
            self.assertEqual(main(['database-privileges']), DATABASE_PRIVILEGES_UNAVAILABLE)
            self.assertIn('Could not check database privileges', output.getvalue())

    def test_public_acceptance_distinguishes_readiness_transport_and_http_response(self):
        from chronicle_ops.verify import verify_public_origin
        for replies, expected, message in (
            ([(0, '204'), (0, '200')], 0, ''),
            ([(0, '503')], 1, 'HTTPS responded, but Chronicle is not ready (503)'),
            ([(60, '000')], 1, 'check DNS, LB routing and released-client TLS trust'),
            ([(28, '503')], 1, 'Could not complete public HTTPS /health (curl exit 28)'),
            ([(0, '401')], 1, 'responded with HTTP 401 (expected 204)'),
            ([(0, '204'), (0, '500')], 1, 'responded with HTTP 500 (expected 200)'),
        ):
            with self.subTest(replies=replies), patch('chronicle_ops.verify.curl', side_effect=replies), \
                 patch('sys.stderr', new_callable=io.StringIO) as output:
                self.assertEqual(verify_public_origin('https://example.test'), expected)
                self.assertIn(message, output.getvalue())
                if replies == [(0, '503')]:
                    self.assertIn('Inspect backend, database and encryption health', output.getvalue())
                    self.assertNotIn('DNS', output.getvalue())

    def check_storage(self, queries, keyring=True, keyring_size=1, backup_status=0, privileges=(0, 'Privileges verified'),
                      backup_storage_status=0, database_storage_status=0, private_route_status='404'):
        import os
        from types import SimpleNamespace
        from chronicle_ops.verify import verify
        settings = {'DOMAIN': 'example.test', 'COMPOSE_FILE': 'docker-compose.yml:overlays/backups.yml',
                    'RATE_LIMIT_MOBILE_ABUSE_EVENTS': '1', 'RATE_LIMIT_RETRY_SLEEP': '0'}
        uploads = 0
        def curl(url, *args, **kwargs):
            nonlocal uploads
            if url.endswith('/health'):
                code = '204'
            elif url.endswith('/chronicle/v4/study/x/participant/x/enrollment-preview'):
                uploads += 1
                code = '401' if uploads == 1 else '429'
            elif url.endswith(('/enroll', '/reviewer-enrollment')):
                code = '401'
            elif url.endswith('/reviewer'):
                return 0, '200|https://example.test/chronicle/reviewer|128'
            elif url.endswith(('/chronicle', '/chronicle/', '/chronicle/survey', '/DataCollection')):
                code = '200'
            elif url.endswith('/.git/config'):
                code = private_route_status
            else:
                code = '404'
            return 0, code + (' 128' if '%{http_code} %{size_download}' in args else '')
        replies = [query if isinstance(query, BaseException) else SimpleNamespace(returncode=query[0], stdout=query[1])
                   for query in queries]
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        if keyring:
            path = Path(folder.name) / 'keyring' / 'chronicle-keyring.per'
            path.parent.mkdir()
            path.write_bytes(bytes(keyring_size))
        database = Path(folder.name) / 'database'
        database.mkdir()
        def storage(device, **_kwargs):
            if device[0] in ('findmnt', 'df'):
                status = database_storage_status if Path(device[-1]) == database.resolve() else backup_storage_status
                return SimpleNamespace(returncode=status, stdout='/dev/fixture')
            if device[0] == 'diskutil':
                return SimpleNamespace(returncode=0, stdout='<?xml version="1.0"?><plist version="1.0">'
                                       '<dict><key>Encrypted</key><true/></dict></plist>')
            self.assertEqual('lsblk', device[0])
            return SimpleNamespace(returncode=0, stdout='{"blockdevices": [{"type": "crypt"}]}')
        from chronicle_ops.database_identity import store_identity
        store_identity(folder.name, '123')
        settings.update(CHRONICLE_STATE_DIR=folder.name, COMPOSE_PROJECT_NAME='fixture')
        with patch.dict(os.environ, {'CHRONICLE_OPS_BACKUPS': folder.name, 'CHRONICLE_OPS_STATE': folder.name,
                                      'CHRONICLE_OPS_PROJECT': 'fixture'}, clear=True), \
             patch('chronicle_ops.verify.read_env', return_value=settings), patch('chronicle_ops.verify.curl', curl), \
             patch('chronicle_ops.verify.compose', side_effect=replies), \
             patch('chronicle_ops.verify.verify_database_privileges', return_value=privileges), \
             patch('chronicle_ops.verify.verified_backup', side_effect=OSError('backup missing') if backup_status else None), \
             patch('chronicle_ops.verify.verify_mobile_bootstrap'), \
             patch('chronicle_ops.verify.run', side_effect=storage), \
             patch('chronicle_ops.verify.database_volume_path', return_value=database), \
             patch('chronicle_ops.verify.verify_core_network'), \
             patch('sys.stdout', new_callable=io.StringIO) as output:
            status = verify([])
        return status, output.getvalue()

    def test_encryption_reports_only_successful_query_counts(self):
        import subprocess
        for queries in ([(1, '')], [(0, '7'), (1, '')], [(0, '')], [(0, '7'), (0, 'garbled')],
                        [PermissionError('query unavailable')], [subprocess.TimeoutExpired('psql', 10)]):
            with self.subTest(queries=queries):
                status, output = self.check_storage(queries)
                self.assertEqual(status, 1)
                self.assertIn('Could not verify table encryption. Check the PostgreSQL query failure.', output)
                self.assertNotIn('table(s) still on plain heap', output)
                self.assertNotIn('tables are encrypted', output)
        for enc, plain, expected, message in (('7', '0', 0, 'Every table of the study\'s data is stored encrypted (7 tables)'),
                                              ('7', '3', 1, '3 table(s) still on plain heap'),
                                              ('0', '0', 1, 'No encrypted public tables were found')):
            with self.subTest(enc=enc, plain=plain):
                status, output = self.check_storage([(0, enc), (0, plain)])
                self.assertEqual(status, expected)
                self.assertIn(message, output)

    def test_missing_or_empty_backup_keyring_does_not_claim_a_remount_failure(self):
        for present, size in ((False, 1), (True, 0)):
            with self.subTest(present=present, size=size):
                status, output = self.check_storage([(0, '7'), (0, '0')], keyring=present, keyring_size=size)
                self.assertEqual(status, 1)
                self.assertIn('The backup keyring copy is missing or empty. Check keyring backup creation', output)
                self.assertNotIn('remounted', output)

    def test_final_verdict_covers_storage_privilege_and_backup_failures(self):
        from chronicle_ops.verify import DATABASE_PRIVILEGES_VIOLATION
        for overrides in ({'backup_status': 1}, {'privileges': (DATABASE_PRIVILEGES_VIOLATION, 'Privilege violation')},
                          {'keyring': False}, {'backup_storage_status': 1}, {'database_storage_status': 1}):
            with self.subTest(overrides=overrides):
                status, output = self.check_storage([(0, '7'), (0, '0')], **overrides)
                self.assertEqual(status, 1)
                self.assertIn('Some checks did not pass', output)
                self.assertNotIn('A protected address returned a success response', output)
                self.assertTrue(failed_checks(output), output)

    def test_a_protected_route_failure_only_reports_exposure_on_success(self):
        for answer, title in (('200', 'A protected address returned a success response'),
                              ('401', 'Some checks did not pass'), ('500', 'Some checks did not pass')):
            with self.subTest(answer=answer):
                status, output = self.check_storage([(0, '7'), (0, '0')], private_route_status=answer)
                self.assertEqual(1, status)
                self.assertIn(title, output)
                self.assertEqual([f'{answer} /.git/config (expected 404) private deployment file blocked'],
                                 failed_checks(output))


class RedirectTests(unittest.TestCase):
    def test_exact_redirect_target_status_and_deadlines(self):
        from types import SimpleNamespace
        from chronicle_ops.verify import check_proxy_http_redirect
        expected = "https://example.test/health"
        for code, location, result in (("308", expected, "308"), ("301", "https://other.test/health", None), ("200", expected, None)):
            with self.subTest(code=code, location=location), \
                 patch("chronicle_ops.verify.run", return_value=SimpleNamespace(returncode=0, stdout=f"HTTP/1.1 {code}\r\nLocation: {location}\r\n\r\n\n{code}")) as call:
                self.assertEqual(check_proxy_http_redirect("http://example.test/health", expected), result)
                args = call.call_args.args[0]
                self.assertEqual(args[args.index("--connect-timeout") + 1], "5")
                self.assertEqual(args[args.index("--max-time") + 1], "10")
                self.assertNotIn("-L", args)
                self.assertNotIn("--location", args)
        with patch("chronicle_ops.verify.run", return_value=SimpleNamespace(returncode=28, stdout=f"Location: {expected}\n308")):
            self.assertIsNone(check_proxy_http_redirect("http://example.test/health", expected))


class BackupFootprintTests(unittest.TestCase):
    RETENTION = dict(BACKUP_KEEP_DAYS='1', BACKUP_KEEP_WEEKS='1', BACKUP_KEEP_MONTHS='1', MIN_FREE_DISK_GIB='1')

    def footprint(self, settings, free, dump=b'x' * 1000, dump_size=None):
        import tempfile
        from chronicle_ops.verify import backup_footprint
        with tempfile.TemporaryDirectory() as folder:
            if dump is not None:
                (Path(folder) / 'last').mkdir()
                (Path(folder) / 'last/chronicle-20260101-000000.sql.gz').write_bytes(dump)
            disk = SimpleNamespace(f_bavail=free, f_frsize=1)
            with patch('chronicle_ops.verify.os.statvfs', return_value=disk):
                return backup_footprint(settings, folder, dump_size)

    def test_finite_retention_must_fit_above_the_free_space_floor(self):
        gib = 1024 ** 3
        # Four dumps (three tiers plus the newest) of 1000 bytes; one already exists.
        _, status, message, _ = self.footprint(self.RETENTION, gib + 3000)
        self.assertEqual('ok', status, message)
        self.assertIn('4 dumps', message)
        _, status, message, action = self.footprint(self.RETENTION, gib + 2999)
        self.assertEqual('warn', status, message)
        self.assertIn('./chronicle setup', action)

    def test_keep_all_warns_only_when_the_next_dump_would_cross_the_floor(self):
        gib = 1024 ** 3
        settings = dict(self.RETENTION, BACKUP_KEEP_WEEKS='all')
        _, status, message, _ = self.footprint(settings, gib + 1000)
        self.assertEqual('ok', status, message)
        self.assertIn('keeps every', message)
        _, status, message, _ = self.footprint(settings, gib + 999)
        self.assertEqual('warn', status, message)

    def test_no_dump_yet_and_unchosen_retention_are_reported(self):
        _, status, message, _ = self.footprint(self.RETENTION, 10 ** 12, dump=None)
        self.assertEqual(('ok', True), (status, 'first backup' in message), message)
        _, status, message, action = self.footprint({'MIN_FREE_DISK_GIB': '1'}, 10 ** 12)
        self.assertEqual('warn', status, message)
        self.assertIn('./chronicle setup', action)

    def test_footprint_ignores_backups_for_a_database_with_the_same_prefix(self):
        from chronicle_ops.verify import backup_footprint
        with tempfile.TemporaryDirectory() as folder:
            last = Path(folder) / 'last'
            last.mkdir()
            (last / 'chronicle-pilot-20260101-000000.sql.gz').write_bytes(b'other database')
            _, status, message, _ = backup_footprint(self.RETENTION, folder)
            self.assertEqual('ok', status, message)
            self.assertIn('first backup', message)

    def test_the_database_estimate_stands_in_for_a_missing_dump(self):
        gib = 1024 ** 3
        _, status, message, _ = self.footprint(self.RETENTION, gib + 4000, dump=None, dump_size=1000)
        self.assertEqual('ok', status, message)
        _, status, message, _ = self.footprint(self.RETENTION, gib + 3999, dump=None, dump_size=1000)
        self.assertEqual('warn', status, message)


class VerifyTransportTests(unittest.TestCase):
    """verify probes the local listener itself: an inherited proxy must not answer, and the
    dashboard listener must prove the identity cert-init issued it."""

    def dashboard_chain(self, folder):
        tls = Path(folder) / 'tls'
        tls.mkdir(parents=True)
        result = run_cert_init(tls, timeout=30)
        self.assertEqual(0, result.returncode, result.stderr)
        return tls

    def listener(self, handler, tls=None):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.addCleanup(server.server_close)
        if tls is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(tls / 'dashboard-cert.pem', tls / 'dashboard-key.pem')
            server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return server

    def test_dashboard_probe_bypasses_an_inherited_proxy_and_rejects_a_foreign_certificate(self):
        from chronicle_ops.verify import curl
        proxied = []

        class Health(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(204 if self.path == '/health' else 404)
                self.end_headers()

            def log_message(self, *args):
                pass

        class HostileProxy(Health):
            def do_GET(self):
                proxied.append(self.path)
                self.send_response(204)
                self.end_headers()

            do_CONNECT = do_GET

        with tempfile.TemporaryDirectory() as folder:
            deployed = self.dashboard_chain(Path(folder) / 'deployed')
            foreign = self.dashboard_chain(Path(folder) / 'foreign')
            server = self.listener(Health, deployed)
            proxy = 'http://127.0.0.1:%d' % self.listener(HostileProxy).server_address[1]
            state = Path(folder) / 'state'
            state.mkdir()
            (state / '.env').write_text('INTERNAL_BIND=127.0.0.1\nINTERNAL_PORT=%d\n' % server.server_address[1])
            origin = 'https://127.0.0.1:%d' % server.server_address[1]
            environment = {name: proxy for name in ('HTTP_PROXY', 'http_proxy', 'HTTPS_PROXY', 'https_proxy', 'ALL_PROXY', 'all_proxy')}
            # An empty home: real curl must not read the account's .curlrc (noproxy or insecure would mask the checks).
            home = Path(folder) / 'home'
            home.mkdir()
            environment.update(PATH=os.environ['PATH'], CHRONICLE_OPS_STATE=str(state), HOME=str(home),
                               CURL_HOME=str(home), XDG_CONFIG_HOME=str(home))
            for trusted, expected in ((deployed, (0, '204')), (foreign, None)):
                (state / 'tls').mkdir(exist_ok=True)
                for name in ('dashboard-ca.crt', 'dashboard-cert.pem'):
                    shutil.copyfile(trusted / name, state / 'tls' / name)
                with self.subTest(trusted=trusted.parent.name), patch.dict(os.environ, environment, clear=True), \
                        patch('chronicle_ops.verify.Path.cwd', return_value=state):
                    status, code = curl(origin + '/health', '-o', '/dev/null', '-w', '%{http_code}')
                    if expected is None:
                        # curl 60: the listener's certificate does not chain to the recorded dashboard CA.
                        self.assertEqual(60, status, code)
                    else:
                        self.assertEqual(expected, (status, code))
                    self.assertEqual([], proxied)


class OperatorProbeTests(unittest.TestCase):
    """Doctor and verify probes against fake Compose/curl answers, one real failure each."""

    def test_dashboard_password_comes_from_one_stdin_line_or_the_terminal(self):
        from chronicle_ops.ui import OperatorError
        from chronicle_ops.verify import verification_password
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        def ask(stdin, environment=None, tty=False):
            stream = io.StringIO(stdin)
            stream.isatty = lambda: tty
            with patch.dict(os.environ, environment or {}), patch('sys.stdin', stream), \
                 patch('chronicle_ops.verify.getpass.getpass', return_value='typed at the prompt') as prompt:
                try:
                    return verification_password(['--dashboard-password']), prompt.called, 'DASHBOARD_PASSWORD' in os.environ
                except OperatorError as error:
                    return error.message_id, prompt.called, 'DASHBOARD_PASSWORD' in os.environ
        os.environ.pop('DASHBOARD_PASSWORD', None)
        self.assertEqual(('fixture-🔐', False, False), ask('fixture-🔐\nsecond line\n'))
        self.assertEqual(('typed at the prompt', True, False), ask('', tty=True))
        self.assertEqual(('verify.password.missing', False, False), ask(''))
        self.assertEqual(('verify.password.empty', False, False), ask('\n'))
        self.assertEqual(('verify.password.both', False, False),
                         ask('piped\n', {'DASHBOARD_PASSWORD': 'from environment'}))
        with patch.dict(os.environ, DASHBOARD_PASSWORD='from environment'):
            self.assertEqual('from environment', verification_password([]))
            self.assertNotIn('DASHBOARD_PASSWORD', os.environ)

    def test_rate_limited_surface_probe_retries_before_reporting(self):
        from chronicle_ops.verify import surface_probe
        for answers, expected in ((['429', '429', '404'], (True, '404 /chronicle/v3/auth/session ')),
                                  (['429'] * 4, (False, '429 /chronicle/v3/auth/session was rate limited, so the answer is '
                                                        'unproven; wait for the rate-limit window to pass, then rerun ./chronicle verify '))):
            reports, replies = [], iter(answers)
            with self.subTest(answers=answers), patch('chronicle_ops.verify.curl', side_effect=lambda *_a, **_k: (0, next(replies))), \
                 patch('chronicle_ops.verify.time.sleep') as wait:
                surface_probe('https://estudio.example.cl', 7, lambda ok, message, **_: reports.append((ok, message)))(
                    '/chronicle/v3/auth/session', ('404',))
                self.assertEqual([expected], reports)
                self.assertEqual([7] * (len(answers) - (answers[-1] != '429')), [call.args[0] for call in wait.call_args_list])

    def test_correct_dashboard_password_is_retried_through_a_login_rate_limit(self):
        from chronicle_ops.verify import verify_internal_surface
        reports = []
        sessions = iter([(False, '401'), (False, '429'), (True, '200')])
        clock = iter([0, 10, 20])
        with patch('chronicle_ops.verify.curl', return_value=(0, '')), \
             patch('chronicle_ops.verify.anonymous_request', return_value=('401', None)), \
             patch('chronicle_ops.verify.dashboard_session', side_effect=lambda *_: next(sessions)), \
             patch('chronicle_ops.verify.compose', return_value=SimpleNamespace(returncode=0)), \
             patch('chronicle_ops.verify.time.monotonic', side_effect=lambda: next(clock)), \
             patch('chronicle_ops.verify.time.sleep') as wait, patch('sys.stdout', io.StringIO()):
            verify_internal_surface({'INTERNAL_BIND': '127.0.0.1'}, 'correct password', lambda ok, message, **_: reports.append((ok, message)),
                                    lambda *_args, **_kwargs: None)
        self.assertEqual((True, 'backend issued an authenticated dashboard session and accepted its cookie'), reports[-1])
        self.assertIn((True, 'wrong dashboard password is rejected (401)'), reports)
        wait.assert_called_once_with(15)

    def test_wrong_password_needs_an_authenticated_session_to_confirm_exposure(self):
        from chronicle_ops.verify import reporter, verify_internal_surface

        for authenticated in (False, True):
            with self.subTest(authenticated=authenticated), \
                 patch('chronicle_ops.verify.curl', return_value=(0, '')), \
                 patch('chronicle_ops.verify.anonymous_request', return_value=('401', None)), \
                 patch('chronicle_ops.verify.dashboard_session', return_value=(authenticated, '200')), \
                 patch('chronicle_ops.verify.compose', return_value=SimpleNamespace(returncode=0)), \
                 patch('sys.stdout', new_callable=io.StringIO) as output:
                report, failed, exposed = reporter()
                verify_internal_surface({}, '', report, lambda *_args: None)
                self.assertTrue(failed())
                self.assertEqual(authenticated, exposed())
                self.assertEqual(['wrong dashboard password was not rejected (200)'], failed_checks(output.getvalue()))

    def test_settings_server_error_is_reported_as_such(self):
        from chronicle_ops.verify import verify_mobile_bootstrap
        def curl(url, *args, **_kwargs):
            fmt = args[args.index('-w') + 1] if '-w' in args else ''
            if 'url_effective' in fmt:
                return 0, '200|https://estudio.example.cl/chronicle/reviewer|128'
            return 0, '502' if url.endswith('/settings/collection/android') else '401'
        reports = []
        with patch('chronicle_ops.verify.curl', curl), patch('sys.stdout', io.StringIO()):
            verify_mobile_bootstrap({}, 'https://estudio.example.cl', lambda ok, message, **_: reports.append((ok, message)))
        self.assertIn((False, 'public Android collection settings returned a server error (502)'), reports)

    def test_enrollment_checks_the_missing_code_after_android_build_validation(self):
        from chronicle_ops.release import ANDROID_COMPATIBILITY
        from chronicle_ops.verify import verify_mobile_bootstrap
        for status, expected in (('400', False), ('401', True), ('403', True), ('200', False)):
            with self.subTest(status=status), patch('chronicle_ops.verify.curl', return_value=(0, status)) as curl, \
                 patch('sys.stdout', io.StringIO()):
                reports = []
                verify_mobile_bootstrap({}, 'https://fixture.invalid',
                                        lambda ok, message, **_: reports.append((ok, message)))
                request, = [call.args for call in curl.call_args_list if call.args[0].endswith('/enroll')]
                headers = [request[i + 1] for i, arg in enumerate(request) if arg == '-H']
                self.assertEqual([h for h in headers if h.lower().startswith('x-chronicle-app-build:')],
                                 [f"X-Chronicle-App-Build: android/{ANDROID_COMPATIBILITY['minimum_version_code']}"])
                self.assertFalse(any('enrollment-code' in h.lower() for h in headers))
                self.assertEqual([expected], [ok for ok, message in reports if 'one-time code' in message])

    def test_each_platforms_public_collection_settings_route_is_probed_without_a_credential(self):
        # The per-platform sources release serves a device's settings only at settings/collection/{android,ios}; the
        # researcher route settings/type/DataCollection needs a session, so a probe of it fails every verification
        # (V11 rollback drill, 2026-12-04: the plain update to the V11 build rolled back on this probe's 401).
        from chronicle_ops.verify import verify_mobile_bootstrap
        asked = []
        def curl(url, *args, **_kwargs):
            asked.append(url)
            fmt = args[args.index('-w') + 1] if '-w' in args else ''
            if 'url_effective' in fmt:
                return 0, '200|https://estudio.example.cl/chronicle/reviewer|128'
            return 0, '404' if url.endswith(('/settings/collection/android', '/settings/collection/ios')) else '401'
        reports = []
        with patch('chronicle_ops.verify.curl', curl), patch('sys.stdout', io.StringIO()):
            verify_mobile_bootstrap({}, 'https://estudio.example.cl', lambda ok, message, **_: reports.append((ok, message)))
        self.assertIn((True, 'public Android collection settings are reachable (404)'), reports)
        self.assertIn((True, 'public iOS collection settings are reachable (404)'), reports)
        self.assertFalse([url for url in asked if '/settings/type/' in url], asked)
        refused = [(ok, message) for ok, message in reports if 'collection settings' in message and not ok]
        self.assertEqual([], refused)

    def test_behind_proxy_http_must_redirect_to_the_canonical_https_health_url(self):
        from chronicle_ops.env_migration import DeploymentMode
        from chronicle_ops.verify import verify_proxy_surface
        for external, location, http, expected in (
                ('https://estudio.example.cl/', 'https://estudio.example.cl/health', 'http://estudio.example.cl/health',
                 (True, '308 redirects to the canonical HTTPS health URL (https://estudio.example.cl/health)')),
                ('https://[2001:db8::7]', 'https://[2001:db8::7]/health', 'http://[2001:db8::7]/health',
                 (True, '308 redirects to the canonical HTTPS health URL (https://[2001:db8::7]/health)')),
                ('https://estudio.example.cl', 'https://other.example.cl/health', 'http://estudio.example.cl/health',
                 (False, 'HTTP /health must redirect with 301, 302, 307 or 308 to exactly https://estudio.example.cl/health'))):
            reports, asked = [], []
            def run(args, **_kwargs):
                asked.append(args[-1])
                return SimpleNamespace(returncode=0, stdout=f'HTTP/1.1 308\r\nLocation: {location}\r\n\r\n\n308')
            with self.subTest(external=external, location=location), patch('chronicle_ops.verify.run', side_effect=run), \
                 patch('sys.stdout', io.StringIO()):
                verify_proxy_surface({'PUBLIC_HTTP_ENABLED': 'true'}, DeploymentMode.BEHIND_PROXY, external,
                                     lambda *_args, **_kwargs: None, lambda ok, message, **_: reports.append((ok, message)))
                self.assertEqual([expected], reports)
                self.assertEqual([http], asked)
        reports = []
        with patch('chronicle_ops.verify.run', side_effect=AssertionError('probed plain HTTP')):
            verify_proxy_surface({'PUBLIC_HTTP_ENABLED': 'false'}, DeploymentMode.BEHIND_PROXY, 'https://estudio.example.cl',
                                 lambda *_args, **_kwargs: None, lambda ok, message, **_: reports.append((ok, message)))
        self.assertEqual([], reports)

    def test_doctor_reads_the_active_tde_key_creation_date(self):
        from datetime import datetime, timezone
        from chronicle_ops.verify import tde_key_generated_at
        for container, answer, expected in (('postgres-1', '2026-09-01T12:30:00Z', datetime(2026, 9, 1, 12, 30, tzinfo=timezone.utc)),
                                            ('postgres-1', '', None)):
            with self.subTest(answer=answer), patch('chronicle_ops.verify.compose', return_value=SimpleNamespace(stdout=container + '\n')), \
                 patch('chronicle_ops.verify.postgres_sql', return_value=answer) as query:
                self.assertEqual(expected, tde_key_generated_at())
                self.assertIn('WHERE key_name = (SELECT key_name FROM pg_tde_key_info())', query.call_args.args[1])
        with patch('chronicle_ops.verify.compose', return_value=SimpleNamespace(stdout='\n')), \
             self.assertRaisesRegex(ValueError, 'PostgreSQL container is unavailable'):
            tde_key_generated_at()

    def test_metrics_ignore_foreign_jobs_and_refuse_targets_without_a_scrape_time(self):
        from datetime import datetime, timezone
        from chronicle_ops.verify import MONITORING_JOBS, healthy_targets
        now = datetime(2026, 10, 31, 12, tzinfo=timezone.utc).timestamp()
        fresh = datetime.fromtimestamp(now, timezone.utc).isoformat()
        targets = [{'labels': {'job': job}, 'health': 'up', 'lastScrape': fresh} for job in sorted(MONITORING_JOBS)]
        stray = {'labels': {'job': 'institutional-node-exporter'}, 'health': 'down'}
        self.assertTrue(healthy_targets({'data': {'activeTargets': targets + [stray]}}, now))
        del targets[0]['lastScrape']
        self.assertFalse(healthy_targets({'data': {'activeTargets': targets}}, now))

    def test_doctor_monitoring_rows_follow_targets_daemons_and_the_log_canary(self):
        from datetime import datetime, timezone
        from chronicle_ops.verify import MONITORING_JOBS, monitoring_checks
        now = datetime(2026, 10, 31, 12, tzinfo=timezone.utc).timestamp()
        payload = json.dumps({'data': {'activeTargets': [
            {'labels': {'job': job}, 'health': 'up', 'lastScrape': datetime.fromtimestamp(now, timezone.utc).isoformat()}
            for job in MONITORING_JOBS]}})
        for daemons_up, delivered_on, expected in ((True, 2, ('ok', 'ok')), (False, 1, ('fail', 'ok')), (True, None, ('ok', 'fail'))):
            polls, recorded = [], []
            def compose(*args, **_kwargs):
                if args[2] == 'operational-probe':
                    recorded.append(args[-1])
                    return SimpleNamespace(returncode=0, stdout='')
                url = next(arg for arg in args if arg.startswith('http'))
                if url.endswith('/api/v1/targets'):
                    return SimpleNamespace(returncode=0, stdout=payload)
                if 'logsql' in url:
                    polls.append(url)
                    found = delivered_on is not None and len(polls) >= delivered_on
                    return SimpleNamespace(returncode=0, stdout=f'{{"failure_category":"{recorded[0]}"}}' if found else '')
                return SimpleNamespace(returncode=0 if daemons_up or 'fluent-bit' not in url else 1, stdout='')
            clock = iter(range(0, 1000, 5))
            with self.subTest(daemons_up=daemons_up, delivered_on=delivered_on), \
                 patch('chronicle_ops.verify.compose', side_effect=compose), \
                 patch('chronicle_ops.verify.time.time', return_value=now), \
                 patch('chronicle_ops.verify.time.monotonic', side_effect=lambda: next(clock)), \
                 patch('chronicle_ops.verify.time.sleep'):
                rows = monitoring_checks()
            self.assertEqual(expected, tuple(row[1] for row in rows))
            self.assertEqual(['metrics-pipeline', 'logs-pipeline'], [row[0] for row in rows])
            self.assertRegex(recorded[0], r'^doctor_[0-9a-f]{16}$')
            self.assertEqual(delivered_on or 5, len(polls))  # a 30 s window polled on a 5 s fake clock

    def test_storage_encryption_is_read_from_the_nearest_existing_directory_and_on_macos(self):
        import plistlib
        from chronicle_ops.verify import verify_backup_storage
        tree = json.dumps({'blockdevices': [{'type': 'crypt', 'children': [{'type': 'disk'}]}]})
        with tempfile.TemporaryDirectory() as folder:
            existing = Path(folder).resolve()
            def linux(args, **_kwargs):
                if args[0] == 'findmnt':
                    return SimpleNamespace(returncode=0 if args[-1] == str(existing) else 1, stdout='/dev/mapper/backups\n')
                return SimpleNamespace(returncode=0, stdout=tree)
            with patch('chronicle_ops.verify.sys.platform', 'linux'), \
                 patch('chronicle_ops.verify.run', side_effect=linux), patch('sys.stdout', io.StringIO()) as output:
                self.assertEqual(0, verify_backup_storage(existing / 'backups/not-created-yet'))
            self.assertIn('The backup folder is on encrypted storage', output.getvalue())
            for answer, expected in (({'FileVault': True}, 0), ({'Encrypted': True}, 0), ({'FileVault': False}, 1)):
                def macos(args, **_kwargs):
                    if args[0] == 'df':
                        return SimpleNamespace(returncode=0, stdout='Filesystem 512-blocks Used Available Capacity Mounted on\n'
                                                                   '/dev/disk3s5 100 1 99 1% /System/Volumes/Data\n')
                    self.assertEqual(['diskutil', 'info', '-plist', '/dev/disk3s5'], args)
                    return SimpleNamespace(returncode=0, stdout=plistlib.dumps(answer).decode())
                with self.subTest(answer=answer), patch('chronicle_ops.verify.sys.platform', 'darwin'), \
                     patch('chronicle_ops.verify.run', side_effect=macos), patch('sys.stdout', io.StringIO()):
                    self.assertEqual(expected, verify_backup_storage(existing))


class CoreNetworkTests(unittest.TestCase):
    """verify compares the live networks CHRONICLE_CORE_PREFIX derives (network-subnet.py
    core_layout) with .env (the guard only checks the prefix's form): a core or ingress network
    left on another range, or a moved web or web-forward, leaves a trust rule naming nobody."""

    def run_check(self, prefix, core, ingress, web, forwarder):
        import subprocess
        from chronicle_ops.verify import verify_core_network
        ids = {'web': 'a' * 64, 'web-forward': 'b' * 64}
        networks = [{'Name': 'fixture_core', 'IPAM': {'Config': [{'Subnet': core}]},
                     'Containers': {ids['web']: {'Name': 'fixture-web-1', 'IPv4Address': web + '/25'}}},
                    {'Name': 'fixture_ingress', 'IPAM': {'Config': [{'Subnet': ingress}]},
                     'Containers': {ids['web-forward']: {'IPv4Address': forwarder + '/26'},
                                    ids['web']: {'IPv4Address': ingress.rsplit('.', 1)[0] + '.161/26'}}}]
        results = []
        with patch('chronicle_ops.verify.compose',
                   side_effect=lambda *args, **_: subprocess.CompletedProcess([], 0, ids[args[-1]] + '\n')), \
             patch('chronicle_ops.verify.run', return_value=subprocess.CompletedProcess([], 0, json.dumps(networks))) as inspect, \
             patch.dict(os.environ, CHRONICLE_OPS_PROJECT='fixture'):
            verify_core_network({'CHRONICLE_CORE_PREFIX': prefix}, lambda ok, message, **_: results.append((ok, message)))
        self.assertEqual(['docker', 'network', 'inspect', 'fixture_core', 'fixture_ingress'], inspect.call_args.args[0])
        return results

    def test_networks_that_match_the_prefix_pass(self):
        [(ok, message)] = self.run_check('10.252.3', '10.252.3.0/25', '10.252.3.128/26', '10.252.3.2', '10.252.3.130')
        self.assertTrue(ok, message)

    def test_a_network_on_another_range_or_a_moved_trusted_address_fails(self):
        [(ok, message)] = self.run_check('10.252.0', '10.252.3.0/25', '10.252.3.128/26', '10.252.3.2', '10.252.3.130')
        self.assertFalse(ok)
        self.assertIn('the running core network is 10.252.3.0/25, but CHRONICLE_CORE_PREFIX selects 10.252.0.0/25', message)
        self.assertIn('the running ingress network is 10.252.3.128/26, but CHRONICLE_CORE_PREFIX selects 10.252.0.128/26', message)
        self.assertIn('backend trusts forwarded client addresses only from 10.252.0.2', message)
        [(ok, message)] = self.run_check('10.252.3', '10.252.3.0/24', '10.252.3.128/26', '10.252.3.2', '10.252.3.130')
        self.assertFalse(ok)  # a core network still on the pre-split /24
        self.assertIn('the running core network is 10.252.3.0/24', message)
        [(ok, message)] = self.run_check('10.252.3', '10.252.3.0/25', '10.252.3.128/26', '10.252.3.66', '10.252.3.130')
        self.assertFalse(ok)
        self.assertNotIn('running core network is', message)
        self.assertIn('web holds 10.252.3.66 on the core network', message)
        [(ok, message)] = self.run_check('10.252.3', '10.252.3.0/25', '10.252.3.128/26', '10.252.3.2', '10.252.3.161')
        self.assertFalse(ok)
        self.assertIn('web-forward holds 10.252.3.161 on the ingress network, but Caddy accepts client addresses '
                      '(PROXY protocol) only from 10.252.3.130', message)


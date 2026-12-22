"""Optional monitoring never gates `up`, `update`, `restore` or rollback, and a failed recovery
leaves participant ingress and reconciliation in a state an operator (or cron) can act on.

Every case runs the real operator code against compose_shim's fake `docker` on PATH."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import compose_shim
from chronicle_ops import reconcile, receipts, startup
from chronicle_ops.ingress import fence_path

ROOT = Path(__file__).resolve().parents[2]
BASE = ['docker-compose.yml', 'overlays/mode-behind-proxy-internal.yml']
WITH_MONITORING = BASE + ['overlays/monitoring.yml']


def release_directory(directory, names, state=None):
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text('services: {}\n')
    settings = "COMPOSE_PROJECT_NAME=fixture\nCOMPOSE_FILE=" + ':'.join(names) + "\n"
    if state is not None:
        settings += f"CHRONICLE_STATE_DIR='{state}'\n"
    (directory / '.env').write_text(settings)
    (directory / '.env').chmod(0o600)
    (directory / '.env.example').write_text(settings)
    from chronicle_ops.database_identity import store_identity
    store_identity(state or directory, '123')
    return directory


def wait_calls(environment):
    return [command for command in compose_shim.compose_calls(environment, 'up') if '--wait' in command]


def command_text(launcher, *arguments):
    return '       ' + shlex.join((str(launcher), *arguments))


class Captured:
    def __init__(self):
        self.out, self.err = io.StringIO(), io.StringIO()

    def __enter__(self):
        self.stack = [redirect_stdout(self.out), redirect_stderr(self.err)]
        for item in self.stack:
            item.__enter__()
        return self

    def __exit__(self, *exc):
        for item in reversed(self.stack):
            item.__exit__(*exc)

    @property
    def text(self):
        return self.out.getvalue() + self.err.getvalue()


class ReleaseStartupTests(unittest.TestCase):
    def test_startup_budget_counts_time_before_the_next_interpreter_starts(self):
        from chronicle_ops.startup import StartupBudget
        started = StartupBudget(60).started
        time.sleep(0.125)
        remaining = subprocess.check_output(
            [sys.executable, '-c', 'from chronicle_ops.startup import StartupBudget; '
             'print(StartupBudget.for_launcher().remaining("PostgreSQL"))'],
            cwd=ROOT / 'selfhost', text=True, timeout=30,
            env=dict(os.environ, CHRONICLE_OPS_STARTUP_STARTED=str(started), START_WAIT_TIMEOUT_SECONDS='60'))
        self.assertLessEqual(float(remaining), 60 - 0.125)

    def test_monitoring_certificate_preparation_has_its_own_timeout(self):
        from chronicle_ops import services
        timeout = int(services.MONITORING_WAIT_TIMEOUT_SECONDS)
        with Captured() as output, patch.object(services, 'compose', side_effect=subprocess.TimeoutExpired(
                'monitoring-cert-init', timeout)) as compose:
            services.prepare_monitoring_certificates()
        self.assertEqual(('run', '--rm', '--no-deps', 'monitoring-cert-init'), compose.call_args.args)
        self.assertEqual(timeout, compose.call_args.kwargs['timeout'])
        self.assertIn('monitoring-cert-init failed', output.text)
        self.assertIn(str(timeout), output.text)

    def test_update_backup_launch_uses_remaining_time_and_only_warns_on_timeout(self):
        from chronicle_ops import upgrade
        from chronicle_ops.startup import active_startup
        now = [0]
        launches = []

        def preflight(*_):
            self.assertIsNotNone(active_startup.get())
            now[0] += 1
            return lambda **_: None

        def compose(directory, project, names, *args, **kwargs):
            if '--wait' in args:
                self.assertEqual('backend', args[-1])
                now[0] += 57
            elif '--no-start' not in args:
                self.assertEqual('db-backup', args[-1])
                self.assertIn('--no-deps', args)
                launches.append((kwargs['timeout'], active_startup.get() is not None))
                now[0] += kwargs['timeout']
                raise subprocess.TimeoutExpired(args, kwargs['timeout'])
            return SimpleNamespace(returncode=0)

        roles = (['postgres', 'backend', 'db-backup'], [])
        with patch('chronicle_ops.startup.monotonic', side_effect=lambda: now[0]), \
             patch('chronicle_ops.database_identity.before_start', preflight), patch('chronicle_ops.database_identity.start_pinned'), \
             patch.object(upgrade, 'release_roles', return_value=roles), \
             patch.object(upgrade, 'compose_release', side_effect=compose), Captured() as output:
            upgrade.start_release(Path('candidate'), 'fixture', BASE, '60')
        self.assertEqual([(2, True)], launches)
        self.assertIn('db-backup', output.text)
        self.assertIn('chronicle doctor', output.text)
        self.assertIsNone(active_startup.get())

    def test_expired_update_budget_skips_the_backup_launch_and_warns(self):
        from chronicle_ops.services import start_split
        from chronicle_ops.startup import StartupBudget
        with patch('chronicle_ops.startup.monotonic', side_effect=[0, 60]), Captured() as output:
            start_split(self.fail, [], [], '60', unawaited=['db-backup'], budget=StartupBudget(60))
        self.assertIn('db-backup', output.text)
        self.assertIn('chronicle doctor', output.text)

    def test_short_process_timeout_does_not_claim_the_startup_budget_expired(self):
        from chronicle_ops.startup import StartupBudget
        with patch('chronicle_ops.startup.monotonic', side_effect=[0, 3, 18]), \
             self.assertRaisesRegex(ValueError, 'PostgreSQL.*15s') as failure, StartupBudget(3600).stage('PostgreSQL'):
            raise subprocess.TimeoutExpired(['docker', 'inspect', 'private-argument'], 15)
        self.assertNotIn('3600', str(failure.exception))
        self.assertNotIn('private-argument', str(failure.exception))

    def test_postgres_migration_and_backup_share_the_launcher_budget(self):
        from chronicle_ops.__main__ import (
            argument_parser,
            run_services,
            run_settings_command,
        )
        from chronicle_ops.startup import active_startup
        parser = argument_parser()
        options = parser.parse_args(['start-core', '--initialize', 'migrate', 'backend', 'db-backup'])
        now, calls = [0], []

        def identity(state, action):
            self.assertIsNotNone(active_startup.get(), action)
            if action == 'start-pinned':
                now[0] += 22
            elif action in ('check', 'reserve', 'prepared'):
                now[0] += 5
            elif action == 'initialize':
                now[0] += 2

        def compose(*args, timeout, **kwargs):
            calls.append((args[-1], timeout))
            now[0] += {'migrate': 10, 'backend': 5, 'db-backup': 2}[args[-1]]
            return SimpleNamespace(returncode=0)

        with patch.dict(os.environ, CHRONICLE_OPS_STATE='state', START_WAIT_TIMEOUT_SECONDS='60',
                        CHRONICLE_OPS_STARTUP_STARTED='0'), \
             patch('chronicle_ops.startup.monotonic', side_effect=lambda: now[0]), \
             patch('chronicle_ops.database_identity.command', side_effect=identity), \
             patch('chronicle_ops.common.compose', side_effect=compose), \
             self.assertRaisesRegex(ValueError, 'db-backup after 61.0s .*limit 60s'):
            for action in ('check', 'check', 'reserve', 'prepared'):
                run_settings_command(parser.parse_args(['database-identity', action]))
            run_services(options)
        self.assertEqual([('migrate', 16), ('backend', 6), ('db-backup', 1)], calls)

    def test_compose_wait_uses_the_time_left_after_preparation(self):
        from chronicle_ops import common, services
        now = [0]

        def prepare(*_):
            now[0] += 8.5

        with patch.dict(os.environ, CHRONICLE_OPS_PROJECT='fixture'), \
             patch('chronicle_ops.startup.monotonic', side_effect=lambda: now[0]), \
             patch.object(common, 'before_compose', side_effect=prepare), \
             patch.object(common, 'after_compose'), patch.object(common, 'spawn') as spawn:
            child = spawn.return_value.__enter__.return_value
            child.communicate.return_value = (None, None)
            child.returncode = 0
            services.start_split(common.compose, ['backend'], [], '15', verify_started=lambda: None)
        command = spawn.call_args.args[0]
        self.assertEqual('7', command[command.index('--wait-timeout') + 1])
        self.assertEqual(6.5, child.communicate.call_args.kwargs['timeout'])

    def test_expired_preparation_cannot_launch_migration(self):
        from chronicle_ops import common, services
        now = [0]

        def prepare(*_):
            now[0] += 8

        with patch.dict(os.environ, CHRONICLE_OPS_PROJECT='fixture'), \
             patch('chronicle_ops.startup.monotonic', side_effect=lambda: now[0]), \
             patch.object(common, 'before_compose', side_effect=prepare), \
             patch.object(common, 'after_compose'), patch.object(common, 'spawn') as spawn, \
             self.assertRaisesRegex(ValueError, 'migrate after 8.0s .*limit 5s'):
            services.start_split(common.compose, ['migrate'], [], '5', verify_started=lambda: None)
        spawn.assert_not_called()

    def test_core_jobs_and_writer_wait_share_one_startup_deadline(self):
        from chronicle_ops.services import start_split
        for last in ('migrate', 'backend'):
            with self.subTest(last=last):
                now = [100.0]
                calls = []

                def dc(*args, timeout, calls=calls, now=now, **kwargs):
                    calls.append((args[-1], timeout))
                    if args[-1] == 'backend':
                        self.assertEqual('10', args[args.index('--wait-timeout') + 1])
                        now[0] += timeout
                        raise subprocess.TimeoutExpired(args, timeout)
                    now[0] += 50
                    return SimpleNamespace(returncode=0)

                with patch('chronicle_ops.startup.monotonic', side_effect=lambda now=now: now[0]), \
                     self.assertRaisesRegex(ValueError, f'{last} after .*s .*limit 60s'):
                    start_split(dc, ['db-init', last, 'db-backup'], [], '60', verify_started=lambda: None)
                self.assertEqual([('db-init', 60), (last, 10)], calls)

    def test_each_database_stage_requires_a_healthy_pinned_postgres(self):
        from chronicle_ops.services import start_split
        for failure in ('initial', 'db-init', 'migrate', 'backend', None):
            with self.subTest(after=failure):
                starts = []

                def verify():
                    if (starts[-1] if starts else 'initial') == failure:
                        raise ValueError('lost postgres')

                def dc(*args, **kwargs):
                    self.assertIn('--no-deps', args)
                    self.assertNotIn('postgres', args)
                    if '--exit-code-from' in args:
                        self.assertEqual(args[-1], args[args.index('--exit-code-from') + 1])
                    else:
                        self.assertIn('--wait', args)
                    starts.append(args[-1])
                    return SimpleNamespace(returncode=0)

                def start():
                    start_split(dc, ['db-backup', 'backend', 'migrate', 'db-init'], [], '60',
                                ('--no-deps',), verify_started=verify)

                expected = ['db-init', 'migrate', 'backend', 'db-backup']
                if failure:
                    with self.assertRaisesRegex(ValueError, 'lost postgres'):
                        start()
                    expected = expected[:(['initial'] + expected).index(failure)]
                else:
                    start()
                self.assertEqual(expected, starts)

    def test_update_waits_only_on_core_and_warns_about_unhealthy_monitoring(self):
        from chronicle_ops.upgrade import start_release
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            directory = release_directory(root / 'candidate', WITH_MONITORING)
            environment = compose_shim.install(root / 'bin', unhealthy=['grafana'])
            with patch.dict(os.environ, environment), Captured() as output:
                start_release(directory, 'fixture', WITH_MONITORING, '60')
            core_wait = wait_calls(environment)[0]
            self.assertNotIn('postgres', core_wait)
            self.assertIn('--no-deps', core_wait)
            self.assertIn('--no-recreate', core_wait)
            self.assertIn('backend', core_wait)
            self.assertFalse(set(compose_shim.MONITORING) & set(core_wait), core_wait)
            started = [command for command in compose_shim.compose_calls(environment, 'up') if 'grafana' in command]
            self.assertTrue(started, 'monitoring was never started')
            self.assertIn('grafana', output.text)
            self.assertIn(command_text('chronicle', 'logs', 'grafana') + '\n', output.text)
            self.assertNotIn('victoriametrics is', output.text)

    def test_an_unhealthy_core_service_still_fails_the_update(self):
        from chronicle_ops.upgrade import start_release
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            directory = release_directory(root / 'candidate', WITH_MONITORING)
            environment = compose_shim.install(root / 'bin', unhealthy=['backend'])
            with patch.dict(os.environ, environment), Captured(), \
                 self.assertRaises(subprocess.CalledProcessError):
                start_release(directory, 'fixture', WITH_MONITORING, '60')

    def test_without_the_overlay_every_service_is_core(self):
        from chronicle_ops.upgrade import start_release
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            directory = release_directory(root / 'candidate', BASE)
            environment = compose_shim.install(root / 'bin')
            with patch.dict(os.environ, environment), Captured():
                start_release(directory, 'fixture', BASE, '60')
            self.assertEqual([['backend', 'web']],
                             [[name for name in command if name in compose_shim.CORE]
                              for command in wait_calls(environment)])

    def test_post_restore_start_ignores_unhealthy_monitoring(self):
        from chronicle_ops.restore import Restore, RestorePhase
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / 'backups').mkdir()
            from chronicle_ops.database_identity import store_identity
            store_identity(root, '123')
            environment = compose_shim.install(root / 'bin', unhealthy=['victorialogs'])
            environment.update(CHRONICLE_OPS_PROJECT='fixture', COMPOSE_FILE=':'.join(WITH_MONITORING))
            operation = Restore(root, root / 'backups', '', '', '60', False, True)
            (root / reconcile.RESTORE_LOCK).mkdir()
            operation.phase = RestorePhase.DATABASE_RESTORED
            with patch.dict(os.environ, environment), Captured() as output:
                operation.start()
            self.assertIs(operation.phase, RestorePhase.VERIFIED)
            self.assertFalse(set(compose_shim.MONITORING) & set(wait_calls(environment)[0]))
            self.assertIn(command_text('chronicle', 'logs', 'victorialogs') + '\n', output.text)


# The stderr of the monitoring start that failed in the 2026.11.12 release smoke on 2026-11-11:
# 50 progress events, one per network, volume and container (17 of them repeat the error), then
# Compose's own error on the last line. Docker had no address pool left for the egress network.
ADDRESS_POOLS = (Path(__file__).parent / 'fixtures/compose_up_address_pools.stderr').read_text()
CAUSE = ('failed to create network chronicle-release-smoke-46767-77e7c0_egress: Error response from daemon: '
         'all predefined address pools have been fully subnetted')


def plain(text):
    return re.sub(r'\x1b\[[0-9;]*m', '', text)


class FailedStartCauseTests(unittest.TestCase):
    """A Compose `up` whose output the operator does not see must still say why it failed.

    start_monitoring and start_unawaited ran `up` with its output discarded and did not look at
    the result. When Docker could not create the monitoring networks, every monitoring service
    was reported as "not created" and the operator was told to read the logs of containers that
    did not exist; Compose's one line naming the cause was thrown away."""

    def assert_names_the_cause(self, text, services):
        text = plain(text)
        self.assertEqual(1, text.count(CAUSE), text)
        self.assertNotIn('Creating', text)  # progress events are left out
        self.assertNotIn('error during connect', text)  # and so is each resource's copy of the error
        self.assertNotIn(command_text('chronicle', 'logs'), text)  # no container, so no logs to read
        self.assertIn('Chronicle itself is running', text)
        self.assertIn(command_text('chronicle', 'up') + '\n', text)
        for service in services:
            self.assertIn(service, text)

    def test_update_names_composes_error_when_monitoring_cannot_be_created(self):
        from chronicle_ops.upgrade import start_release
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            directory = release_directory(root / 'candidate', WITH_MONITORING)
            environment = compose_shim.install(root / 'bin', uncreated=compose_shim.MONITORING, up_stderr=ADDRESS_POOLS)
            with patch.dict(os.environ, environment), Captured() as output:
                start_release(directory, 'fixture', WITH_MONITORING, '60')  # monitoring never fails the update
            self.assert_names_the_cause(output.text, compose_shim.MONITORING)
            self.assertIn('▲ Monitoring is not fully working', output.text)

    def test_an_unhealthy_service_keeps_its_logs_hint_and_gains_composes_reason(self):
        from chronicle_ops.upgrade import start_release
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            directory = release_directory(root / 'candidate', WITH_MONITORING)
            environment = compose_shim.install(root / 'bin', unhealthy=['grafana'])
            with patch.dict(os.environ, environment), Captured() as output:
                start_release(directory, 'fixture', WITH_MONITORING, '60')
            self.assertIn(command_text('chronicle', 'logs', 'grafana') + '\n', output.text)
            self.assertIn('container fixture-grafana-1 is unhealthy', output.text)

    def fake_dc(self, style, stderr=ADDRESS_POOLS, status=1):
        """A Compose caller whose `up` fails, by returning the failed result or by raising (see
        services.checked); like common.run it has the command's stderr only when asked to pipe it.
        `ps` finds no container."""
        calls = []

        def dc(*args, **kwargs):
            calls.append((args, kwargs))
            if args[0] != 'up':
                return SimpleNamespace(returncode=0, stdout='')
            captured = stderr if kwargs.get('stderr') == subprocess.PIPE else None
            if style == 'raises':
                raise subprocess.CalledProcessError(status, ['docker', 'compose', *args], None, captured)
            return subprocess.CompletedProcess(['docker', 'compose', *args], status, None, captured)
        return dc, calls

    def test_start_monitoring_names_composes_error_whether_the_caller_returns_or_raises(self):
        from chronicle_ops.services import start_monitoring
        services = ['victoriametrics', 'grafana']
        for style in ('returns', 'raises'):
            with self.subTest(style):
                dc, calls = self.fake_dc(style)
                with Captured() as output:
                    failed = start_monitoring(dc, services, ('--force-recreate',))
                self.assertEqual([('victoriametrics', 'not created'), ('grafana', 'not created')], failed)
                self.assert_names_the_cause(output.text, services)
                self.assertTrue(calls[0][1].get('quiet'), 'a start that works still prints no progress')
                self.assertEqual(['up', 'ps'], [args[0] for args, _ in calls])

    def test_start_unawaited_names_composes_error_whether_the_caller_returns_or_raises(self):
        from chronicle_ops.services import start_unawaited
        for style in ('returns', 'raises'):
            with self.subTest(style):
                dc, calls = self.fake_dc(style)
                with Captured() as output:
                    self.assertIsNone(start_unawaited(dc, ['db-backup'], ('--force-recreate',)))
                text = plain(output.text)
                self.assertEqual(1, text.count(CAUSE), text)
                self.assertIn('▲ db-backup could not be started', text)
                self.assertIn('Chronicle itself is running', text)
                self.assertNotIn('Creating', text)
                self.assertNotIn(command_text('chronicle', 'logs'), text)
                self.assertTrue(calls[0][1].get('quiet'))

    def test_a_failed_up_that_printed_nothing_is_reported_with_its_exit_status(self):
        from chronicle_ops.services import start_monitoring, start_unawaited
        for style in ('returns', 'raises'):
            with self.subTest(style):
                dc, _ = self.fake_dc(style, stderr='', status=137)
                with Captured() as output:
                    start_monitoring(dc, ['grafana'])
                    start_unawaited(dc, ['db-backup'])
                self.assertEqual(2, plain(output.text).count('docker compose up exited with status 137'), output.text)

    def test_the_reported_error_is_the_last_few_lines_compose_wrote_as_its_own(self):
        from chronicle_ops.common import compose_error
        self.assertEqual(CAUSE, compose_error(ADDRESS_POOLS))
        self.assertEqual('error 47; error 48; error 49', compose_error(''.join(f'error {number}\n' for number in range(50))))
        self.assertEqual('same', compose_error('same\n' * 9))
        # Progress events only: their last lines are kept rather than nothing.
        self.assertEqual('Container fixture-grafana-1 Starting; Container fixture-grafana-1 Error',
                         compose_error(' Container fixture-grafana-1 Starting \n Container fixture-grafana-1 Error \n'))
        self.assertLessEqual(len(compose_error('x' * 100_000 + '\n' + 'y' * 100_000)), 1000)
        self.assertEqual('', compose_error(''))
        self.assertEqual('', compose_error(None))

    def test_what_compose_logs_as_a_warning_is_not_reported_as_its_error(self):
        """Compose logs what it warns about on lines of its own (time="..." level=warning msg="..."),
        one for each variable that is not set, for example. With an error line present they are left
        out wherever they stand; when they are all Compose wrote as its own, they are kept."""
        from chronicle_ops.common import compose_error
        warning = ('time="2026-11-11T00:00:00Z" level=warning msg="The \\"GRAFANA_ADMIN_PASSWORD\\" variable is not set. '
                   'Defaulting to a blank string."\n')
        progress = ' Container fixture-grafana-1 Creating \n'
        error = 'Error response from daemon: driver failed programming external connectivity\n'
        for written in (warning + progress + error, progress + error + warning, warning * 4 + error + warning * 4):
            with self.subTest(written=written):
                self.assertEqual(error.strip(), compose_error(written))
        self.assertEqual(warning.strip(), compose_error(progress + warning))

    def test_a_service_without_a_container_is_never_sent_to_its_logs(self):
        from chronicle_ops.services import report, report_unawaited
        with Captured() as output:
            report([('grafana', 'not created'), ('cadvisor', 'not created'), ('victorialogs', 'unhealthy')])
            states = report_unawaited(lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=''), ['db-backup'])
        text = plain(output.text)
        self.assertEqual([('db-backup', 'not created')], states)
        for service in ('grafana', 'cadvisor', 'db-backup'):
            self.assertIn(service, text)
            self.assertNotIn(command_text('chronicle', 'logs', service) + '\n', text)
        self.assertIn(command_text('chronicle', 'logs', 'victorialogs') + '\n', text)
        self.assertIn(command_text('chronicle', 'up') + '\n', text)


class UnknownStateTests(unittest.TestCase):
    """A warning says what is known and nothing more.

    When the `up` that starts monitoring hit its process timeout, or `ps` failed or was not
    answered, every service was classed "not created" and the operator read "They have no logs to
    read: correct Docker Compose's error", with no error shown and containers that might exist.
    A timeout is reported as a timeout with its seconds; a `ps` that could not be read as that,
    with every service's state unknown; "not created" only for a service `ps` answered without."""

    HEALTHY = 'grafana\trunning\thealthy\t0\n'

    def compose(self, up=None, ps=HEALTHY):
        """A Compose caller: `up` and `ps` each return (text or a finished process) or raise (an exception)."""
        def dc(*args, **kwargs):
            answer = up if args[0] == 'up' else ps
            if isinstance(answer, BaseException):
                raise answer
            if isinstance(answer, subprocess.CompletedProcess):
                return answer
            return subprocess.CompletedProcess(['docker', 'compose', *args], 0, answer, '')
        return dc

    def start(self, **answers):
        from chronicle_ops.services import start_monitoring
        with Captured() as output:
            failed = start_monitoring(self.compose(**answers), ['grafana', 'cadvisor'])
        return failed, plain(output.text)

    TIMED_OUT = subprocess.TimeoutExpired(['docker', 'compose', 'up'], 420)
    REFUSED = subprocess.CompletedProcess(['docker', 'compose', 'ps'], 1, '',
                                          'Cannot connect to the Docker daemon at unix:///var/run/docker.sock\n')

    def assert_claims_no_compose_error(self, text):
        self.assertNotIn("correct Docker Compose's error", text)
        self.assertNotIn('reported an error', text)

    def test_a_start_that_timed_out_is_a_timeout_and_the_states_are_the_ones_ps_gives(self):
        failed, text = self.start(up=self.TIMED_OUT)
        self.assertEqual([('cadvisor', 'not created')], failed)  # ps answered, and has no row for it
        self.assertIn('did not finish starting monitoring within 420 seconds', text)
        self.assert_claims_no_compose_error(text)
        self.assertIn('cadvisor', text)
        self.assertNotIn(command_text('chronicle', 'logs'), text)
        self.assertNotIn("Command '[", text)

    def test_a_timed_out_start_whose_state_cannot_be_read_says_the_state_is_unknown(self):
        for name, ps, why in (('ps failed', self.REFUSED, 'Cannot connect to the Docker daemon at unix:///var/run/docker.sock'),
                              ('ps raised', subprocess.CalledProcessError(1, ['docker', 'compose', 'ps'], '', self.REFUSED.stderr),
                               'Cannot connect to the Docker daemon at unix:///var/run/docker.sock'),
                              ('ps timed out', subprocess.TimeoutExpired(['docker', 'compose', 'ps'], 60),
                               'docker compose ps did not answer within 60 seconds'),
                              ('no docker', FileNotFoundError(2, 'No such file or directory', 'docker'), '[Errno 2] No such file or directory')):
            with self.subTest(name):
                failed, text = self.start(up=self.TIMED_OUT, ps=ps)
                self.assertEqual([('grafana', 'unknown'), ('cadvisor', 'unknown')], failed)
                self.assertIn('did not finish starting monitoring within 420 seconds', text)
                self.assertIn('could not be read (' + why, text)
                self.assertIn('grafana, cadvisor', text)
                self.assertIn(command_text('chronicle', 'doctor') + '\n', text)
                self.assertNotIn('not created', text)
                self.assertNotIn('no logs to read', text)
                self.assertNotIn(command_text('chronicle', 'logs'), text)
                self.assert_claims_no_compose_error(text)

    def test_a_started_monitoring_whose_state_cannot_be_read_is_not_called_not_created(self):
        failed, text = self.start(up='', ps=self.REFUSED)
        self.assertEqual([('grafana', 'unknown'), ('cadvisor', 'unknown')], failed)
        self.assertIn('could not be read (Cannot connect to the Docker daemon', text)
        self.assertNotIn('not created', text)
        self.assert_claims_no_compose_error(text)

    def test_a_service_ps_answers_without_has_no_container_and_no_compose_error_is_claimed(self):
        failed, text = self.start(up='')
        self.assertEqual([('cadvisor', 'not created')], failed)
        self.assertIn('cadvisor', text)
        self.assertIn(command_text('chronicle', 'up') + '\n', text)
        self.assertNotIn(command_text('chronicle', 'logs'), text)
        self.assert_claims_no_compose_error(text)

    def test_docker_that_cannot_be_run_is_reported_as_that(self):
        missing = FileNotFoundError(2, 'No such file or directory', 'docker')
        failed, text = self.start(up=missing, ps=missing)
        self.assertEqual([('grafana', 'unknown'), ('cadvisor', 'unknown')], failed)
        self.assertIn('could not be run to start monitoring', text)
        self.assertNotIn('not created', text)

    def test_the_unawaited_services_are_not_called_not_created_when_ps_fails(self):
        from chronicle_ops.services import report_unawaited
        for name, ps in (('ps failed', self.REFUSED), ('ps timed out', subprocess.TimeoutExpired(['docker', 'compose', 'ps'], 60))):
            with self.subTest(name):
                with Captured() as output:
                    self.assertEqual([], report_unawaited(self.compose(ps=ps), ['db-backup']))
                text = plain(output.text)
                self.assertIn('could not inspect db-backup', text)
                self.assertIn(command_text('chronicle', 'doctor') + '\n', text)
                self.assertNotIn('not created', text)
                self.assertNotIn('no logs to read', text)

    def test_an_unawaited_start_that_timed_out_is_a_timeout(self):
        from chronicle_ops.services import start_unawaited
        with Captured() as output:
            self.assertIsNone(start_unawaited(self.compose(up=subprocess.TimeoutExpired(['docker', 'compose', 'up'], 600)), ['db-backup']))
        text = plain(output.text)
        self.assertIn('did not finish within 600 seconds', text)
        self.assertIn('db-backup may not have started', text)
        self.assertNotIn('could not be started', text)
        self.assertNotIn("Command '[", text)


class OutputThatIsNotTextTests(unittest.TestCase):
    """Compose's captured output never raises on decoding, whether the command worked or failed.

    Every caller that pipes Compose's stderr to name a cause read it as strict text. One byte that
    is not valid in the pipe encoding raised UnicodeDecodeError out of start_monitoring, so
    `./chronicle update` printed "Update failed: 'utf-8' codec can't decode byte" and rolled back,
    and the rollback's own start ran the same code. Each case runs a real process through
    common.run with the options the caller passes."""

    NOISE = b' Container fixture-grafana-1 Started \n\xff\xfe daemon text\n'
    SHOWN = '\\xff\\xfe daemon text'

    def compose(self, status, rows=b''):
        """A Compose caller: `ps` prints rows and one line that is not text; every other command
        writes NOISE to stderr and exits with status."""
        def dc(*args, **kwargs):
            from chronicle_ops import common
            listing = args[0] == 'ps'
            script = 'import sys; sys.stdout.buffer.write({!r}); sys.stderr.buffer.write({!r}); sys.exit({})'.format(
                rows + b'\xff\xff\n' if listing else b'', b'' if listing else self.NOISE, 0 if listing else status)
            return common.run([sys.executable, '-c', script], **kwargs)
        return dc

    def setUp(self):
        encoding = patch('locale.getpreferredencoding', return_value='utf-8')
        encoding.start()
        self.addCleanup(encoding.stop)

    def test_start_monitoring(self):
        from chronicle_ops.services import start_monitoring
        healthy = b'grafana\trunning\thealthy\t0\n'
        with Captured() as output:
            self.assertEqual([], start_monitoring(self.compose(0, healthy), ['grafana']))
        self.assertEqual('', output.text)
        with Captured() as output:
            self.assertEqual([], start_monitoring(self.compose(1, healthy), ['grafana']))
        self.assertIn('docker compose reported an error while starting monitoring: ' + self.SHOWN, plain(output.text))

    def test_start_unawaited(self):
        from chronicle_ops.services import start_unawaited
        with Captured() as output:
            self.assertIsNone(start_unawaited(self.compose(0), ['db-backup']))
        self.assertEqual('', output.text)
        with Captured() as output:
            self.assertIsNone(start_unawaited(self.compose(1), ['db-backup']))
        self.assertIn('▲ db-backup could not be started', output.text)
        self.assertIn('Details: ' + self.SHOWN, plain(output.text))

    def test_record_operation(self):
        for status, expected in ((0, ''), (1, 'Details: ' + self.SHOWN)):
            with self.subTest(status=status):
                with patch.dict(os.environ, {'COMPOSE_FILE': 'overlays/monitoring.yml'}), \
                     patch('chronicle_ops.receipts.compose', side_effect=self.compose(status, b'operational-probe\n')), \
                     Captured() as output:
                    receipts.record_operation('restore', 'failure', 'restore_failed')
                self.assertIn(expected, plain(output.text))
                self.assertEqual(bool(expected), bool(output.text))
                if status:
                    self.assertIn('the monitoring could not record the command', output.text)

    def test_the_stop_after_a_failed_start(self):
        from chronicle_ops.restore import Restore, RestoreError
        operation = Restore.__new__(Restore)
        operation.stopped = ['backend', 'web']
        for status, expected in ((0, ''), (1, 'Details: after the startup failure: ' + self.SHOWN)):
            with self.subTest(status=status):
                with patch('chronicle_ops.restore.compose', side_effect=self.compose(status)), \
                     Captured() as output, self.assertRaises(RestoreError):
                    operation.stop_failed_start('post-restore startup failed', 'startup failure', 'database restored')
                self.assertIn(expected, plain(output.text))
                self.assertEqual(bool(expected), 'could not confirm' in output.text)


def hold_rollback_dump(marker, name='reviewed.sql.gz', digest='a' * 64):
    dump = marker.parent / 'backups' / name
    dump.parent.mkdir(exist_ok=True)
    dump.write_bytes(b'synthetic')
    receipts.protect_dump(marker, dump, digest)


class RollbackTests(unittest.TestCase):
    def rollback_fixture(self, root, unhealthy, restore_status=0):
        old, current, state = root / 'old', root / 'new', root / 'state'
        state.mkdir()
        release_directory(old, WITH_MONITORING, state)
        release_directory(current, WITH_MONITORING, state)
        (old / 'chronicle_ops').mkdir()
        (old / 'chronicle_ops/__main__.py').touch()
        (old / 'chronicle').write_text('#!/bin/sh\nexit 0\n')
        (old / 'chronicle').chmod(0o755)
        marker = state / reconcile.UPGRADE_LOCK
        marker.mkdir()
        hold_rollback_dump(marker)
        receipts.write_json(marker / reconcile.RECOVERY_FILE,
                            {'previous': str(old), 'owner': str(current), 'phase': reconcile.RECOVERY_PHASE,
                             'previous_database_id': '123', 'sha256': 'a' * 64, 'dump': '/backups/reviewed.sql.gz'})
        environment = compose_shim.install(root / 'bin', unhealthy=unhealthy)
        verified = subprocess.CompletedProcess(['verify'], 0, '')
        patches = [patch.object(Path, 'cwd', return_value=current),
                   patch('chronicle_ops.restore.require_restore_runtime'),
                   patch('chronicle_ops.restore.Restore.execute', return_value=restore_status),
                   patch('chronicle_ops.restore.compose'),
                   patch('chronicle_ops.common.run', return_value=verified),
                   patch('chronicle_ops.upgrade.run', return_value=verified),
                   patch('chronicle_ops.reconcile.install'),
                   patch.dict(os.environ, environment, clear=True)]
        return old, state, marker, patches

    def run_rollback(self, root, unhealthy, restore_status=0, operator_stop=None):
        from chronicle_ops.restore import rollback
        old, state, marker, patches = self.rollback_fixture(root, unhealthy, restore_status)
        if operator_stop is not None:
            (state / reconcile.STOP_MARKER).write_text(operator_stop)
        for item in patches:
            item.start()
        try:
            with Captured() as output:
                try:
                    status = rollback(old, '/backups/reviewed.sql.gz', 'a' * 64, True)
                except (ValueError, subprocess.CalledProcessError) as error:
                    status = error
        finally:
            for item in reversed(patches):
                item.stop()
        return status, state, marker, output.text

    def test_rollback_completes_and_reopens_ingress_when_only_monitoring_is_unhealthy(self):
        with tempfile.TemporaryDirectory() as folder:
            status, state, marker, text = self.run_rollback(Path(folder).resolve(), ['grafana'])
            self.assertEqual(0, status, text)
            self.assertFalse(fence_path(state).exists())
            self.assertFalse((state / reconcile.STOP_MARKER).exists())
            self.assertFalse(marker.exists())
            self.assertIn(command_text(state.parent / 'old/chronicle', 'logs', 'grafana') + '\n', text)

    def test_failed_start_after_the_restore_reopens_ingress_and_resumes_reconciliation(self):
        with tempfile.TemporaryDirectory() as folder:
            status, state, marker, text = self.run_rollback(Path(folder).resolve(), ['backend'])
            self.assertIsInstance(status, subprocess.CalledProcessError)
            record = json.loads((marker / reconcile.RECOVERY_FILE).read_text())
            self.assertEqual('rollback-owner', record['phase'])
            self.assertFalse(fence_path(state).exists(), 'restored data was left behind a closed fence')
            self.assertFalse((state / reconcile.STOP_MARKER).exists(), 'reconciliation was left paused')

    def test_failed_restore_keeps_ingress_closed_but_resumes_reconciliation(self):
        with tempfile.TemporaryDirectory() as folder:
            status, state, marker, text = self.run_rollback(Path(folder).resolve(), [], restore_status=1)
            self.assertIsInstance(status, ValueError)
            record = json.loads((marker / reconcile.RECOVERY_FILE).read_text())
            self.assertEqual('rollback-restore', record['phase'])
            # A resumed rollback replays the dump: writes accepted now would be discarded.
            self.assertTrue(fence_path(state).exists())
            self.assertFalse((state / reconcile.STOP_MARKER).exists())
            self.assertIn('✖ Phones cannot send data to this server until the update is finished or undone.', text)

    def test_failed_rollback_keeps_an_operator_pause(self):
        with tempfile.TemporaryDirectory() as folder:
            status, state, _, _ = self.run_rollback(Path(folder).resolve(), ['backend'], operator_stop='')
            self.assertIsInstance(status, subprocess.CalledProcessError)
            self.assertTrue((state / reconcile.STOP_MARKER).exists())


class RecoverUpdateTests(unittest.TestCase):
    def test_prepared_recovery_charges_the_database_probe_to_the_release_start(self):
        from chronicle_ops import upgrade
        from chronicle_ops.startup import active_startup
        now = [0]

        def probe(*_, reverting):
            self.assertFalse(reverting)
            self.assertIsNotNone(active_startup.get())
            now[0] += 57

        def compose(*args, **kwargs):
            if '--wait' in args:
                self.assertEqual('backend', args[-1])
                self.assertEqual(3, kwargs['timeout'])
                now[0] += 3
            return SimpleNamespace(returncode=0)

        with patch('chronicle_ops.startup.monotonic', side_effect=lambda: now[0]), \
             patch('chronicle_ops.database_identity.verify_recovery', probe), \
             patch('chronicle_ops.database_identity.before_start'), patch('chronicle_ops.database_identity.start_pinned'), \
             patch.object(upgrade, 'release_roles', return_value=(['postgres', 'backend'], [])), \
             patch.object(upgrade, 'compose_release', side_effect=compose), patch.object(upgrade, 'verify_release') as verify, \
             self.assertRaisesRegex(ValueError, 'backend after 60.0s .*limit 60s'):
            upgrade.resume_recovery(Path('state'), None, {'phase': upgrade.PREPARED}, Path('previous'), None,
                                    {'START_WAIT_TIMEOUT_SECONDS': '60'}, BASE, 'fixture')
        verify.assert_not_called()

    def recover(self, phase, failure):
        from chronicle_ops.upgrade import recover_update
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            state = root / 'state'
            state.mkdir()
            previous = release_directory(root / 'old', WITH_MONITORING, state)
            candidate = release_directory(root / 'new', WITH_MONITORING, state)
            marker = state / reconcile.UPGRADE_LOCK
            marker.mkdir()
            receipts.write_json(marker / reconcile.RECOVERY_FILE,
                                {'previous': str(previous), 'owner': str(candidate),
                                 'phase': phase})
            initial = Path.cwd()
            os.chdir(previous)
            try:
                with patch('chronicle_ops.upgrade.start_release', side_effect=failure), \
                     patch('chronicle_ops.upgrade.run', side_effect=failure), \
                     patch.dict(os.environ, CHRONICLE_OPS_STATE=str(state), **compose_shim.install(root / 'bin')), Captured(), \
                     self.assertRaises(subprocess.CalledProcessError):
                    recover_update(state)
            finally:
                os.chdir(initial)
            return fence_path(state).exists(), marker.exists()

    def test_older_cross_major_recovery_refuses_before_fencing(self):
        from chronicle_ops.upgrade import recover_update
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            marker = state / reconcile.UPGRADE_LOCK
            marker.mkdir()
            receipts.write_json(marker / reconcile.RECOVERY_FILE, {'restore_into': 'previous'})
            with self.assertRaisesRegex(ValueError, 'withdrawals'):
                recover_update(state)
            self.assertFalse(fence_path(state).exists())
            self.assertTrue(marker.exists())

    def test_failed_pre_migration_recovery_reopens_ingress(self):
        closed, journal = self.recover('prepared', subprocess.CalledProcessError(1, ['up']))
        self.assertTrue(journal)
        self.assertFalse(closed)

    def test_failed_committed_verification_reopens_ingress(self):
        closed, journal = self.recover('committed', subprocess.CalledProcessError(1, ['verify']))
        self.assertTrue(journal)
        self.assertFalse(closed)


class LauncherTests(unittest.TestCase):
    def install(self, root, unhealthy):
        selfhost = root / 'selfhost'
        selfhost.mkdir()
        for name in ('chronicle', 'doctor.sh'):
            shutil.copy2(ROOT / 'selfhost' / name, selfhost / name)
        (selfhost / 'chronicle_ops').symlink_to(ROOT / 'selfhost/chronicle_ops', target_is_directory=True)
        release_directory(selfhost, WITH_MONITORING)
        with (selfhost / '.env').open('a') as settings:
            settings.write('CHRONICLE_RECONCILE_ENABLED=false\n')
        environment = dict(os.environ, **compose_shim.install(root / 'bin', unhealthy=unhealthy))
        for key in ('COMPOSE_FILE', 'COMPOSE_PROJECT_NAME', 'CHRONICLE_RECONCILE_ENABLED'):
            environment.pop(key, None)
        return selfhost, environment

    def harness(self, selfhost, environment, *command):
        return subprocess.run(['bash', str(ROOT / 'tests/selfhost-py/chronicle_harness.sh'), str(selfhost), *command],
                              env=environment, capture_output=True, text=True, timeout=120)

    def test_compose_rejects_project_overrides_and_unguarded_starts(self):
        with tempfile.TemporaryDirectory() as folder:
            host, env = self.install(Path(folder).resolve(), [])
            for args in ('--profile logs up', '-f alternate.yml up', 'scale postgres=1',
                         'scale db-backup=1', 'run --no-deps db-backup', 'up -d postgres',
                         'down -v', 'down --volumes --remove-orphans', 'down --rmi all'):
                with self.subTest(args=args):
                    result = self.harness(host, env, 'cmd_compose', 'compose', *args.split())
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('./chronicle', result.stderr)
            for verb in ('up', 'run', 'scale', 'down'):
                self.assertFalse(compose_shim.compose_calls(env, verb))

    def test_down_preserves_containers_for_pending_recovery(self):
        for marker in reconcile.MUTATION_MARKERS:
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as folder:
                host, env = self.install(Path(folder).resolve(), [])
                (host / marker).mkdir()
                (host / marker / 'phase').write_text('pending')
                for command in [('cmd_down', 'down'), ('cmd_compose', 'compose', 'down')]:
                    result = self.harness(host, env, *command)
                    self.assertNotEqual(0, result.returncode)
                    self.assertIn('incomplete operation', result.stderr)
                self.assertEqual([], compose_shim.compose_calls(env, 'down'))

    def test_enrolled_retry_cannot_start_without_consent_overlay(self):
        with tempfile.TemporaryDirectory() as folder:
            host, env = self.install(Path(folder).resolve(), [])
            (host / '.chronicle-receipts').mkdir(mode=0o700)
            with (host / 'docker-compose.yml').open('a') as compose:
                compose.write('\n    name: "${COMPOSE_PROJECT_NAME}_postgres_data_19"\n')
            settings = host / '.env'
            settings.write_text(settings.read_text().replace(
                'monitoring.yml', 'monitoring.yml:overlays/backups.yml:overlays/restic.yml') +
                'CHRONICLE_BACKUP_ENGINE=restic\n')
            result = self.harness(host, env, 'cmd_compose', 'compose', 'up', '--wait')
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn('passwords setup', result.stderr)
            self.assertFalse(compose_shim.compose_calls(env, 'up'))

    def test_no_writers_or_backups_on_identity_failure(self):
        from chronicle_ops.database_identity import FRESH, MARKER, store_identity
        for command, scenario in [('up', {'lose_after_preflight': True}), ('up', {'mount': 'replacement'}),
                                  ('restart', {'mount': 'replacement'}), ('reconcile', {}), ('up', {})]:
            with self.subTest(command=command, scenario=scenario), tempfile.TemporaryDirectory() as folder:
                host, env = self.install(Path(folder).resolve(), [])
                settings = host / '.env'
                settings.write_text(settings.read_text().replace('monitoring.yml', 'monitoring.yml:overlays/backups.yml'))
                data = Path(env['FAKE_DOCKER_SCENARIO'])
                data.write_text(json.dumps({**json.loads(data.read_text()), **scenario}))
                if command == 'reconcile':
                    env['CHRONICLE_RECONCILE_RUN'] = 'true'
                    settings.write_text(settings.read_text().replace('ENABLED=false', 'ENABLED=true'))
                    store_identity(host, FRESH)
                elif not scenario:
                    (host / MARKER).unlink()
                args = ('restart', 'db-backup') if command == 'restart' else ('up', '--wait')
                result = self.harness(host, env, 'cmd_compose', 'compose', *args)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn('PostgreSQL', result.stderr)
                for verb in ('create', 'up', 'restart'):
                    self.assertFalse(compose_shim.compose_calls(env, verb))
                if scenario.get('lose_after_preflight'):
                    self.assertTrue(json.loads(data.read_text())['missing_volume'])

    def test_enroll_source_requires_original_identity_and_cannot_rebind(self):
        from chronicle_ops.database_identity import MARKER, recorded
        with tempfile.TemporaryDirectory() as folder:
            host, env = self.install(Path(folder).resolve(), [])
            (host / MARKER).unlink()
            (host.parent / 'docker').mkdir()
            for path in ('../docker/Dockerfile.backend', 'Dockerfile.frontend', 'Dockerfile.caddy'):
                (host / path).touch()
            # Losing the marker in an existing installation is not a migration.
            result = self.harness(host, env, 'cmd_enroll_database', '123')
            self.assertNotEqual(0, result.returncode)
            (host / MARKER).parent.rmdir()
            evidence = host / '.chronicle-legacy-source'
            evidence.mkdir(mode=0o700)
            from chronicle_ops.receipts import write_text
            write_text(evidence / 'original-id', '123\n')
            for identifier, success in [('456', False), ('123', True), ('123', False)]:
                result = self.harness(host, env, 'cmd_enroll_database', identifier)
                self.assertEqual(result.returncode == 0, success, result.stderr)
                self.assertEqual(recorded(host), None if identifier == '456' else '123')
            self.assertTrue((evidence / 'enrolled').exists())
            self.assertFalse((evidence / 'original-id').exists())
            (host / MARKER).unlink()
            (host / MARKER).parent.rmdir()
            write_text(evidence / 'original-id', '123\n')
            self.assertNotEqual(0, self.harness(host, env, 'cmd_enroll_database', '123').returncode)
            self.assertIsNone(recorded(host))

    def test_grafana_refresh_runs_config_without_starting_postgres(self):
        with tempfile.TemporaryDirectory() as folder:
            host, env = self.install(Path(folder).resolve(), ['postgres'])
            result = self.harness(host, env, 'cmd_compose', 'compose', 'up', '-d', 'grafana')
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual([['run', '--rm', '--no-deps', name] for name in ('monitoring-cert-init', 'monitoring-config')],
                             compose_shim.compose_calls(env, 'run'))
            self.assertEqual([['up', '-d', '--no-deps', '--force-recreate', '--renew-anon-volumes', 'egress-proxy'],
                              ['up', '-d', '--no-deps', '--force-recreate', '--renew-anon-volumes', 'grafana']],
                             compose_shim.compose_calls(env, 'up'))

    def test_killed_monitoring_helper_preserves_elapsed_core_time(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            host, environment = self.install(root, [])
            python = root / 'python3'
            python.write_text("""#!/bin/sh
# The installed operator routes inline checks through the error-screen helper.
if [ "$2" = chronicle_ops.run ]; then
  shift 2
  set -- -c "$@"
fi
case "$2" in
  *prepare_monitoring_certificates*)
    touch helper-exited
    exit 137 ;;
  *'startup.monotonic()'*)
    if [ -f helper-exited ]; then stamp=$NOW
    elif [ -n "$CHRONICLE_OPS_STARTUP_STARTED" ]; then stamp=$((NOW - 300))
    else stamp=$((NOW - 319))
    fi
    code=$2
    shift 2
    exec "$REAL_PYTHON" -c "from chronicle_ops import startup; startup.monotonic=lambda: $stamp; $code" "$@" ;;
esac
if [ "$3" = database-identity ] && [ "$4" = prepared ]; then
  echo "$CHRONICLE_OPS_STARTUP_STARTED" >> timer
fi
exec "$REAL_PYTHON" "$@"
""")
            python.chmod(0o755)
            # Anchor the simulated 19 s core work and 300 s optional wait before live probes.
            now = int(startup.monotonic())
            environment.pop('CHRONICLE_OPS_STARTUP_STARTED', None)
            environment.update(REAL_PYTHON=sys.executable, NOW=str(now), START_WAIT_TIMEOUT_SECONDS='3600',
                               PATH=str(root) + os.pathsep + environment['PATH'])
            result = self.harness(host, environment, 'cmd_up', 'up')
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn('The monitoring certificates could not be prepared', result.stderr + result.stdout)
            resumed = float((host / 'timer').read_text())
            self.assertEqual(3600 - 19, 3600 - (now - resumed))

    def test_up_continues_after_a_noisy_monitoring_certificate_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            host, environment = self.install(root, [])
            docker = root / 'docker'
            docker.write_text("""#!/bin/sh
if [ "$*" = "compose -p fixture run --rm --no-deps monitoring-cert-init" ]; then
    echo 'certificate fixture failed'
    exit 7
fi
exec "$(dirname "$0")/bin/docker" "$@"
""")
            docker.chmod(0o755)
            environment['PATH'] = str(root) + os.pathsep + environment['PATH']
            result = self.harness(host, environment, 'cmd_up', 'up')
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn('certificate fixture failed', result.stderr)
            self.assertIn('monitoring-cert-init failed', result.stderr)
            self.assertIn('Chronicle is running', result.stdout)

    def test_up_succeeds_and_names_the_unhealthy_monitoring_service(self):
        with tempfile.TemporaryDirectory() as folder:
            selfhost, environment = self.install(Path(folder).resolve(), ['grafana'])
            # The launcher supplies its own timestamp before the first check, even on a nested invocation.
            environment['CHRONICLE_OPS_STARTUP_STARTED'] = '-1'
            result = self.harness(selfhost, environment, 'cmd_up', 'up')
            output = result.stdout + result.stderr
            self.assertEqual(0, result.returncode, output)
            self.assertIn('Chronicle is running', output)
            self.assertIn(command_text(selfhost / 'chronicle', 'logs', 'grafana') + '\n', output)
            core_wait = wait_calls(environment)[0]
            self.assertNotIn('postgres', core_wait)
            self.assertIn('--no-deps', core_wait)
            self.assertIn('backend', core_wait)
            self.assertFalse(set(compose_shim.MONITORING) & set(core_wait), core_wait)

    def test_unhealthy_running_postgres_fails_before_any_service_start(self):
        with tempfile.TemporaryDirectory() as folder:
            selfhost, environment = self.install(Path(folder).resolve(), ['postgres'])
            result = self.harness(selfhost, environment, 'cmd_up', 'up')
            self.assertNotEqual(0, result.returncode)
            self.assertIn('database verification failed before startup', result.stdout + result.stderr)
            self.assertFalse(compose_shim.compose_calls(environment, 'up'))

    def test_up_still_fails_on_an_unhealthy_core_service_after_starting_monitoring(self):
        with tempfile.TemporaryDirectory() as folder:
            selfhost, environment = self.install(Path(folder).resolve(), ['backend'])
            result = self.harness(selfhost, environment, 'cmd_up', 'up')
            self.assertNotEqual(0, result.returncode)
            self.assertIn('startup failed', result.stdout + result.stderr)
            self.assertNotIn('Traceback', result.stderr)
            # Grafana and the retained evidence stay available to explain the failure.
            self.assertTrue([command for command in compose_shim.compose_calls(environment, 'up') if 'grafana' in command])

    def test_doctor_reports_every_monitoring_service_health_as_a_warning(self):
        with tempfile.TemporaryDirectory() as folder:
            selfhost, environment = self.install(Path(folder).resolve(), ['grafana'])
            result = self.harness(selfhost, environment, 'doctor_monitoring')
            self.assertEqual(0, result.returncode, result.stderr + result.stdout)
            self.assertIn('▲ The monitoring service grafana is not working (unhealthy)', result.stdout)
            self.assertIn(command_text(selfhost / 'chronicle', 'logs', 'grafana') + '\n', result.stdout)
            passed = next(line for line in result.stdout.splitlines() if line.strip().startswith('Services:'))
            for service in ('cadvisor', 'victoriametrics', 'metrics-exporter'):
                self.assertIn(service, passed)

    def test_up_succeeds_and_names_composes_error_when_monitoring_cannot_be_created(self):
        with tempfile.TemporaryDirectory() as folder:
            selfhost, environment = self.install(Path(folder).resolve(), [])
            environment.update(compose_shim.install(Path(folder).resolve() / 'bin', uncreated=compose_shim.MONITORING,
                                                    up_stderr=ADDRESS_POOLS))
            result = self.harness(selfhost, environment, 'cmd_up', 'up')
            output = re.sub(r'\x1b\[[0-9;]*m', '', result.stdout + result.stderr)
            self.assertEqual(0, result.returncode, output)
            self.assertIn('Chronicle is running', output)
            self.assertEqual(1, output.count(CAUSE), output)
            self.assertNotIn(command_text(selfhost / 'chronicle', 'logs'), output)
            self.assertNotIn(command_text('chronicle', 'logs'), output)
            self.assertNotIn('Creating', output)

    def test_doctor_does_not_send_the_operator_to_the_logs_of_a_missing_monitoring_container(self):
        with tempfile.TemporaryDirectory() as folder:
            selfhost, environment = self.install(Path(folder).resolve(), ['victorialogs'])
            environment.update(compose_shim.install(Path(folder).resolve() / 'bin', unhealthy=['victorialogs'],
                                                    uncreated=['grafana']))
            result = self.harness(selfhost, environment, 'doctor_monitoring')
            self.assertEqual(0, result.returncode, result.stderr + result.stdout)
            self.assertIn('▲ The monitoring service grafana has not been created', result.stdout)
            self.assertNotIn(command_text(selfhost / 'chronicle', 'logs', 'grafana') + '\n', result.stdout)
            self.assertNotIn(command_text('chronicle', 'logs', 'grafana') + '\n', result.stdout)
            self.assertIn(command_text(selfhost / 'chronicle', 'logs', 'victorialogs') + '\n', result.stdout)


if __name__ == '__main__':
    unittest.main()

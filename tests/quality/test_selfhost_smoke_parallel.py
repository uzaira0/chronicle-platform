"""The smoke's shared drill inventory owns isolation and evidence."""
import fcntl
import importlib.util
import json
import os
import runpy
import ipaddress
import sys
import shlex
from pathlib import Path
import tempfile
import subprocess
import tarfile
import io
import time
import signal
from types import SimpleNamespace
from unittest.mock import patch
import unittest
from contextlib import nullcontext

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('selfhost_smoke', ROOT / 'tests/smoke/selfhost_smoke.py')
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)


class ExternalKeyringTests(unittest.TestCase):
    def setUp(self):
        base = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(base.cleanup)
        self.run_dir = Path(base.name).resolve()
        self.db = smoke.keyring_ops()
        self.base = 'chronicle-release-smoke-91-a123bc-base'
        self.worker = 'chronicle-release-smoke-91-a123bc-restore'
        self.bundle = self.run_dir / 'restore/install/selfhost'
        self.marker = self.bundle / self.db.KEYRING_RESERVATION
        self.marker.parent.mkdir(mode=0o700, parents=True)
        self.db.write_text(self.marker, '1' * 32 + '\n')
        self.source = self.db.default_keyring(self.base)
        self.target = self.db.default_keyring(self.worker)
        self.sources = dict(postgres_tde_keyring=self.source, postgres_data=self.base + '_postgres_data_19')
        data = dict(type='volume', target='/data/db', source='postgres_data')
        key = dict(type='volume', target=self.db.KEYRING, source='postgres_tde_keyring')
        self.config = dict(volumes=dict(postgres_tde_keyring=dict(name=self.target, external=True),
                                        postgres_data=dict(name=self.worker + '_postgres_data_19')),
                           services={'postgres': dict(volumes=[data, key]), 'db-init': dict(volumes=[key])})
        (self.run_dir / 'plan.json').write_text(json.dumps([
            dict(name='base', state='serial', resources=dict(project=self.base)),
            dict(name='restore', state=smoke.SNAPSHOT, resources=dict(project=self.worker))]))
        self.labels = {self.source: {self.db.KEYRING_PROJECT: self.base,
                                     self.db.KEYRING_ROLE: self.db.KEYRING_VOLUME,
                                     self.db.KEYRING_LABEL: '1' * 32}}
        helper = SimpleNamespace(anonymous_volumes_removed=lambda _: nullcontext(), disposable_project_volumes=lambda _: [])
        for ctx in (patch.dict(sys.modules, selfhost_fixture=helper), patch.object(self.db, 'run', side_effect=self.inspect),
                    patch.object(smoke, 'docker', side_effect=self.docker)):
            ctx.start()
            self.addCleanup(ctx.stop)

    def inspect(self, command, **kwargs):
        self.assertEqual(command[:2], ['docker', 'volume'])
        if command[2] == 'ls':
            output = '\n'.join(self.labels)
        else:
            self.assertEqual(command[2], 'inspect')
            output = json.dumps(dict(driver='local', options=None, labels=self.labels[command[-1]]))
        return subprocess.CompletedProcess(command, 0, output)

    def docker(self, *args):
        if args[:2] == ('volume', 'create'):
            self.assertNotIn(args[-1], self.labels)
            self.labels[args[-1]] = dict(args[i + 1].split('=', 1) for i, arg in enumerate(args) if arg == '--label')
            return args[-1]
        if args[:2] == ('volume', 'inspect'):
            return json.dumps(self.labels[args[-1]])
        if args[:2] == ('volume', 'ls'):
            return '\n'.join(name for name, labels in self.labels.items() if '--filter' not in args or
                              args[-1] in {f'label={k}={v}' for k, v in labels.items()})
        return ''

    def test_clone_reserves_a_distinct_keyring_and_detaches_only_its_users(self):
        self.assertIn(self.target + '\treserved\n', smoke.clone_volumes(self.config, self.worker, self.sources))
        smoke.reserve_clone_keyring(self.bundle, self.worker, self.config, self.sources, self.run_dir)
        self.assertNotEqual(self.db.read_identity(self.marker), '1' * 32)
        self.assertEqual(self.labels[self.source][self.db.KEYRING_LABEL], '1' * 32)
        with patch.object(smoke.subprocess, 'run') as calls:
            smoke.remove_keyring(self.bundle, self.worker)
        detach, delete = [call.args[0] for call in calls.call_args_list]
        self.assertEqual(detach[:5], ['docker', 'compose', '-p', self.worker, 'rm'])
        self.assertEqual(detach[-2:], ['db-init', 'postgres'])
        self.assertEqual(delete, ['docker', 'volume', 'rm', self.target])
        with self.assertRaisesRegex(ValueError, 'existing worker'):
            smoke.reserve_clone_keyring(self.bundle, self.worker, self.config, self.sources, self.run_dir)

    def test_source_mismatch_and_cancellation_never_delete_a_foreign_reservation(self):
        self.db.write_text(self.marker, '2' * 32)
        with self.assertRaisesRegex(ValueError, 'Wrong PostgreSQL'):
            smoke.reserve_clone_keyring(self.bundle, self.worker, self.config, self.sources, self.run_dir)
        self.assertNotIn(self.target, self.labels)
        self.labels[self.target] = dict(self.labels[self.source])
        with patch.object(smoke.subprocess, 'run') as calls:
            with self.assertRaisesRegex(ValueError, 'Wrong PostgreSQL'):
                smoke.remove_keyring(self.bundle, self.worker)
            self.labels[self.target][self.db.KEYRING_PROJECT] = self.worker
            self.labels[self.worker + '_postgres_data_19'] = {'com.docker.compose.project': self.worker}
            with self.assertRaisesRegex(RuntimeError, 'Wrong PostgreSQL'):
                smoke.cleanup_projects(self.run_dir)
            self.labels[self.target][self.db.KEYRING_LABEL] = '2' * 32
            self.labels[self.target]['com.docker.compose.project'] = self.worker
            with self.assertRaisesRegex(RuntimeError, 'Wrong PostgreSQL'):
                smoke.cleanup_projects(self.run_dir)
            calls.assert_not_called()  # An ambiguous installation keeps its data and keys together.

    def test_topology_owner_can_finish_cleanup_without_the_temporary_stack(self):
        project = 'chronicle-topology-3857'
        folder = self.run_dir / 'topology'
        folder.mkdir(mode=0o700)
        (folder / 'owned-projects').write_text(project + '\n')
        keyring = self.db.default_keyring(project)
        self.labels[keyring] = {**self.labels[self.source], self.db.KEYRING_PROJECT: project}
        with patch.object(smoke.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as calls:
            with self.assertRaisesRegex(RuntimeError, 'missing smoke keyring'):
                smoke.cleanup_projects(self.run_dir)
            calls.assert_not_called()
            self.db.write_text(folder / (project + '.keyring-reservation'), '1' * 32)
            smoke.cleanup_projects(self.run_dir)
            self.assertEqual(calls.call_args.args[0], ['docker', 'volume', 'rm', keyring])


class DrillContractTests(unittest.TestCase):
    def test_install_snapshot_preserves_root_only_files_in_the_offline_copy_container(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            run = Path(folder).resolve()
            shell = r"""
source "$1"
PROJECT=fixture-worker
postgres_image=verified-postgres
RUN_DIR=$PWD
BASE_INSTALL="$PWD/base install"
cp() { exit 91; }
docker() { printf '%s\n' "$@"; }
configure_resources() {
  [[ "$BUNDLE" == "$RUN_DIR/install/selfhost" && -d "$RUN_DIR/install" ]] || exit 92
  exit 0
}
clone_snapshot
"""
            command = ['bash', '-c', shell, 'fixture', str(ROOT / 'tests/smoke/selfhost-release-smoke.sh')]
            result = subprocess.run(command, cwd=run, check=True, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.stdout.splitlines(), [
                'run', '--rm', '--name', 'fixture-worker-clone-install',
                '--label', 'com.docker.compose.project=fixture-worker', '--user', '0', '--read-only',
                '--network', 'none', '--memory', '256m', '--entrypoint', '/bin/cp',
                '--mount', f'type=bind,source={run}/base install,target=/from,readonly',
                '--mount', f'type=bind,source={run}/install,target=/to',
                'verified-postgres', '-a', '/from/.', '/to/'])
            # An interrupted worker's existing destination must not be merged into a new copy.
            retry = subprocess.run(command, cwd=run, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(retry.returncode, 0)
            self.assertEqual(retry.stdout, '')

    def test_clone_uses_rendered_database_and_keyring_volumes(self):
        sources = {'postgres_data': 'base_data_19', 'postgres_tde_keyring': 'base_keys_19'}
        volumes = {key: {'name': 'worker_' + key + '_19'} for key in sources}
        config = {'volumes': volumes}
        self.assertEqual(smoke.clone_volumes(config, 'worker', sources),
                         'postgres_data\tbase_data_19\tworker_postgres_data_19\n'
                         'postgres_tde_keyring\tbase_keys_19\tworker_postgres_tde_keyring_19\n')
        for key in sources:
            with self.assertRaisesRegex(ValueError, 'requires both'):
                smoke.clone_volumes(config, 'worker', {key: sources[key]})
        volumes['postgres_data']['name'] = sources['postgres_data']
        with self.assertRaisesRegex(ValueError, 'isolated'):
            smoke.clone_volumes(config, 'worker', sources)

    def test_every_required_key_has_one_owner_and_resources_are_disjoint(self):
        constants = runpy.run_path(str(ROOT / 'scripts/build-selfhost-release.py'))
        plan = smoke.allocate(smoke.DRILLS, 'chronicle-release-smoke-test', [])
        smoke.validate_plan(plan, constants['SMOKE_REQUIRED_EVIDENCE'])
        mandatory = {key: value for drill in smoke.DRILLS if not drill.get('optional')
                     for key, value in drill['evidence'].items()}
        self.assertEqual(mandatory, constants['SMOKE_REQUIRED_EVIDENCE'])
        duplicate = json.loads(json.dumps(plan))
        duplicate[2]['resources']['ports'][0] = duplicate[1]['resources']['ports'][0]
        with self.assertRaisesRegex(ValueError, 'resource'):
            smoke.validate_plan(duplicate, constants['SMOKE_REQUIRED_EVIDENCE'])
        overlap = json.loads(json.dumps(plan))
        overlap[2]['resources']['core'] = str(ipaddress.ip_network(overlap[1]['resources']['core']).supernet())
        with self.assertRaisesRegex(ValueError, 'resource'):
            smoke.validate_plan(overlap, constants['SMOKE_REQUIRED_EVIDENCE'])
        missing = json.loads(json.dumps(plan))
        for drill in missing:
            drill['evidence'].pop('clean_restore', None)
        with self.assertRaisesRegex(ValueError, 'clean_restore'):
            smoke.validate_plan(missing, constants['SMOKE_REQUIRED_EVIDENCE'])

    def test_partial_selection_cannot_be_promoted_and_plan_owns_base_probes(self):
        release = runpy.run_path(str(ROOT / 'scripts/build-selfhost-release.py'))
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            run = Path(folder)
            (run / 'selfhost').mkdir()
            (run / 'selfhost/network-subnet.py').write_text('def docker_networks(): return []\ndef host_networks(*args): return []\n')
            archive = run / 'archive.tar.gz'
            archive.write_bytes(b'fixture archive')
            defaults = smoke.select_drills({})
            cases = [('', 'default', False, 'passed', 'true'),
                     ('', 'all', True, 'passed', 'true'),
                     ('k6', 'default', False, 'partial', 'false')]
            cases.extend((','.join(name for name in defaults if name not in ('base', missing)),
                          'default', False, 'partial', 'true') for missing in defaults if missing != 'base')
            for selection, topologies, extra, status, probes in cases:
                with self.subTest(selection=selection, topologies=topologies, extra=extra):
                    env = dict(os.environ, SELFHOST_SMOKE_DRILLS=selection, SELFHOST_SMOKE_TOPOLOGIES=topologies)
                    command = [sys.executable, str(ROOT / 'tests/smoke/selfhost_smoke.py')]
                    result = subprocess.run([*command, 'plan', folder, folder, 'fixture'], env=env, capture_output=True, text=True)
                    self.assertEqual(0, result.returncode, result.stderr)
                    fields = subprocess.check_output(['bash', '-c', 'source "$1"; echo "$BASE_BROWSER_UPLOAD_PROBES"',
                                                      '_', str(run / 'base/resources.sh')], text=True).strip()
                    self.assertEqual(probes, fields)
                    plan_file = run / 'plan.json'
                    plan = json.loads(plan_file.read_text())
                    self.assertEqual(probes == 'true', 'upload_security' in plan[0]['evidence'])
                    if extra:
                        plan_file.write_text(json.dumps([*plan, {'name': 'topology-extra'}]))
                    (run / 'merged-evidence.json').write_text(json.dumps(release['PROMOTION_REQUIRED_EVIDENCE']))
                    result = subprocess.run([*command, 'result', folder, 'revision', 'version',
                                             release['SMOKE_ARCHIVE_HASH_FIELD'], release['sha256'](archive)],
                                            capture_output=True, text=True)
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertIn(f'status={status}\n', (run / 'result.txt').read_text())
                    if status == 'passed':
                        release['require_smoke_result'](run / 'result.txt', archive)
                    else:
                        with self.assertRaises(SystemExit):
                            release['require_smoke_result'](run / 'result.txt', archive)

    def test_entry_waits_for_the_host_lock_before_allocating(self):
        for xdg in (None, 'runtime'):
            with self.subTest(xdg=xdg), tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
                home = Path(folder)
                (home / '.cache').mkdir()
                lock = home / '.cache/chronicle-selfhost-smoke.lock'
                with lock.open('w') as handle:
                    fcntl.flock(handle, fcntl.LOCK_EX)
                    env = dict(os.environ, HOME=folder, SELFHOST_SMOKE_RELEASE_ARCHIVE='',
                               SELFHOST_SMOKE_DRILLS='', SELFHOST_SMOKE_ROOT=str(home / 'runs'))
                    env.pop('XDG_RUNTIME_DIR', None)
                    if xdg:
                        env['XDG_RUNTIME_DIR'] = str(home / xdg)
                    process = subprocess.Popen(['bash', str(ROOT / 'tests/smoke/selfhost-release-smoke.sh')],
                                               env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                    try:
                        time.sleep(0.3)
                        self.assertIsNone(process.poll(), 'entry did not wait for the held host lock')
                    finally:
                        fcntl.flock(handle, fcntl.LOCK_UN)
                        output, _ = process.communicate(timeout=5)
                    self.assertIn('set SELFHOST_SMOKE_RELEASE_ARCHIVE', output)
                    self.assertNotEqual(0, process.returncode)
                    self.assertFalse((home / 'runs').exists())

    def test_background_child_does_not_keep_lock_after_smoke_shell_is_killed(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            home = Path(folder)
            ready = home / 'ready'
            stubs = home / 'stubs.sh'
            stubs.write_text('docker() { sleep 30 & printf "%s %s\\n" "$!" "$BASHPID" >"$STUB_READY.tmp"; '
                             'mv "$STUB_READY.tmp" "$STUB_READY"; wait; }\n')
            env = dict(os.environ, HOME=folder, XDG_RUNTIME_DIR=str(home / '.cache'), BASH_ENV=str(stubs),
                       STUB_READY=str(ready), SELFHOST_SMOKE_RELEASE_ARCHIVE='fixture', SELFHOST_SMOKE_DRILLS='',
                       **{f'SELFHOST_SMOKE_{name}_IMAGE': 'fixture' for name in ('BACKEND', 'FRONTEND', 'CADDY', 'BACKUP')})
            process = subprocess.Popen(['bash', str(ROOT / 'tests/smoke/selfhost-release-smoke.sh')],
                                       env=env, start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready.exists())
                child, shell = map(int, ready.read_text().split())
                lock = home / '.cache/chronicle-selfhost-smoke.lock'
                self.assertEqual(1, subprocess.run(['flock', '-n', str(lock), 'true'], timeout=5).returncode)
                os.kill(shell, signal.SIGKILL)
                process.communicate(timeout=5)
                os.kill(child, 0)
                self.assertEqual(0, subprocess.run(['flock', '-n', str(lock), 'true'], timeout=5).returncode,
                                 'background child kept the smoke lock after its shell exited')
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate(timeout=5)

    def test_parent_cleanup_waits_for_worker_drain_despite_repeated_signals(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            run = Path(folder)
            (run / 'base').mkdir()
            (run / 'base/duration-seconds').write_text('1')
            (run / 'slow').mkdir()
            (run / 'plan.json').write_text(json.dumps([
                dict(name='slow', state='empty', memory_mib=1100, evidence={}, resources={'project': 'slow'})]))
            worker = run / 'worker.sh'
            worker.write_text('''set -eu
drain() {
  trap '' TERM INT
  echo draining >>"$3/order"
  sleep 2
  echo drained >>"$3/order"
}
trap 'drain "$@"' EXIT
trap 'exit 143' TERM INT
echo "$BASHPID" >"$3/worker-ready.tmp"
mv "$3/worker-ready.tmp" "$3/worker-ready"
sleep 30 &
wait
''')
            binary = run / 'bin'
            binary.mkdir()
            docker = binary / 'docker'
            docker.write_text('#!/bin/sh\nexit 0\n')
            docker.chmod(0o755)
            (run / 'driver.py').write_text('''import signal
import sys
from pathlib import Path

driver = Path(sys.argv.pop(1))
sys.path.insert(0, str(driver.parent))
import selfhost_smoke

selfhost_smoke.memory_budget = lambda environment: 10000
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
signal.signal(signal.SIGINT, lambda *_: sys.exit(130))
selfhost_smoke.main()
''')
            parent = '''source "$1/tests/smoke/selfhost-release-smoke.sh"
RUN_DIR="$2" SMOKE_DRIVER="$1/tests/smoke/selfhost_smoke.py"
SMOKE_PASSED=false BUNDLE='' PROJECT='' TLS_PROXY_CONTAINER='' REDIRECT_SERVER_PID='' DOCKER_EVENT_PIDS=''
operator_crontab() { :; }
operator_crontab >"$RUN_DIR/crontab-before"
python3() {
  if [[ "${2:-}" == cleanup ]]; then echo projects >>"$RUN_DIR/order"; else command python3 "$@"; fi
}
trap cleanup EXIT
trap 'exit 143' TERM INT
command python3 "$RUN_DIR/driver.py" "$SMOKE_DRIVER" run "$RUN_DIR" "$RUN_DIR/worker.sh" &
driver_pid=$!
echo "$driver_pid" >"$RUN_DIR/driver-ready.tmp"
mv "$RUN_DIR/driver-ready.tmp" "$RUN_DIR/driver-ready"
wait "$driver_pid"
'''
            env = dict(os.environ, PATH=f'{binary}:{os.environ["PATH"]}')
            process = subprocess.Popen(['bash', '-c', parent, '_', str(ROOT), folder], env=env,
                                       start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                deadline = time.monotonic() + 5
                while (not all((run / name).exists() for name in ('worker-ready', 'driver-ready'))
                       and process.poll() is None and time.monotonic() < deadline):
                    time.sleep(0.02)
                self.assertTrue((run / 'worker-ready').exists())
                driver = int((run / 'driver-ready').read_text())
                os.kill(driver, signal.SIGINT)
                deadline = time.monotonic() + 5
                while not (run / 'order').exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue((run / 'order').exists())
                os.kill(driver, signal.SIGINT)
                # The real parent cleanup sends another TERM and waits before removing projects.
                process.send_signal(signal.SIGTERM)
                output, _ = process.communicate(timeout=8)
                self.assertEqual(143, process.returncode, output)
                self.assertEqual(['draining', 'drained', 'projects'], (run / 'order').read_text().splitlines(), output)
                self.assertIn('slow', json.loads((run / 'durations.json').read_text()))
            finally:
                for marker in ('worker-ready', 'driver-ready'):
                    if (run / marker).exists():
                        try:
                            os.killpg(int((run / marker).read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.communicate(timeout=5)

    def test_cleanup_exceptions_do_not_skip_later_projects(self):
        for failure in ('volumes', 'docker'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
                run = Path(folder)
                (run / 'plan.json').write_text(json.dumps([
                    dict(name=project, resources={'project': project}) for project in ('broken', 'healthy')]))
                def volumes(project):
                    if project == 'broken' and failure == 'volumes':
                        raise ValueError('volume inventory unavailable')
                    return []
                def query(*args):
                    if any(arg.endswith('=broken') for arg in args):
                        raise subprocess.CalledProcessError(1, ['docker', *args])
                    return 'healthy-container' if args[:2] == ('ps', '-aq') else ''
                helper = SimpleNamespace(disposable_project_volumes=volumes)
                with patch.dict(sys.modules, selfhost_fixture=helper), patch.object(smoke, 'docker', side_effect=query), \
                     patch.object(smoke.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as removal:
                    try:
                        smoke.cleanup_projects(run)
                    except Exception as error:
                        self.assertIn('broken', str(error))
                    else:
                        self.fail('cleanup did not report its failure')
                self.assertTrue(any('healthy-container' in call.args[0] for call in removal.call_args_list))

    def test_forced_kills_name_every_drill_and_host_routing_checks(self):
        for state, names in (('empty', ('one', 'two')), (smoke.HOST_GLOBAL, ('host-fixture',))):
            with self.subTest(state=state), tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
                run = Path(folder)
                (run / 'base').mkdir()
                (run / 'base/duration-seconds').write_text('1')
                plan = [dict(name=name, state=state, memory_mib=1100, resources={'project': name}) for name in names]
                for name in names:
                    (run / name).mkdir()
                (run / 'plan.json').write_text(json.dumps(plan))
                processes = [SimpleNamespace(pid=7000 + index, wait=unittest.mock.Mock(
                    side_effect=[subprocess.TimeoutExpired('fixture', 0), 0])) for index in range(len(names))]
                with patch.object(smoke, 'WORKER_DRAIN_SECONDS', 0.01, create=True), \
                     patch.object(smoke, 'memory_budget', return_value=10000), \
                     patch.object(smoke.subprocess, 'Popen', side_effect=processes), \
                     patch.object(smoke.os, 'killpg'), patch.object(smoke, 'docker', side_effect=RuntimeError('sampling failed')):
                    with self.assertRaises(RuntimeError) as raised:
                        smoke.run_drills(run, Path('unused'))
                message = str(raised.exception)
                self.assertIn('SIGKILL', message)
                for name in names:
                    self.assertIn(name, message)
                if state == smoke.HOST_GLOBAL:
                    self.assertIn('rp_filter', message)
                    self.assertIn('policy rout', message)

    def test_topology_fixture_restores_before_worker_removes_tmp_on_term(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            run = Path(folder)
            repo = run / 'repo'
            for relative in ('tests/security/run-all-security.sh', 'tests/security/security-runner-lib.sh',
                             'tests/security/lib/selfhost-python.sh', 'tests/security/lib/k6-fixture-trust.sh'):
                target = repo / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((ROOT / relative).read_bytes())
            fixture = repo / 'tests/deployment/selfhost-topology.sh'
            fixture.parent.mkdir(parents=True)
            fixture.write_text('''#!/usr/bin/env bash
set -Eeuo pipefail
restore() {
  trap '' TERM INT
  echo restoring >>"$STUB_ORDER"
  sleep 0.7
  if [[ -d "$TMPDIR" ]]; then echo restored >>"$STUB_ORDER"; else echo tmp-missing >>"$STUB_ORDER"; fi
}
trap restore EXIT
printf '%s\n' "$BASHPID" >"$STUB_READY.tmp"
mv "$STUB_READY.tmp" "$STUB_READY"
sleep 30
''')
            [drill] = smoke.allocate([dict(name='fixture', function='drill_topology', state=smoke.HOST_GLOBAL,
                                          memory_mib=1100, evidence={})], 'fixture-project', [])
            smoke.write_resources(drill, run / 'fixture')
            (run / 'plan.json').write_text(json.dumps([drill]))
            runtime = dict(ROOT_DIR=str(repo), SMOKE_DRIVER=str(ROOT / 'tests/smoke/selfhost_smoke.py'),
                           BASE_INSTALL=str(run / 'base-install'), postgres_image='fixture-image')
            (run / 'runtime.sh').write_text(''.join(f'{k}={shlex.quote(v)}\n' for k, v in runtime.items()))
            ready, order = run / 'ready', run / 'order'
            env = dict(os.environ, STUB_READY=str(ready), STUB_ORDER=str(order))
            stubs = run / 'stubs.sh'
            stubs.write_text('crontab() { :; }\ndocker() { :; }\n')
            env['BASH_ENV'] = str(stubs)
            process = subprocess.Popen(['bash', str(ROOT / 'tests/smoke/selfhost-release-smoke.sh'), '--drill', 'fixture', folder],
                                       env=env, start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready.exists())
                # The worker waits on the runner in the foreground; the runner waits on its background fixture.
                parent = subprocess.check_output(['ps', '-o', 'ppid=', '-p', ready.read_text().strip()], text=True).strip()
                self.assertNotEqual(str(process.pid), parent)
                os.killpg(process.pid, signal.SIGTERM)
                output, _ = process.communicate(timeout=8)
                self.assertEqual(143, process.returncode, output)
                self.assertEqual(['restoring', 'restored'], order.read_text().splitlines(), output)
                self.assertFalse((run / 'fixture/tmp').exists())
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.communicate()

    def test_every_published_compose_port_comes_from_the_allocator(self):
        with patch.object(sys, 'path', [str(ROOT / 'selfhost'), *sys.path]):
            from chronicle_ops.envfile import read_env
            from chronicle_ops.host_memory import rendered_services
            from chronicle_ops.release import current_owner, set_current_owner
            plan = smoke.allocate(smoke.DRILLS, 'chronicle-release-smoke-ports', [])
            bound = set()
            for drill in plan:
                if drill['state'] not in ('serial', 'snapshot'):
                    continue
                with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
                    bundle = Path(folder)
                    settings = bundle / '.env'
                    settings.write_bytes((ROOT / 'selfhost/.env.example').read_bytes())
                    set_current_owner(ROOT / 'selfhost', bundle)
                    r = drill['resources']
                    argv = ['snapshot_settings.py', folder, r['project'], *map(str, r['ports'][:3]),
                            r['edge'], r['core'].removesuffix('.0/24'), str(r['ports'][5])]
                    with patch.object(sys, 'argv', argv):
                        runpy.run_path(str(ROOT / 'tests/smoke/snapshot_settings.py'))
                    self.assertEqual(bundle.resolve(), current_owner(bundle))
                    environment = dict(read_env(settings), CHRONICLE_HOST_UID='1000', CHRONICLE_HOST_GID='1000',
                                       BACKUP_KEEP_DAYS='7', BACKUP_KEEP_WEEKS='4', BACKUP_KEEP_MONTHS='6',
                                       PRE_OP_BACKUP_KEEP_DAYS='14')
                    origin = Path.cwd()
                    try:
                        os.chdir(ROOT / 'selfhost')
                        services = rendered_services(environment, 'docker-compose.yml:overlays/mode-behind-proxy-internal.yml:overlays/backups.yml:overlays/monitoring.yml')
                    finally:
                        os.chdir(origin)
                    self.assertIsNotNone(services)
                    for service in services.values():
                        for port in service.get('ports', []):
                            binding = (port.get('host_ip'), int(port['published']))
                            self.assertIn(binding[1], r['ports'])
                            self.assertNotIn(binding, bound)
                            bound.add(binding)

    def test_memory_reservation_uses_measured_peak_with_headroom_or_cold_fallback(self):
        drill = {'name': 'disk', 'memory_mib': 6400}
        self.assertEqual(2500, smoke.memory_reservation(drill, {'disk': 2000}))
        self.assertEqual(6400, smoke.memory_reservation(drill, {}))
        self.assertEqual(1100, smoke.memory_reservation(drill, {'disk': 10}))

    def test_release_defaults_include_all_serial_drills(self):
        required = {'base', 'topology', 'restore', 'disk', 'credentials', 'certificates', 'guard',
                    'container-audit', 'fresh-volume', 'topology-no-forward', 'topology-source-preserving', 'k6'}
        self.assertEqual(required, set(smoke.select_drills({})))
        self.assertEqual(required, set(smoke.select_drills({'SELFHOST_SMOKE_TOPOLOGIES': 'all'})))
        self.assertEqual(['base', 'k6'], smoke.select_drills({'SELFHOST_SMOKE_DRILLS': 'k6'}))
        with self.assertRaises(ValueError):
            smoke.select_drills({'SELFHOST_SMOKE_DRILLS': 'typo'})

    def test_fragments_are_merged_only_when_all_drills_pass(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            run = Path(folder)
            plan = [dict(name='one', evidence={'proof': 'pass'})]
            (run / 'one').mkdir()
            fragment = run / 'one/evidence.json'
            fragment.write_text('{"proof":"pass"}')
            with self.assertRaises(ValueError):
                smoke.merge_evidence(plan, run)
            (run / 'one/passed').touch()
            self.assertEqual({'proof': 'pass'}, smoke.merge_evidence(plan, run))
            fragment.write_text('{"proof":"fail"}')
            with self.assertRaises(ValueError):
                smoke.merge_evidence(plan, run)


    def test_first_failure_stops_the_other_worker_and_does_not_merge(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            run = Path(folder)
            (run / 'base').mkdir()
            (run / 'base/duration-seconds').write_text('1')
            plan = [dict(name=name, state='empty', memory_mib=1100, evidence={}, resources={'project': name})
                    for name in ('fail', 'slow')]
            for drill in plan:
                (run / drill['name']).mkdir()
            (run / 'plan.json').write_text(json.dumps(plan))
            script = run / 'worker.sh'
            script.write_text('''#!/usr/bin/env bash
set -eu
if [[ "$2" == fail ]]; then sleep 0.2; exit 9; fi
trap 'echo stopped >"$3/slow/stopped"; exit 143' TERM
sleep 30 &
wait
''')
            started = time.monotonic()
            with patch.object(smoke, 'memory_budget', return_value=10000), patch.object(smoke, 'docker', return_value='fixture-container'), \
                 patch.object(smoke.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, stdout='\n')):
                with self.assertRaisesRegex(RuntimeError, 'fail.*drill.log'):
                    smoke.run_drills(run, script)
            self.assertLess(time.monotonic() - started, 5)
            self.assertTrue((run / 'slow/stopped').exists())
            self.assertFalse((run / 'merged-evidence.json').exists())
            self.assertIn('slow', json.loads((run / 'durations.json').read_text()))

    def test_cleanup_continues_after_failure_and_removes_only_owned_volumes(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            run = Path(folder)
            (run / 'plan.json').write_text(json.dumps([{'name': 'worker', 'resources': {'project': 'owned'}}]))
            helper = SimpleNamespace(disposable_project_volumes=lambda project: ['anonymous-owned'])
            def query(*args):
                if args == ('volume', 'ls', '-q'):
                    return 'anonymous-owned foreign-volume'
                return {'ps': 'owned-container', 'network': 'owned-network', 'volume': 'owned-volume'}[args[0]]
            def remove(args, **kwargs):
                return subprocess.CompletedProcess(args, 1 if args[1:3] == ['network', 'rm'] else 0)
            with patch.dict(sys.modules, selfhost_fixture=helper), patch.object(smoke, 'docker', side_effect=query), \
                 patch.object(smoke.subprocess, 'run', side_effect=remove) as removal:
                with self.assertRaisesRegex(RuntimeError, 'cleanup'):
                    smoke.cleanup_projects(run)
            commands = [call.args[0] for call in removal.call_args_list]
            self.assertTrue(any('anonymous-owned' in command for command in commands))
            self.assertTrue(any('owned-volume' in command for command in commands))
            self.assertFalse(any('foreign-volume' in command for command in commands))

    def test_worker_dispatch_and_cleanup_on_success_or_failure(self):
        for status, cleanup_status in ((0, 0), (1, 0), (0, 1)):
            with self.subTest(status=status, cleanup_status=cleanup_status), tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
                run = Path(folder)
                (run / 'keep').touch()
                fixture = dict(name='fixture', function='fixture_drill', state='empty', memory_mib=1100, evidence={'proof': 'pass'})
                [drill] = smoke.allocate([fixture], 'fixture-project', [])
                smoke.write_resources(drill, run / 'fixture')
                (run / 'plan.json').write_text(json.dumps([drill]))
                runtime = dict(ROOT_DIR=str(ROOT), SMOKE_DRIVER=str(ROOT / 'tests/smoke/selfhost_smoke.py'),
                               BASE_INSTALL=str(run / 'base-install'), postgres_image='fixture-image')
                (run / 'runtime.sh').write_text(''.join(f'{key}={shlex.quote(value)}\n' for key, value in runtime.items()))
                shell = ('fixture_status="$FIXTURE_STATUS"\ncleanup_status="$CLEANUP_STATUS"\ncrontab() { :; }\n'
                         'docker() { test "$cleanup_status" = 0 || return 1; chmod -R u+w "$TMPDIR"; }\n'
                         'fixture_drill() { (\n'
                         'trap \'test -d "$TMPDIR" && touch "$RUN_DIR/drill-cleaned"\' EXIT\n'
                         'mkdir -p "$TMPDIR/selfhost-topology/selfhost/tls"\n'
                         'touch "$TMPDIR/selfhost-topology/selfhost/.env" "$TMPDIR/selfhost-topology/selfhost/tls/fixture-state"\n'
                         'chmod a-w "$TMPDIR/selfhost-topology/selfhost/tls"\nexit "$fixture_status"\n); }\n')
                stubs = run / 'stubs.sh'
                stubs.write_text(shell)
                env = dict(os.environ, BASH_ENV=str(stubs), FIXTURE_STATUS=str(status), CLEANUP_STATUS=str(cleanup_status))
                result = subprocess.run(['bash', str(ROOT / 'tests/smoke/selfhost-release-smoke.sh'), '--drill', 'fixture', folder],
                                        env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(status or cleanup_status, result.returncode, result.stdout + result.stderr)
                self.assertTrue((run / 'fixture/drill-cleaned').exists())
                self.assertEqual(cleanup_status != 0, (run / 'fixture/tmp').exists())
                self.assertTrue((run / 'keep').exists())
                self.assertEqual(status == 0, (run / 'fixture/passed').exists())
                if status == cleanup_status == 0:
                    self.assertEqual({'proof': 'pass'}, smoke.merge_evidence([drill], run))

    def test_encrypted_backup_needs_a_new_matching_primary_receipt_and_completed_health_check(self):
        shell = f'source {shlex.quote(str(ROOT / "tests/smoke/selfhost-release-smoke.sh"))}\n' + r"""
BUNDLE=$PWD
docker() {
    case "$1" in
        inspect) echo just-started ;;
        logs) [[ "$*" == 'logs --since just-started backup' ]] || exit 71
              echo "$OUTPUT" ;;
        exec) [[ "$*" == *BACKUP_SUCCESS_MARKER* && "$*" == *'/selfcheck.py health'* && "$HEALTH" == ok ]] ;;
        *) exit 72 ;;
    esac
}
sleep() { exit 73; }
wait_encrypted_backup backup
"""
        with tempfile.TemporaryDirectory() as folder:
            backups = Path(folder) / 'backups'
            backups.mkdir()
            manifest = 'a' * 64
            (backups / '.chronicle-restic-verified.json').write_text(json.dumps({'manifest_id': manifest}))
            verified = f'Verified encrypted backup {manifest} at /backups/restic'
            scheduled = f'2026/12/15 06:47:59 34: {verified}'
            for output, health, expected in (
                    (verified, 'ok', 0),
                    (scheduled, 'ok', 0),
                    (scheduled, 'pending', 73),
                    (scheduled.replace(manifest, 'b' * 64), 'ok', 73),
                    (scheduled + '-other', 'ok', 73),
                    ('unverified: ' + verified, 'ok', 73),
                    (verified, 'pending', 73),
                    (verified.replace(manifest, 'b' * 64), 'ok', 73),
                    (verified.replace('/backups/', '/copy/'), 'ok', 73),
                    ('Restore self-check OK', 'ok', 73),
                    ('Encrypted backup check failed: fixture', 'ok', 1)):
                with self.subTest(output=output, health=health):
                    result = subprocess.run(['bash', '-c', shell], cwd=folder, text=True, timeout=10,
                                            env=dict(os.environ, OUTPUT=output, HEALTH=health),
                                            capture_output=True, check=False)
                    self.assertEqual(expected, result.returncode, result.stderr)

    def test_guard_and_monitoring_share_a_drill_and_monitoring_failure_is_fatal(self):
        guard = next(drill for drill in smoke.DRILLS if 'internal_guard_rate_limit' in drill['evidence'])
        self.assertTrue({'monitoring_data_path', 'dashboard_headers'} <= guard['evidence'].keys())
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            (Path(folder) / '.env').write_text('RATE_LIMIT_GUARD_EVENTS=5\n')
            shell = (f'source {shlex.quote(str(ROOT / "tests/smoke/selfhost-release-smoke.sh"))}\n' + r'''
MONITORING=false SMOKE_PASSWORD=synthetic
docker() { :; }
fail() { exit 1; }
curl_internal() {
  case "$1" in
    /chronicle/)
      test ! -e guard-started || return 8
      if [[ " $* " == *' -D '* ]]; then
        printf '%s\n' "Content-Security-Policy: default-src 'self'" 'Cache-Control: no-cache'
      else printf '%s\n' '<script src="/chronicle/chunk-fixture.js"></script>'; fi ;;
    /chronicle/chunk-fixture.js) printf '%s\n' 'Cache-Control: public, max-age=31536000, immutable' ;;
    */auth/*)
      touch guard-started
      cat >/dev/null
      if [[ " $* " == *' -D '* ]]; then
        printf '%s\n' 'HTTP/1.1 429' 'Content-Security-Policy: fixture' 'X-Content-Type-Options: nosniff'
      else printf '%s\n' 429; fi ;;
    *) exit 8 ;;
  esac
}
drill_monitoring() { echo reached >monitoring-called; return 9; }
''' + '\ndrill_guard\n')
            result = subprocess.run(['bash', '-c', shell], cwd=folder, capture_output=True, text=True, timeout=10)
            self.assertEqual(9, result.returncode, result.stdout + result.stderr)
            self.assertTrue((Path(folder) / 'monitoring-called').exists())

    def test_monitoring_target_requires_the_right_healthy_job_and_a_new_sample(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            run = Path(folder)
            targets = [dict(labels={'job': job}, health=health, lastScrape=stamp) for job, health, stamp in
                       [('other', 'up', '2026-01-01T00:00:01Z'),
                        ('chronicle-backend', 'down', '2026-01-01T00:00:01Z'),
                        ('chronicle-backend', 'up', '2026-01-01T00:00:00Z'),
                        ('chronicle-backend', 'up', '2026-01-01T00:00:01Z')]]
            payloads = [{'status': 'success', 'data': {'activeTargets': [target]}} for target in targets]
            (run / 'targets.json').write_text(json.dumps(payloads))
            (run / 'index').write_text('0')
            shell = (f'source {shlex.quote(str(ROOT / "tests/smoke/selfhost-release-smoke.sh"))}\n'
                     "fail() { printf '%s\\n' \"$*\" >&2; exit 1; }\n"
                     "sleep() { :; }\n"
                     "docker() { local index; index=$(cat \"$RUN_DIR/index\"); "
                     "printf '%s' \"$((index + 1))\" >\"$RUN_DIR/index\"; "
                     "jq -c --argjson index \"$index\" '.[$index] // .[-1]' \"$RUN_DIR/targets.json\"; }\n" +
                     "\nwait_monitoring_target chronicle-backend \"$1\" 2026-01-01T00:00:00Z\n")
            env = dict(os.environ, RUN_DIR=folder)
            result = subprocess.run(['bash', '-c', shell, '_', '5'], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertEqual('4', (run / 'index').read_text())
            (run / 'targets.json').write_text(json.dumps(payloads[:1]))
            result = subprocess.run(['bash', '-c', shell, '_', '0'], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(1, result.returncode)
            self.assertIn('chronicle-backend', result.stderr)

    def test_fresh_volume_runner_rejects_skips_and_accepts_a_running_check(self):
        inventory = runpy.run_path(str(ROOT / 'tests/selfhost-py/run_suite.py'))
        for skipped in (False, True):
            with self.subTest(skipped=skipped), tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
                root = Path(folder)
                scripts = root / 'tests/smoke'
                suites = root / 'tests/selfhost-py'
                scripts.mkdir(parents=True)
                suites.mkdir()
                wrapper = scripts / 'fresh_volume_restore.py'
                wrapper.write_bytes((ROOT / 'tests/smoke/fresh_volume_restore.py').read_bytes())
                for name in ('run_suite.py', 'selfhost_fixture.py', 'fixture_ownership.py'):
                    (suites / name).write_bytes((ROOT / 'tests/selfhost-py' / name).read_bytes())
                for module, inputs in inventory['REQUIRED_SUBMODULE_INPUTS'].items():
                    for path in inputs:
                        (root / module / path).mkdir(parents=True)
                (suites / 'chronicle_ops.py').write_text("ORIGIN = 'bundle'\n")
                (root / 'selfhost').mkdir()
                (root / 'selfhost/chronicle_ops.py').write_text("ORIGIN = 'checkout'\n")
                decorator = '    @unittest.skip("missing fixture tool")\n' if skipped else ''
                (suites / 'test_restore_schemas.py').write_text(
                    'import unittest, sys\nfrom pathlib import Path\n'
                    'sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "selfhost"))\n'
                    'import chronicle_ops\ndef postgres_image(): return "unused"\n'
                    'class FreshVolumeRestoreTests(unittest.TestCase):\n    network_options = ()\n' + decorator +
                    '    def test_proof(self): self.assertEqual("bundle", chronicle_ops.ORIGIN)\n'
                    'class FreshSensorRestoreTests(FreshVolumeRestoreTests): pass\n')
                env = dict(os.environ, PYTHONPATH=str(suites), PYTHONDONTWRITEBYTECODE='1')
                result = subprocess.run([sys.executable, '-s', str(wrapper), 'fixture-project', 'fixture-image'],
                                        env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(1 if skipped else 0, result.returncode, result.stdout + result.stderr)
                self.assertIn('Ran 2 tests', result.stderr)
                self.assertEqual(skipped, 'Required operator checks were skipped' in result.stderr)

    def test_nightly_propagates_a_budget_failure_and_keeps_the_log(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            root = Path(folder)
            (root / 'scripts').mkdir()
            (root / 'selfhost').symlink_to(ROOT / 'selfhost', target_is_directory=True)
            (root / 'tests/smoke').mkdir(parents=True)
            nightly = root / 'scripts/nightly-k6.sh'
            nightly.write_bytes((ROOT / 'scripts/nightly-k6.sh').read_bytes())
            worker = root / 'tests/smoke/selfhost-release-smoke.sh'
            worker.write_text('test "$SELFHOST_SMOKE_DRILLS" = k6 || exit 1\n'
                              'test "$SELFHOST_SMOKE_MONITORING" = true || exit 2\n'
                              'for component in BACKEND FRONTEND CADDY BACKUP POSTGRES GRAFANA FLUENTBIT; do\n'
                              '  variable=SELFHOST_SMOKE_${component}_IMAGE\n'
                              '  test "${!variable}" = "${component,,}@sha256:fixture" || exit 3\n'
                              'done\n'
                              'echo "k6 latency budget breached"\nexit 99\n')
            binary = root / 'bin'
            binary.mkdir()
            cap = binary / 'cap'
            cap.write_text('#!/usr/bin/env bash\nexec "$@"\n')
            cap.chmod(0o755)
            archive = root / 'chronicle-selfhost-fixture.tar.gz'
            images = {
                name: f'{name}@sha256:fixture' for name in
                ('backend', 'frontend', 'caddy', 'backup', 'postgres', 'grafana', 'fluentbit')
            }

            def write_archive():
                content = json.dumps({'images': images}).encode()
                with tarfile.open(archive, 'w:gz') as handle:
                    member = tarfile.TarInfo('chronicle-selfhost-fixture/release-manifest.json')
                    member.size = len(content)
                    handle.addfile(member, io.BytesIO(content))

            write_archive()
            env = dict(os.environ, PATH=f'{binary}:{os.environ["PATH"]}', SELFHOST_SMOKE_ROOT=str(root / 'runs'))
            result = subprocess.run(['bash', str(nightly), str(archive)], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(99, result.returncode, result.stdout + result.stderr)
            [log] = (root / 'runs/nightly-logs').glob('*.log')
            self.assertIn('k6 latency budget breached', log.read_text())
            del images['grafana']
            write_archive()
            result = subprocess.run(['bash', str(nightly), str(archive)], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(1, result.returncode, result.stdout + result.stderr)
            self.assertIn('missing or invalid grafana image pin', result.stderr)
            self.assertNotIn('k6 latency budget breached', result.stdout)


class SmokePreflightTests(unittest.TestCase):
    def test_release_prerequisites(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            root = Path(folder)
            (root / 'chronicle-web').mkdir()
            (root / 'toolchain-manifest.yaml').write_text('python: "99.0"\n')
            checks = [
                ('require_smoke_python', 'Python 99.0'),
                ('PATH=/nonexistent; require_smoke_browser', 'node'),
                ('node() { return 1; }; bunx() { :; }; require_smoke_browser', 'Chromium'),
            ]
            for command, message in checks:
                with self.subTest(command=command):
                    result = subprocess.run(
                        ['bash', '-c', 'source "$1"; ROOT_DIR=$2; ' + command, 'fixture',
                         str(ROOT / 'tests/smoke/selfhost-release-smoke.sh'), folder],
                        capture_output=True, text=True, timeout=10)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr)


if __name__ == '__main__':
    unittest.main()

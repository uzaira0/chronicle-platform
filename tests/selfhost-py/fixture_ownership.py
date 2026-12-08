"""Track the Docker resources owned by an operator test run."""

import atexit
import fcntl
import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_active = None
_label_prefix = 'com.chronicle.test.'
_anon_name = re.compile(r'[0-9a-f]{64}\Z')
_owner_keys = {f'{_label_prefix}{key}' for key in ('run', 'pid', 'host', 'session')}


def _docker(*args, check=True):
    return subprocess.run(['docker', *args], capture_output=True, text=True, check=check, timeout=60)


def _identity(text):
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def _docker_host():
    if os.environ.get('DOCKER_HOST') and not os.environ.get('DOCKER_CONTEXT'):
        return os.environ['DOCKER_HOST']
    return _docker('context', 'inspect', '--format', '{{.Endpoints.docker.Host}}').stdout.strip()


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _filters(labels):
    return [part for key, value in labels.items() for part in ('--filter', f'label={key}={value}')]


def _containers(labels):
    return _docker('ps', '-aq', '--no-trunc', *_filters(labels)).stdout.split()


def _volumes(labels):
    return set(_docker('volume', 'ls', '-q', *_filters(labels)).stdout.split())


def _anonymous_mounts(container, labels):
    fmt = '\t'.join(f'{{{{json .{field}}}}}' for field in (
        'Config.Labels', 'Mounts', 'HostConfig.Mounts', 'HostConfig.Binds', 'HostConfig.VolumesFrom',
    ))
    result = _docker('inspect', '--format', fmt, container, check=False)
    if result.returncode:
        if 'no such' in result.stderr.lower():
            return set()  # an automatic --rm container already disappeared
        result.check_returncode()
    actual, mounts, explicit, binds, borrowed = [json.loads(field) for field in result.stdout.strip().split('\t')]
    if borrowed or any((actual or {}).get(key) != value for key, value in labels.items()):
        return set()
    sources = {mount.get('Source') for mount in explicit or []}
    sources.update(bind.split(':', 1)[0] for bind in binds or [])
    return {mount['Name'] for mount in mounts or [] if mount.get('Type') == 'volume'
            and _anon_name.fullmatch(mount.get('Name', '')) and mount['Name'] not in sources}


def _write_record(path, labels, anonymous):
    part = path.with_suffix('.part')
    part.write_text(json.dumps({'labels': labels, 'anonymous': sorted(anonymous)}) + '\n')
    part.replace(path)


class FixtureOwnership:
    def __init__(self, directory, run):
        self.directory = Path(directory)
        self.path = self.directory / run / 'ownership.json'
        session = (os.environ.get('ORCA_AGENT_SESSION_ID') or os.environ.get('CODEX_SESSION_ID')
                   or os.environ.get('ATUIN_SESSION') or str(os.getsid(0)))
        self.labels = {f'{_label_prefix}run': run, f'{_label_prefix}pid': str(os.getpid()),
                       f'{_label_prefix}session': _identity(session)}
        self.anonymous = set()
        self.lock = threading.Lock()
        self.watcher = None
        self.reader = None
        self.watcher_error = None

    def _host(self):
        return _identity(socket.gethostname() + '\n' + _docker_host())

    def _write(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _write_record(self.path, self.labels, self.anonymous)

    def _watch(self):
        try:
            for line in self.watcher.stdout:
                found = _anonymous_mounts(line.strip(), self.labels)
                if found:
                    with self.lock:
                        self.anonymous.update(found)
                        self._write()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self.watcher_error = error

    def start(self):
        if self.watcher is None:
            self.labels[f'{_label_prefix}host'] = self._host()
            self._write()
            self.watcher = subprocess.Popen(
                ['docker', 'events', '--since', str(int(time.time())), '--filter', 'type=container',
                 '--filter', 'event=create', *_filters(self.labels), '--format', '{{.Actor.ID}}'],
                stdout=subprocess.PIPE, text=True,
            )
            atexit.register(self._stop_watcher)
            self.reader = threading.Thread(target=self._watch, daemon=True)
            self.reader.start()
        return self.labels.copy()

    def capture(self):
        if self.watcher is not None:
            with self.lock:
                for container in _containers(self.labels):
                    self.anonymous.update(_anonymous_mounts(container, self.labels))
                self._write()

    def _remove(self, path, labels, anonymous):
        containers = _containers(labels)
        anonymous = set(anonymous)
        discovery_errors = []
        for container in containers:
            try:
                anonymous.update(_anonymous_mounts(container, labels))
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                discovery_errors.append(error)
        # Persist the discovered mounts before removing their last source of ownership information.
        _write_record(path, labels, anonymous)
        volumes = anonymous | _volumes(labels)
        if containers:
            _docker('rm', '-f', '-v', *containers, check=False)
        remaining = set(_docker('volume', 'ls', '-q').stdout.split()) & volumes
        for volume in sorted(remaining):
            users = _docker('ps', '-aq', '--filter', 'volume=' + volume).stdout.split()
            if not users:
                _docker('volume', 'rm', volume, check=False)
        remaining = set(_docker('volume', 'ls', '-q').stdout.split()) & volumes
        containers = _containers(labels)
        if remaining or containers:
            raise RuntimeError(f'Fixture ownership {path} still has containers {containers} or volumes {sorted(remaining)}')
        path.unlink()
        path.parent.rmdir()
        if discovery_errors:
            raise RuntimeError(f'Could not inspect all mounts for {path}') from discovery_errors[0]

    def sweep(self):
        if not self.directory.is_dir():
            return
        with (self.directory / '.sweep.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._sweep_records()

    def _sweep_records(self):
        for path in sorted(self.directory.glob('*/ownership.json')):
            if path.is_symlink() or path.parent.is_symlink():
                continue
            record = json.loads(path.read_text())
            labels = record['labels']
            if set(labels) != _owner_keys or any(not _anon_name.fullmatch(name) for name in record['anonymous']):
                continue
            if labels.get(f'{_label_prefix}session') != self.labels[f'{_label_prefix}session']:
                continue
            if labels.get(f'{_label_prefix}host') != self._host():
                continue
            run, pid = labels.get(f'{_label_prefix}run'), labels.get(f'{_label_prefix}pid', '')
            if run != path.parent.name or not re.fullmatch(r'[0-9a-f]{12}', run) or not re.fullmatch(r'[1-9]\d*', pid):
                continue
            if not _alive(int(pid)):
                self._remove(path, labels, record['anonymous'])

    def _stop_watcher(self):
        if self.watcher.poll() is not None:
            return False
        self.watcher.terminate()
        try:
            self.watcher.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.watcher.kill()
            self.watcher.wait(timeout=10)
        return True

    def finish(self):
        if self.watcher is None:
            return
        stopped = self._stop_watcher()
        atexit.unregister(self._stop_watcher)
        self.reader.join(timeout=65)
        if self.reader.is_alive():
            raise RuntimeError(f'Fixture Docker event reader did not finish: {self.path}')
        self._remove(self.path, self.labels, self.anonymous)
        if self.watcher_error is not None:
            raise self.watcher_error
        exit_code = self.watcher.returncode
        if not stopped or exit_code not in (-signal.SIGTERM, 128 + signal.SIGTERM):
            raise RuntimeError(f'Fixture Docker event reader exited {exit_code}: {self.path}')


def fixture_labels():
    return _active.start() if _active else {}


def capture_fixture_mounts():
    if _active:
        _active.capture()


@contextmanager
def own_fixture_run(directory, run):
    global _active
    tracker = FixtureOwnership(directory, run)
    tracker.sweep()
    previous = _active
    _active = tracker

    def terminate(signum, _frame):
        raise KeyboardInterrupt(f'Fixture run received signal {signum}')

    handler = signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        try:
            tracker.finish()
        finally:
            signal.signal(signal.SIGTERM, handler)
            _active = previous

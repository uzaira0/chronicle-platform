"""A fake `docker` executable for operator tests that start, wait on and inspect Compose services.

The shim records each invocation as one JSON line and answers the Compose subcommands the operator
uses: `config --services`, `up` (failing `--wait` while a listed service is unhealthy), `ps` with a
Go-style --format template, `run`, `stop` and `down`. Monitoring services appear in the
configuration only when overlays/monitoring.yml is among the selected files, and db-backup only
with overlays/backups.yml, as with real Compose. A `starting` service is still in its start period
(db-backup taking its first dump): `--wait` on it times out, and `ps` reports it running, starting.
An `uncreated` service is one Compose cannot create (a network it needs cannot be made): `up`
naming it prints `up_stderr` and exits 1, and `ps` has no row for it.
Engine, containerd and runc versions answer `docker version --format` and `docker info --format`.
"""

import json
import os
from pathlib import Path
import sys

CORE = ['config-guard', 'cert-init', 'postgres', 'db-init', 'migrate', 'backend', 'web']
MONITORING = ['health-probe', 'monitoring-cert-init', 'monitoring-config', 'docker-socket-proxy', 'cadvisor',
              'operational-probe', 'metrics-exporter', 'victoriametrics', 'victorialogs', 'fluent-bit', 'grafana']
ONE_SHOT = {'config-guard', 'cert-init', 'db-init', 'migrate', 'health-probe', 'monitoring-cert-init', 'monitoring-config'}
MONITORING_OVERLAY = 'overlays/monitoring.yml'
BACKUPS = ['db-backup']
BACKUPS_OVERLAY = 'overlays/backups.yml'
POSTGRES_CONTAINER = 'a' * 64
POSTGRES_IMAGE = 'chronicle-selfhost-postgres:source-' + 'e' * 16
POSTGRES_IMAGE_ID = 'sha256:' + 'd' * 64
POSTGRES_CONFIG_HASH = 'c' * 64

SHIM = '''#!{python}
import sys
sys.path.insert(0, {tests!r})
from compose_shim import main
sys.exit(main(sys.argv[1:]))
'''


def install_source_git(directory):
    """The source revision and tree match the fixture's local PostgreSQL image labels."""
    git = Path(directory) / 'git'
    git.write_text('#!/bin/sh\n[ "$1" = -C ] && [ "$3 $4 $5" = "rev-parse HEAD HEAD^{tree}" ] || exit 1\n'
                   f'printf "%s\\n" {"e" * 40} {"f" * 40}\n')
    git.chmod(0o755)


def install(directory, *, unhealthy=(), versions=None, starting=(), uncreated=(), up_stderr='', postgres_stopped=False):
    """Write `docker` into directory and return the environment entries that select it."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    docker = directory / 'docker'
    docker.write_text(SHIM.format(python=sys.executable, tests=str(Path(__file__).resolve().parent)))
    docker.chmod(0o755)
    install_source_git(directory)
    scenario = directory / 'scenario.json'
    scenario.write_text(json.dumps({'unhealthy': list(unhealthy), 'versions': versions or {}, 'starting': list(starting),
                                    'uncreated': list(uncreated), 'up_stderr': up_stderr,
                                    'postgres_stopped': postgres_stopped}))
    log = directory / 'docker.log'
    log.write_text('')
    return {'PATH': str(directory) + os.pathsep + os.environ['PATH'],
            'FAKE_DOCKER_SCENARIO': str(scenario), 'FAKE_DOCKER_LOG': str(log)}


def calls(environment):
    return [json.loads(line) for line in Path(environment['FAKE_DOCKER_LOG']).read_text().splitlines()]


def compose_calls(environment, verb):
    """Compose invocations of one subcommand, as (global options, subcommand arguments)."""
    found = []
    for args in calls(environment):
        if args[:1] != ['compose']:
            continue
        files, command = parse_compose(args[1:])
        if command[:1] == [verb]:
            found.append(command)
    return found


def parse_compose(args):
    files, index = [], 0
    while index < len(args):
        if args[index] in ('--env-file', '--project-name', '-p', '--profile', '--progress'):
            index += 2
        elif args[index] == '-f':
            files.append(args[index + 1])
            index += 2
        else:
            break
    return files, args[index:]


def selected_files(files):
    if files:
        return files
    selection = os.environ.get('COMPOSE_FILE')
    if selection is None and Path('.env').is_file():
        for line in Path('.env').read_text().splitlines():
            if line.startswith('COMPOSE_FILE='):
                selection = line.partition('=')[2].strip().strip("'\"")
    return [name for name in (selection or 'docker-compose.yml').split(':') if name]


def render(template, row):
    for key, text in row.items():
        template = template.replace('{{.' + key + '}}', text)
    return template.replace('\\t', '\t')


def postgres_inspection(directory, status, image=POSTGRES_IMAGE):
    return {'status': status, 'hostname': POSTGRES_CONTAINER[:12], 'pgdata': 'PGDATA=/data/db',
            'image': image, 'image_id': POSTGRES_IMAGE_ID, 'command': ['postgres'], 'entrypoint': ['/entrypoint'],
            'labels': {'com.docker.compose.project': 'fixture', 'com.docker.compose.service': 'postgres',
                       'com.docker.compose.config-hash': POSTGRES_CONFIG_HASH,
                       'com.docker.compose.project.working_dir': str(directory)}}


def main(args):
    scenario = json.loads(Path(os.environ['FAKE_DOCKER_SCENARIO']).read_text())
    with open(os.environ['FAKE_DOCKER_LOG'], 'a') as log:
        log.write(json.dumps(args) + '\n')
    versions = scenario['versions']
    if args[:1] in (['version'], ['info']) and '--format' in args:
        answer = versions.get(args[args.index('--format') + 1])
        if answer is None:
            return 1
        print(answer)
        return 0
    if args == ['volume', 'ls', '-q']:
        if not scenario.get('missing_volume'):
            print('fixture_postgres_data')
        print('fixture_postgres_tde_keyring')
        return 0
    if args[:1] == ['run'] and args[-1] == 'cat /data/db/PG_VERSION && postgres --version':
        print('18\npostgres (PostgreSQL) 18.7')
        return 0
    if args[:1] == ['run'] and 'pg_controldata' in args[-1]:
        print('Database system identifier: 123')
        return 0
    if args[:2] == ['image', 'inspect'] and args[-1] in (POSTGRES_IMAGE, POSTGRES_IMAGE_ID):
        print(json.dumps({'id': POSTGRES_IMAGE_ID, 'entrypoint': ['/entrypoint'],
                          'labels': {'org.opencontainers.image.revision': 'e' * 40,
                                     'io.chronicle.source.inputs-tree': 'f' * 40}}))
        return 0
    stopped = scenario.get('postgres_stopped')
    if args[:1] == ['start']:
        if args[1:] != [POSTGRES_CONTAINER] or not stopped:
            return 1
        scenario['postgres_stopped'] = False
        Path(os.environ['FAKE_DOCKER_SCENARIO']).write_text(json.dumps(scenario))
        return 0
    if args[:1] == ['inspect'] and args[-1] == POSTGRES_CONTAINER:
        if 'Mounts' in args[-2]:
            print(json.dumps([{'Destination': '/data/db', 'Type': 'volume',
                               'Name': scenario.get('mount', 'fixture_postgres_data')},
                              {'Destination': '/var/lib/postgresql/tde-keyring', 'Type': 'volume',
                               'Name': 'fixture_postgres_tde_keyring'}]))
        elif '.Config.Hostname' in args[-2]:
            print(json.dumps(postgres_inspection(scenario['postgres_directory'], 'exited' if stopped else 'running')))
        elif stopped:
            print('exited')
        else:
            health = 'unhealthy' if 'postgres' in scenario['unhealthy'] else 'healthy'
            print(('running ' if '.State.Status' in args[-2] else '') + health)
        return 0
    if args[:1] == ['exec']:
        if stopped or args[:3] != ['exec', '-i', POSTGRES_CONTAINER] or 'pg_control_system()' not in sys.stdin.read():
            return 1
        print('123')
        return 0
    if args[:1] != ['compose']:
        return 0  # docker ps/inspect/rm for interrupted-recreate cleanup find nothing.
    files, command = parse_compose(args[1:])
    if command[:1] == ['version']:
        print(versions.get('compose', '2.30.0'))
        return 0
    selection = selected_files(files)
    monitoring = any(name == MONITORING_OVERLAY or name.endswith('/' + MONITORING_OVERLAY) for name in selection)
    backups = any(name == BACKUPS_OVERLAY or name.endswith('/' + BACKUPS_OVERLAY) for name in selection)
    configured = CORE + (BACKUPS if backups else []) + (MONITORING if monitoring else [])
    unhealthy = set(scenario['unhealthy'])
    starting = set(scenario.get('starting', ()))
    uncreated = set(scenario.get('uncreated', ()))
    verb = command[0] if command else ''
    listed = [arg for arg in command[1:] if arg in configured]
    if verb == 'run' and 'cert-init' in listed and scenario.get('lose_after_preflight'):
        scenario['missing_volume'] = True
        Path(os.environ['FAKE_DOCKER_SCENARIO']).write_text(json.dumps(scenario))
    if verb == 'ls':
        print('[]')
        return 0
    if verb == 'config':
        if '--services' in command:
            print('\n'.join(configured))
        elif command[1:] == ['--hash', 'postgres']:
            print('postgres', POSTGRES_CONFIG_HASH)
        else:
            services = {name: {} for name in configured}
            services['config-guard'] = dict(environment={'RELEASE_VERSION': 'development'})
            keyring = dict(type='volume', target='/var/lib/postgresql/tde-keyring', source='postgres_tde_keyring')
            services['db-init'] = dict(volumes=[keyring])
            services['postgres'] = dict(image=POSTGRES_IMAGE, command=['postgres'],
                                        volumes=[dict(type='volume', target='/data/db', source='postgres_data'), keyring])
            volumes = {key: dict(name='fixture_' + key) for key in ('postgres_data', 'postgres_tde_keyring')}
            print(json.dumps(dict(name='fixture', services=services, volumes=volumes)))
        return 0
    if verb == 'up':
        if uncreated & set(listed):
            sys.stderr.write(scenario.get('up_stderr', ''))
            return 1
        failed = [name for name in listed if name in unhealthy]
        if '--exit-code-from' in command and command[command.index('--exit-code-from') + 1] in failed:
            return 1
        if '--wait' in command and failed:
            print(f'container fixture-{failed[0]}-1 is unhealthy', file=sys.stderr)
            return 1
        slow = [name for name in listed if name in starting]
        if '--wait' in command and slow:
            print(f'container fixture-{slow[0]}-1 did not become healthy in time (timeout)', file=sys.stderr)
            return 1
        return 0
    if verb == 'ps':
        services = [name for name in listed or configured if name not in uncreated]
        if '-q' in command and listed == ['postgres']:
            if services and (not stopped or '--all' in command):
                # The caller can inspect this release from a different working directory.
                scenario['postgres_directory'] = str(Path.cwd())
                Path(os.environ['FAKE_DOCKER_SCENARIO']).write_text(json.dumps(scenario))
                print(POSTGRES_CONTAINER)
            return 0
        if '--services' in command:
            print('\n'.join(name for name in services if name not in ONE_SHOT))
            return 0
        template = command[command.index('--format') + 1] if '--format' in command else '{{.Service}}'
        for name in services:
            if name in ONE_SHOT:
                row = dict(Service=name, State='exited', Health='', ExitCode='0', Status='Exited (0)')
            elif name in unhealthy:
                row = dict(Service=name, State='running', Health='unhealthy', ExitCode='0', Status='Up (unhealthy)')
            elif name in starting:
                row = {'Service': name, 'State': 'running', 'Health': 'starting', 'ExitCode': '0', 'Status': 'Up (health: starting)'}
            else:
                row = dict(Service=name, State='running', Health='healthy', ExitCode='0', Status='Up (healthy)')
            print(render(template, row))
        return 0
    return 0

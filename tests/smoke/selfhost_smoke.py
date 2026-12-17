#!/usr/bin/env python3
"""Small inventory, allocator and scheduler for the Bash release smoke."""
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import time

SNAPSHOT = 'snapshot'
FRESH_TOPOLOGY = 'fresh-topology'
HOST_GLOBAL = 'host-global'
# Deni peaks: 1647 MiB; disk 1544 MiB + 256 MiB tmpfs. Add 25% and round up.
SNAPSHOT_MEMORY_MIB = 2304
# Compose teardown and the topology fixture's host-route restore can take several minutes.
WORKER_DRAIN_SECONDS = 900

# Evidence belongs to the assertion block that proves it, including the serial base.
DRILLS = [
    dict(name='base', function=None, state='serial', memory_mib=6400, evidence=dict.fromkeys(
        ('source_free_archive', 'fresh_install', 'external_boundary_verify', 'android_download', 'upload_security'), 'pass')
         | {'monitoring': 'true', 'database_encoding': 'UTF8'}),
    dict(name='topology', function='drill_topology', state=FRESH_TOPOLOGY, memory_mib=7000, evidence={'selfhost_topology': 'pass'}),
    dict(name='restore', function='drill_restore', state=SNAPSHOT, memory_mib=SNAPSHOT_MEMORY_MIB, evidence=dict.fromkeys(
        ('same_build_backup_restore', 'tde_rotation_restart_continuity', 'tde_rotated_keyring_backup',
         'restart_order_recovery', 'clean_restore', 'keyless_volume_fails', 'post_restore_verify'), 'pass')),
    dict(name='disk', function='drill_disk', state=SNAPSHOT, bounded_postgres=True, memory_mib=SNAPSHOT_MEMORY_MIB, evidence=dict.fromkeys(('disk_full_recovery', 'inode_full_recovery'), 'pass')),
    dict(name='credentials', function='drill_credentials', state=SNAPSHOT, memory_mib=SNAPSHOT_MEMORY_MIB, evidence=dict.fromkeys(('study_restart_persistence', 'credential_rotation_consumers'), 'pass')),
    dict(name='certificates', function='drill_certificates', state=SNAPSHOT, memory_mib=SNAPSHOT_MEMORY_MIB, evidence={'certificate_renewal': 'pass'}),
    dict(name='guard', function='drill_guard', state=SNAPSHOT, memory_mib=SNAPSHOT_MEMORY_MIB, evidence=dict.fromkeys(('internal_guard_rate_limit', 'monitoring_data_path', 'dashboard_headers'), 'pass')),
    dict(name='container-audit', function='drill_container_audit', state=SNAPSHOT, memory_mib=SNAPSHOT_MEMORY_MIB, evidence={'container_security_audit': 'pass'}),
    dict(name='fresh-volume', function='drill_fresh_volume', state='empty', memory_mib=1100, evidence={'fresh_volume_restore': 'pass'}),
    dict(name='topology-no-forward', function='drill_topology', forward_client=False, state=FRESH_TOPOLOGY, memory_mib=7000, evidence={'selfhost_topology_no_forward': 'pass'}),
    # This variant writes host-global rp_filter and policy routing rules.
    dict(name='topology-source-preserving', function='drill_topology', source_preserving=True, state=HOST_GLOBAL, memory_mib=7000, evidence={'selfhost_topology_source_preserving': 'pass'}),
    dict(name='k6', function='drill_k6', base_probes=False, state=SNAPSHOT, memory_mib=7000, evidence={'k6_benchmarks': 'pass'}),
]


def select_drills(environment):
    requested = environment.get('SELFHOST_SMOKE_DRILLS', '')
    topologies = environment.get('SELFHOST_SMOKE_TOPOLOGIES', 'default')
    if topologies not in ('default', 'all'):
        raise ValueError('SELFHOST_SMOKE_TOPOLOGIES must be default or all')
    names = [d['name'] for d in DRILLS
             if not d.get('optional') or (topologies == 'all' and d['name'].startswith('topology-'))]
    if requested:
        names = ['base', *dict.fromkeys(requested.split(','))]
    unknown = set(names) - {d['name'] for d in DRILLS}
    if unknown:
        raise ValueError(f'unknown smoke drills: {sorted(unknown)}')
    return names


def allocate(drills, project, occupied):
    """Reserve distinct subnets and loopback ports before starting any worker."""
    used = [ipaddress.ip_network(n) for n in occupied]
    ports = set()
    def subnet(second):
        for third in range(20, 256):
            network = ipaddress.ip_network(f'10.{second}.{third}.0/24')
            if not any(network.overlaps(other) for other in used if other.version == 4):
                used.append(network)
                return str(network)
        raise ValueError(f'no free subnet in 10.{second}.0.0/16')
    def port():
        while True:
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                number = listener.getsockname()[1]
            if number not in ports:
                ports.add(number)
                return number
    plan = []
    for drill in drills:
        resources = dict(project=f"{project}-{drill['name']}", ports=[port() for _ in range(7)],
                         core=subnet(252), edge=subnet(253), networks=[subnet(250) for _ in range(10)],
                         benchmark=subnet(251), topology=[subnet(244) for _ in range(4)])
        plan.append(dict(drill, resources=resources))
    return plan


def validate_plan(plan, required):
    owners, resources = {}, set()
    networks = []
    for drill in plan:
        r = drill['resources']
        # A port is unique across all loopback listeners; every volume is project-prefixed.
        bound = [('project', r['project']), *(('port', p) for p in r['ports']),
                 *(('subnet', n) for n in [r['core'], r['edge'], r['benchmark'], *r['networks'], *r['topology']])]
        for binding in bound:
            if binding in resources:
                raise ValueError(f'duplicate resource: {binding}')
            resources.add(binding)
            if binding[0] == 'subnet':
                network = ipaddress.ip_network(binding[1])
                if any(network.overlaps(other) for other in networks):
                    raise ValueError(f'overlapping resource: {network}')
                networks.append(network)
        for key in drill['evidence']:
            if key in owners:
                raise ValueError(f'duplicate evidence owner: {key}')
            owners[key] = drill['name']
    missing = set(required) - owners.keys()
    if missing:
        raise ValueError(f'evidence has no drill: {sorted(missing)}')


def merge_evidence(plan, run):
    evidence = {}
    for drill in plan:
        directory = run / drill['name']
        if not (directory / 'passed').exists():
            raise ValueError(f"drill {drill['name']} did not pass; see {directory / 'drill.log'}")
        fragment = json.loads((directory / 'evidence.json').read_text())
        for key, expected in drill['evidence'].items():
            if fragment.get(key) != expected:
                raise ValueError(f"drill {drill['name']} did not prove {key}")
        if evidence.keys() & fragment.keys():
            raise ValueError('duplicate evidence fragment keys')
        evidence.update(fragment)
    return evidence


def docker(*args):
    return subprocess.check_output(['docker', *args], text=True).strip()


def create_network(name, config, project, logical, subnet=None):
    existing = subprocess.run(['docker', 'network', 'inspect', '--format', '{{index .Labels "com.docker.compose.project"}}', name],
                              capture_output=True, text=True)
    if existing.returncode == 0:
        if existing.stdout.strip() != project:
            raise ValueError(f'network ownership mismatch: {name}')
        return
    options = ['--internal'] if config.get('internal') else []
    for key, value in config.get('driver_opts', {}).items():
        options += ['--opt', f'{key}={value}']
    ipam = (config.get('ipam') or {}).get('config') or [{'subnet': subnet}]
    if len(ipam) != 1 or not ipam[0].get('subnet'):
        raise ValueError(f'network needs one allocated subnet: {name}')
    for key, flag in [('ip_range', '--ip-range'), ('gateway', '--gateway')]:
        if ipam[0].get(key):
            options += [flag, ipam[0][key]]
    docker('network', 'create', '--subnet', ipam[0]['subnet'], *options,
           '--label', f'com.docker.compose.project={project}', '--label', f'com.docker.compose.network={logical}', name)


def write_resources(drill, directory):
    directory.mkdir(parents=True, exist_ok=True)
    r = drill['resources']
    fields = dict(BASE_BROWSER_UPLOAD_PROBES=str(drill.get('base_probes', True)).lower(), DRILL_FUNCTION=drill['function'] or '', NEEDS_SNAPSHOT=str(drill['state'] == SNAPSHOT).lower(),
                  BOUNDED_POSTGRES_VOLUME=str(drill.get('bounded_postgres', False)).lower(),
                  TOPOLOGY_SOURCE_PRESERVING=str(drill.get('source_preserving', False)).lower(),
                  TOPOLOGY_FORWARD_CLIENT=str(drill.get('forward_client', True)).lower(), PROJECT=r['project'], http_port=r['ports'][0], internal_port=r['ports'][1],
                  grafana_port=r['ports'][2], fluent_port=r['ports'][5], TOPOLOGY_POOL_PORT=r['ports'][0], TOPOLOGY_INTERNAL_PORT=r['ports'][1], proxy_port=r['ports'][3], redirect_port=r['ports'][4],
                  benchmark_port=r['ports'][6], benchmark_edge_subnet=r['benchmark'],
                  smoke_core=r['core'].removesuffix('.0/24'), smoke_edge=r['edge'],
                  smoke_networks=' '.join(r['networks']), TOPOLOGY_SUBNET=r['edge'])
    for role, network in zip(('PUBLIC', 'POOL', 'VPN', 'PEER'), r['topology']):
        fields[f'TOPOLOGY_{role}_PREFIX'] = network.removesuffix('.0/24')
    (directory / 'resources.sh').write_text(''.join(f'{k}={shlex.quote(str(v))}\n' for k, v in fields.items()))


def memory_budget(environment):
    available = int(re.search(r'^MemAvailable:\s+(\d+)', Path('/proc/meminfo').read_text(), re.M)[1]) // 1024
    cap = environment.get('CAP_MEM', '16G')
    match = re.fullmatch(r'(\d+)([GM])', cap, re.I)
    if not match:
        raise ValueError('CAP_MEM must use G or M units')
    limit = int(match[1]) * (1024 if match[2].upper() == 'G' else 1)
    # Reserve room for the driver, stopped snapshot page cache and short-lived helpers.
    budget = min(available, limit) - 2048
    requested = int(environment.get('SELFHOST_SMOKE_MEMORY_MIB', budget))
    if requested <= 0:
        raise ValueError('SELFHOST_SMOKE_MEMORY_MIB must be positive')
    return min(budget, requested)


def memory_reservation(drill, peaks):
    return max(1100, int(peaks[drill['name']] * 1.25)) if drill['name'] in peaks else drill['memory_mib']


def run_drills(run, script):
    plan = json.loads((run / 'plan.json').read_text())
    pending = [d for d in plan if d['name'] != 'base']
    budget = memory_budget(os.environ)
    max_jobs = int(os.environ.get('SELFHOST_SMOKE_JOBS', '99'))
    if max_jobs < 1:
        raise ValueError('SELFHOST_SMOKE_JOBS must be positive')
    running = {}
    failures = []
    durations = {'base': float((run / 'base/duration-seconds').read_text())}
    observed = {}
    sampled_at = 0
    peak_total = 0
    measurements = run.parent / 'cache/drill-peaks.json'
    peaks = json.loads(measurements.read_text()) if measurements.exists() else {}
    for drill in pending:
        # Measured peaks get headroom; cold runs use the table reservations.
        drill['reservation'] = memory_reservation(drill, peaks)
        if drill['reservation'] > budget:
            raise ValueError(f"insufficient memory for {drill['name']}: needs {drill['reservation']} MiB, available budget {budget}")
    print(f'Smoke memory budget {budget} MiB; maximum jobs {max_jobs}', flush=True)
    try:
        while pending or running:
            for drill in list(pending):
                serial = drill['state'] == HOST_GLOBAL
                topology = drill['state'] == FRESH_TOPOLOGY
                if (len(running) >= max_jobs or sum(d['reservation'] for _, d, _, _ in running.values()) + drill['reservation'] > budget
                    or (serial and running) or any(d['state'] == HOST_GLOBAL for _, d, _, _ in running.values())
                    or (topology and any(d['state'] == FRESH_TOPOLOGY for _, d, _, _ in running.values()))):
                    continue
                directory = run / drill['name']
                log = (directory / 'drill.log').open('w')
                process = subprocess.Popen(['bash', str(script), '--drill', drill['name'], str(run)],
                                           stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                running[process.pid] = (process, drill, time.monotonic(), log)
                pending.remove(drill)
                print(f"Starting {drill['name']}; log: {directory / 'drill.log'}", flush=True)
            if time.monotonic() - sampled_at >= 5:
                sampled_at = time.monotonic()
                # Read cgroup usage, including cache, rather than docker stats' cache-subtracted RSS.
                projects = {d['resources']['project']: d['name'] for d in plan}
                for manifest in run.glob('*/owned-projects'):
                    projects.update({p: manifest.parent.name for p in manifest.read_text().splitlines()})
                containers = [container for project in projects for container in
                              docker('ps', '-q', '--filter', f'label=com.docker.compose.project={project}').split()]
                usage = {}
                if containers:
                    # A worker can remove its containers between the list and this sample.
                    rows = subprocess.run(['docker', 'inspect', '--format',
                                           '{{.State.Pid}} {{index .Config.Labels "com.docker.compose.project"}}', *containers],
                                          capture_output=True, text=True, timeout=30).stdout.splitlines()
                    for row in rows:
                        fields = row.split()
                        if len(fields) != 2:
                            continue
                        pid, project = fields
                        if project not in projects:
                            continue
                        try:
                            group = Path(f'/proc/{pid}/cgroup').read_text().split('0::', 1)[1].strip()
                            amount = int((Path('/sys/fs/cgroup') / group.lstrip('/') / 'memory.current').read_text())
                        except (FileNotFoundError, IndexError):
                            continue
                        name = projects[project]
                        usage[name] = usage.get(name, 0) + amount / 1048576
                for name, amount in usage.items():
                    observed[name] = max(observed.get(name, 0), round(amount))
                peak_total = max(peak_total, round(sum(usage.values())))
                (run / 'memory.json').write_text(json.dumps(dict(peak_mib=peak_total, drills=observed), sort_keys=True))
            for pid, (process, drill, started, log) in list(running.items()):
                status = process.poll()
                if status is None:
                    continue
                log.close()
                durations[drill['name']] = round(time.monotonic() - started, 1)
                del running[pid]
                (run / 'durations.json').write_text(json.dumps(durations, sort_keys=True))
                print(f"Finished {drill['name']}: exit {status}, {durations[drill['name']]}s", flush=True)
                if status:
                    failures.append(f"drill {drill['name']} failed; see {run / drill['name'] / 'drill.log'}")
                    if os.environ.get('SELFHOST_SMOKE_KEEP_GOING') != 'true':
                        raise RuntimeError(failures[-1])
            time.sleep(0.5)
        if failures:
            raise RuntimeError('\n'.join(failures))
        measurements.parent.mkdir(parents=True, exist_ok=True)
        peaks.update({name: max(peaks.get(name, 0), amount) for name, amount in observed.items()})
        measurements.write_text(json.dumps(peaks, sort_keys=True))
        evidence = merge_evidence(plan, run)
        (run / 'merged-evidence.json').write_text(json.dumps(evidence))
    finally:
        # Parent cleanup can send TERM after Ctrl-C has already started the bounded drain.
        handlers = {signum: signal.signal(signum, signal.SIG_IGN) for signum in (signal.SIGTERM, signal.SIGINT)}
        try:
            for process, _, _, _ in running.values():
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            deadline = time.monotonic() + WORKER_DRAIN_SECONDS
            killed = []
            for process, drill, started, log in running.values():
                try:
                    process.wait(timeout=max(0.1, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    detail = drill['name']
                    if drill['state'] == HOST_GLOBAL:
                        detail += ' (check net.ipv4.conf.all.rp_filter, pool-bridge rp_filter, policy routing rules and route tables)'
                    killed.append(detail)
                log.close()
                durations[drill['name']] = round(time.monotonic() - started, 1)
            (run / 'durations.json').write_text(json.dumps(durations, sort_keys=True))
            if killed:
                raise RuntimeError(f'workers required SIGKILL after {WORKER_DRAIN_SECONDS}s drain: {", ".join(killed)}')
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)


def keyring_ops():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'selfhost'))
    from chronicle_ops import database_identity
    return database_identity


def smoke_reservation(path, project):
    db = keyring_ops()
    if not re.fullmatch(r'chronicle-(?:release-smoke-[0-9]+-[0-9a-f]{6}-[a-z0-9-]+|topology-[0-9]+)', project):
        raise ValueError('expected a disposable release smoke project')
    reservation = db.read_identity(path)
    if not re.fullmatch('[0-9a-f]{32}', reservation or ''):
        raise ValueError('missing smoke keyring reservation')
    db.inspect_default_keyring(project, reservation)
    return reservation


def reserve_clone_keyring(bundle, project, config, sources, run):
    db = keyring_ops()
    plan = json.loads((run / 'plan.json').read_text())
    base, = [item['resources']['project'] for item in plan if item['name'] == 'base']
    worker, = [item for item in plan if item['resources']['project'] == project and item['state'] == SNAPSHOT]
    target = db.default_keyring(project)
    if (bundle.resolve() != run.resolve() / worker['name'] / 'install/selfhost' or
            sources[db.KEYRING_VOLUME] != db.default_keyring(base) or target in db.docker_volumes()):
        raise ValueError('unexpected source or existing worker keyring')
    # The directory copy still carries the base reservation. Check it against the stopped
    # source before writing a new reservation exclusively in the worker's copied state.
    smoke_reservation(bundle / db.KEYRING_RESERVATION, base)
    reservation = secrets.token_hex(16)
    db.write_text(bundle / db.KEYRING_RESERVATION, reservation + '\n')
    created = docker('volume', 'create', '--driver', 'local',
                     '--label', f'{db.KEYRING_PROJECT}={project}',
                     '--label', f'{db.KEYRING_ROLE}={db.KEYRING_VOLUME}',
                     '--label', f'{db.KEYRING_LABEL}={reservation}', target)
    if created != target or db.check_default_keyring(bundle, config, project, fresh=True) != target:
        raise ValueError('worker keyring reservation failed')


def remove_keyring(bundle, project):
    from selfhost_fixture import anonymous_volumes_removed
    db = keyring_ops()
    name = db.default_keyring(project)
    if name not in db.docker_volumes():
        return
    reservation = smoke_reservation(bundle / db.KEYRING_RESERVATION, project)
    with anonymous_volumes_removed(project):
        subprocess.run(['docker', 'compose', '-p', project, 'rm', '--stop', '--force', '--volumes', 'db-init', 'postgres'],
                       cwd=bundle, check=True, timeout=180)
    db.inspect_default_keyring(project, reservation)
    subprocess.run(['docker', 'volume', 'rm', name], check=True, timeout=30, stdout=subprocess.DEVNULL)


def cleanup_projects(run):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'selfhost-py'))
    from selfhost_fixture import disposable_project_volumes
    plan = json.loads((run / 'plan.json').read_text())
    projects = [d['resources']['project'] for d in plan if d['name'] != 'base']
    owners = {project: manifest.parent for manifest in run.glob('*/owned-projects')
              for project in manifest.read_text().splitlines()}
    projects.extend(owners)
    failed = []
    for project in dict.fromkeys(projects):
        try:
            # Capture carried anonymous volumes before removing the containers that prove ownership.
            anonymous = set(disposable_project_volumes(project))
            for kind, listing, removal in [('container', ['ps', '-aq'], ['rm', '-fv']),
                                           ('network', ['network', 'ls', '-q'], ['network', 'rm']),
                                           ('volume', ['volume', 'ls', '-q'], ['volume', 'rm'])]:
                identifiers = {identifier for label in ('com.docker.compose.project', 'chronicle.sat-r1.fixture')
                               for identifier in docker(*listing, '--filter', f'label={label}={project}').split()}
                if kind == 'volume':
                    existing = set(docker(*listing).split())
                    identifiers.update(anonymous & existing)
                    # A cancelled worker may never run its normal teardown. A project
                    # label alone cannot authorize removal of a reserved keyring.
                    keyring = project + '_postgres_tde_keyring_19'
                    if keyring in existing:
                        db = keyring_ops()
                        if project in owners and re.fullmatch('chronicle-topology-[0-9]+', project):
                            path = owners[project] / (project + '.keyring-reservation')
                        else:
                            drill, = [d['name'] for d in plan if d['resources']['project'] == project]
                            if drill == 'base':
                                bundle, = run.glob('extracted/chronicle-selfhost-*/selfhost')
                            else:
                                bundle = run / drill / 'install/selfhost'
                            path = bundle / db.KEYRING_RESERVATION
                        smoke_reservation(path, project)
                        identifiers.add(keyring)
                if identifiers and subprocess.run(['docker', *removal, *sorted(identifiers)],
                                                  stdout=subprocess.DEVNULL, timeout=120).returncode:
                    failed.append(f'{project} {kind}')
        except Exception as error:
            failed.append(f'{project}: {error}')
    if failed:
        raise RuntimeError(f'cleanup failed: {", ".join(failed)}')


def clone_volumes(config, project, sources):
    required = {'postgres_data', 'postgres_tde_keyring'}
    if not required.issubset(sources):
        raise ValueError('snapshot requires both PostgreSQL data and keyring')
    external = {key for key in sources if config['volumes'][key].get('external')}
    if external and (external != {'postgres_tde_keyring'} or
                     config['volumes']['postgres_tde_keyring']['name'] != project + '_postgres_tde_keyring_19'):
        raise ValueError('unexpected external snapshot volume')
    targets = {key: config['volumes'][key]['name'] for key in sources}
    if (len(set(targets.values())) != len(targets) or set(targets.values()).intersection(sources.values())
            or any(not name.startswith(project + '_') for name in targets.values())):
        raise ValueError('snapshot volumes must be isolated to the worker')
    return ''.join(f'{key}\t{source}\t{targets[key]}' + ('\treserved' if key in external else '') + '\n'
                   for key, source in sources.items())


def main():
    command, *args = sys.argv[1:]
    if command == 'plan':
        run, root, project = Path(args[0]), Path(args[1]), args[2]
        spec = importlib.util.spec_from_file_location('network_subnet', root / 'selfhost/network-subnet.py')
        network = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(network)
        existing = network.docker_networks()
        occupied = [c['Subnet'] for n in existing + network.host_networks(existing, '')
                    for c in (n.get('IPAM') or {}).get('Config') or [] if c.get('Subnet')]
        names = select_drills(os.environ)
        plan = allocate([d for d in DRILLS if d['name'] in names], project, occupied)
        plan[0]['base_probes'] = len(plan) == 1 or any(d.get('base_probes', True) for d in plan[1:])
        if not plan[0]['base_probes']:
            plan[0]['evidence'] = {key: value for key, value in plan[0]['evidence'].items() if key != 'upload_security'}
        validate_plan(plan, {})
        (run / 'plan.json').write_text(json.dumps(plan, indent=2))
        for drill in plan:
            write_resources(drill, run / drill['name'])
    elif command == 'clone-volumes':
        bundle, project, snapshot = args
        config = json.loads(subprocess.check_output(['docker', 'compose', 'config', '--format', 'json'], cwd=bundle, text=True))
        sources = dict(line.split('\t') for line in Path(snapshot).read_text().splitlines())
        rows = clone_volumes(config, project, sources)
        if config['volumes']['postgres_tde_keyring'].get('external'):
            reserve_clone_keyring(Path(bundle), project, config, sources, Path(snapshot).parent)
        sys.stdout.write(rows)
    elif command == 'snapshot-volumes':
        bundle, output = Path(args[0]), Path(args[1])
        config = json.loads(subprocess.check_output(['docker', 'compose', 'config', '--format', 'json'], cwd=bundle, text=True))
        rows = []
        for key, volume in config['volumes'].items():
            if subprocess.run(['docker', 'volume', 'inspect', volume['name']], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                rows.append(f"{key}\t{volume['name']}\n")
        output.write_text(''.join(rows))
    elif command in ('networks', 'reserve'):
        bundle, project, subnets = Path(args[0]), args[1], iter(args[2].split())
        config = json.loads(subprocess.check_output(['docker', 'compose', 'config', '--format', 'json'], cwd=bundle, text=True))
        if command == 'reserve':
            plan = json.loads(Path(args[3]).read_text())
            base = next(d['resources'] for d in plan if d['name'] == 'base')
            fixed = {name: network for name, network in config['networks'].items() if (network.get('ipam') or {}).get('config')}
            for drill in plan:
                if drill['state'] != SNAPSHOT:
                    continue
                resources = drill['resources']
                rendered = json.dumps(fixed).replace(project, resources['project']).replace(base['edge'], resources['edge']).replace(
                    base['core'].removesuffix('.0/24'), resources['core'].removesuffix('.0/24'))
                for name, network in json.loads(rendered).items():
                    create_network(network['name'], network, resources['project'], name)
        else:
            for name, network in sorted(config['networks'].items()):
                if (network.get('ipam') or {}).get('config') or network.get('external'):
                    continue
                create_network(network['name'], network, project, name, next(subnets))
    elif command == 'remove-keyring':
        remove_keyring(Path(args[0]), args[1])
    elif command == 'cleanup':
        cleanup_projects(Path(args[0]))
    elif command == 'run':
        run_drills(Path(args[0]), Path(args[1]))
    elif command == 'evidence':
        run, name = Path(args[0]), args[1]
        drill = next(d for d in json.loads((run / 'plan.json').read_text()) if d['name'] == name)
        directory = run / name
        evidence = dict(drill['evidence'])
        if name == 'restore':
            evidence['clean_restore_seconds'] = (directory / 'clean-restore-seconds').read_text().strip()
        if name == 'k6':
            evidence['k6_latency_budgets'] = args[2]
        (directory / 'evidence.json').write_text(json.dumps(evidence))
        (directory / 'passed').touch()
    elif command == 'result':
        run = Path(args[0])
        plan = json.loads((run / 'plan.json').read_text())
        complete = {d['name'] for d in DRILLS if not d.get('optional')} <= {d['name'] for d in plan}
        evidence = json.loads((run / 'merged-evidence.json').read_text())
        evidence.update(status='passed' if complete else 'partial', source_revision=args[1], release_version=args[2])
        evidence[args[3]] = args[4]
        (run / 'result.txt').write_text(''.join(f'{k}={v}\n' for k, v in evidence.items()))
    else:
        raise ValueError(f'unknown command: {command}')


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(130))
    try:
        main()
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))

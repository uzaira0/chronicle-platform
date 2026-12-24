"""Offline moves. The journal is durable before stopping writers and before reopening them."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading

from . import backup_setup, database_identity as db, storage
from .common import compose, compose_project, note, require, run, warn
from .dump import verified_backup
from .envfile import backup_directory, parse_env_text, read_env, set_env_values, value
from .ingress import close_ingress, fence_path, open_ingress
from .receipts import sync_directory, write_json, write_text
from .services import start_split
from .storage_files import mount_points
from .upgrade import owned_volume
from .verify import STORAGE_ENCRYPTION_WAIVER, reviewed_storage_waiver

JOURNAL = '.chronicle-database/storage-move.json'
MOVE_OVERLAY = 'overlays/storage-move.yml'
VOLUMES = ('postgres_data', 'postgres_tde_keyring')
LIMIT = 24 * 3600


@contextmanager
def refresh_sudo(interval=60):
    """Refresh only the current terminal's existing ticket during active storage work."""
    if not os.geteuid() or not sys.stdin.isatty():
        yield input
        return
    done = threading.Event()
    paused = threading.Event()

    def ask(prompt):
        paused.set()
        try:
            return input(prompt)
        finally:
            paused.clear()

    def refresh():
        while not done.wait(interval):
            if paused.is_set():
                continue
            try:
                if run(['sudo', '-n', '-v'], quiet=True, stdin=subprocess.DEVNULL, timeout=10).returncode:
                    return
            except (OSError, subprocess.TimeoutExpired):
                return  # The next privileged step enforces the host's sudo policy.

    worker = threading.Thread(target=refresh, daemon=True)
    worker.start()
    try:
        yield ask
    finally:
        done.set()
        worker.join()


def files(action, *arguments, privileged=True):
    # A named volume's parent and PostgreSQL's 0700 tree are normally inaccessible to the operator.
    prefix = ['sudo', '-n'] if privileged and os.geteuid() else []
    result = run([*prefix, sys.executable, '-I', '-B', str(Path(__file__).with_name('storage_files.py'))],
                 input=json.dumps([action, *arguments]), timeout=LIMIT, capture=True, stderr=subprocess.PIPE)
    require(not result.returncode, f'Storage {action} failed. Check sudo, rsync, directory identities and checksums.')
    return json.loads(result.stdout)


def receipt(state, database):
    return state / '.chronicle-database' / ('previous-database.json' if database else 'previous-backups.json')


def load(path):
    return json.loads(db.read_identity(path, limit=65536) or 'null')


def report_copies(state):
    if os.path.lexists(state / JOURNAL):
        warn('An interrupted move needs chronicle storage recover.')
    failed = load((state / JOURNAL).with_name('failed-move.json'))
    if failed:
        warn("Failed move destination retained for inspection: " + failed['targets'][0][0])
    for database in (True, False):
        previous = load(receipt(state, database))
        if previous:
            note('Inactive copy: ' + previous['sources'][0]['root'][0])


def daemon():
    identifier = storage.command('docker', 'info', '--format', '{{.ID}}')
    require(identifier, 'Cannot identify Docker daemon')
    return identifier


def volume(state, project, key, name):
    if key == db.KEYRING_VOLUME and name == db.default_keyring(project):
        reservation = db.read_identity(Path(state) / db.KEYRING_RESERVATION)
        require(re.fullmatch('[0-9a-f]{32}', reservation or ''), 'Missing key store reservation')
        db.inspect_default_keyring(project, reservation)
    else:
        require(owned_volume(name, project, key), 'Unrecognized storage volume')
    spec, = json.loads(storage.command('docker', 'volume', 'inspect', name))
    options = spec.get('Options') or {}
    path = options.get('device') or spec['Mountpoint']
    require(spec['Driver'] == 'local' and (not options or options == dict(device=path, type='none', o='bind')),
            'Unsupported PostgreSQL volume')
    return dict(name=name, key=key, bind=bool(options), root=files('identity', path))


def locations(state, settings, database):
    if not database:
        return [dict(root=files('identity', str(backup_directory(state, settings)), privileged=False))]
    config = db.config_json()
    entries = []
    for key, name in zip(VOLUMES, (db.volume_name(config), db.verify_keyring(config))):
        entries.append(volume(state, compose_project(settings), key, name))
    data = value(settings, 'CHRONICLE_DATA_DIR')
    if data:
        require(entries[0]['root'][0] == data, 'Unexpected database path')
        parent = Path(data).parent
        entries.append(dict(root=files('identity', str(parent / '.postgres-guard'))))
        if value(settings, 'CHRONICLE_BACKUP_ENGINE') == 'restic':
            entries.append(dict(root=files('identity', str(parent / '.chronicle-passwords'))))
    keyring = value(settings, 'CHRONICLE_KEYRING_DIR')
    require(not keyring or entries[1]['root'][0] == keyring, 'Unexpected key store')
    return entries


def check_owner(state, settings, journal):
    require(journal['project'] == compose_project(settings) == os.environ['CHRONICLE_OPS_PROJECT']
            and journal['cluster'] == db.recorded(state) and journal['daemon'] == daemon(),
            'Storage operation belongs to another project, database or Docker daemon')


def start(services):
    if services:
        start_split(compose, services, [], 3600, options=('--no-deps', '--force-recreate', '--renew-anon-volumes'))


def stop(services):
    if services:
        compose('stop', '-t', '300', *services, check=True, timeout=600)


def running():
    return compose('ps', '--status', 'running', '--services', capture=True, check=True, timeout=30).stdout.splitlines()


def snapshot(state):
    config = db.config_json()
    container = db.postgres_container()
    cluster = db.running_cluster(state, config, pin=container)
    db.verify_provider(container, cluster, db.keyring_identity(config))
    # Read every ordinary application heap with parallel scans off. Use physical order for
    # the last tuple so a table without a timestamp or primary key is checked too.
    sql = r"""
BEGIN READ ONLY;
SET LOCAL max_parallel_workers_per_gather = 0;
SELECT format('SELECT json_build_array(%L, count(*), (SELECT md5(t::text) FROM %s t ORDER BY ctid DESC LIMIT 1)) FROM %s',
              c.oid, c.oid::regclass, c.oid::regclass)
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname NOT IN ('information_schema') AND n.nspname !~ '^pg_' AND c.relkind IN ('r','m')
ORDER BY c.oid
\gexec
COMMIT;
"""
    if config['services']['db-init']['environment'].get('ENABLE_ENCRYPTION', 'true') == 'true':
        sql += """
WITH heaps AS (SELECT oid,reltoastrelid FROM pg_class WHERE relnamespace='public'::regnamespace
               AND relkind IN ('r','m') AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid='pg_class'::regclass
               AND d.objid=pg_class.oid AND d.deptype='e')),
tables AS (SELECT oid FROM heaps UNION SELECT reltoastrelid FROM heaps WHERE reltoastrelid<>0),
stored AS (SELECT oid FROM tables UNION SELECT indexrelid FROM pg_index WHERE indrelid IN (SELECT oid FROM tables))
SELECT 1 / (count(*) > 0 AND bool_and(public.pg_tde_is_encrypted(oid) IS TRUE))::int FROM stored;
"""
    result = run(['docker', 'exec', '-i', container, '/bin/bash', '-ceu',
                  'PGPASSWORD="$(cat "$POSTGRES_PASSWORD_FILE")" exec psql -XqAt -v ON_ERROR_STOP=1 '
                  '-h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -'],
                 capture=True, stderr=subprocess.PIPE, input=sql, timeout=LIMIT)
    require(not result.returncode and result.stdout.startswith('['), 'Database readback or encryption check failed')
    return hashlib.sha256(result.stdout.encode()).hexdigest()


def drill(state, settings, path, *, authority=False, proof_source=None):
    database = value(settings, 'POSTGRES_DB') or 'chronicle'
    schedule = value(settings, 'BACKUP_SCHEDULE')
    args = ['run', '--rm', '--no-deps', '-T', '-v', f'{path}:/backups:z', '--entrypoint', 'python3', 'db-backup']
    if value(settings, 'CHRONICLE_BACKUP_ENGINE') == 'restic':
        if proof_source is None:
            record, result = backup_setup.status(state, backup_setup.REPOSITORY)
            backup_setup.verified_restic_backup(backup_directory(state, settings), database, schedule)
            proof_source = [record['repository_id'], result['manifest_id']]
        repository, manifest = proof_source
        proof = json.loads(backup_setup.invoke(*args, '/restic_set.py', 'verify', manifest, timeout=LIMIT))
        require(proof['repository_id'] == repository and proof['manifest_id'] == manifest
                and proof['restored'] is True and (not authority or proof.get('continuity') is True),
                'Restore or current consent authority could not be verified')
        scratch = proof.get('scratch_bytes')
    else:
        verified_backup(path, database, schedule, expected_system_identifier=db.recorded(state))
        scratch = json.loads(backup_setup.invoke(*args, '-c', """
import sys
sys.path.insert(0, '/')
import restic_set, selfcheck
from chronicle_ops.dump import verified_backup
database = restic_set.postgres()
backup = verified_backup('/backups', database, '', require_fresh=False, expected_system_identifier=sys.argv[1])
selfcheck.check_dump(database, backup.path, backup.marker)
print(selfcheck.backup_scratch_bytes(backup.marker["database_bytes"], backup.uncompressed_bytes))
""", db.recorded(state), timeout=LIMIT))
    require(type(scratch) is int and scratch > 0, 'Missing or invalid backup scratch size')
    return proof_source, scratch


def switch(state, journal, forward):
    old, new = journal['old'], journal['new']
    selected = new if forward else old
    text = Path('.env').read_text()
    settings = parse_env_text(text)
    require({k: value(settings, k) for k in old} in (old, new), 'Storage settings changed during move')
    updated = set_env_values(text, selected, require_existing=False)
    storage.check(parse_env_text(updated))
    if not journal['database'] and value(settings, 'CHRONICLE_BACKUP_ENGINE') == 'restic':
        path = state / '.chronicle-passwords/setup.json'
        record = load(path)
        paths = [journal['sources'][0]['root'][0], journal['targets'][0][0]]
        require(record['locations'][backup_setup.REPOSITORY] in paths, 'Backup enrollment changed')
        record['locations'][backup_setup.REPOSITORY] = paths[int(forward)]
        write_json(path, record)
    write_text('.env', updated)
    for key in selected:
        os.environ.pop(key, None)


def finish(state, journal):
    # Once committed, no error (including a failed application start) can select the stale copy.
    database = journal['database']
    if journal['phase'] == 'committed':
        write_json(receipt(state, database), journal)
    require(db.running_cluster(state, db.config_json()) == journal['cluster'], 'Unexpected database before reopening')
    if value(read_env('.env'), 'CHRONICLE_BACKUP_ENGINE') == 'restic':
        if database:
            # Refresh the selected mirror's file identity even on disk-to-disk moves.
            compose('run', '--rm', '--no-deps', '-T', 'secrets-init', check=True, timeout=120)
        # Restarting only the journaled services skips the normal post-migration consent check.
        backup_setup.require_fresh_registration()
        compose('run', '--rm', '--no-deps', '-T', '--entrypoint', 'python3', 'db-backup',
                '/restic_set.py', 'consent-ready', check=True, timeout=3600)
        require(db.running_cluster(state, db.config_json()) == journal['cluster'], 'Unexpected database after consent check')
    start(journal['services'])
    require(db.running_cluster(state, db.config_json()) == journal['cluster'], 'Unexpected live database')
    if database:
        open_ingress(state)
    path = state / JOURNAL
    path.unlink()
    sync_directory(path.parent)


def recover(state, settings):
    journal = load(state / JOURNAL)
    require(journal, 'No interrupted storage move')
    check_owner(state, settings, journal)
    database = journal['database']
    require(journal['phase'] in ('prepared', 'retiring', 'committed', 'reverted'), 'Invalid move phase')
    if database:
        close_ingress(state)
    if journal['phase'] == 'reverted':
        require(locations(state, settings, database) == journal['sources'], 'Original storage changed')
        if database:
            start(['postgres'])
    elif journal['phase'] == 'committed':
        require(all(value(settings, key) == val for key, val in journal['new'].items()), 'Committed storage changed')
        storage.check(settings)
        require([entry['root'] for entry in locations(state, settings, database)] == journal['targets'],
                'Replacement storage changed')
        if database:
            start(['postgres'])
    else:
        stop(journal['services'])
        if database:
            stop(['postgres'])
        switch(state, journal, False)
        require(locations(state, read_env('.env'), database) == journal['sources'], 'Original storage changed')
        if database:
            if journal['phase'] == 'retiring':
                files('control', journal['sources'][0]['root'], False)
            start(['postgres'])
            if journal.get('snapshot'):
                require(snapshot(state) == journal['snapshot'], 'Original database readback failed')
        journal['phase'] = 'reverted'
        write_json((state / JOURNAL).with_name('failed-move.json'), journal)
        write_json(state / JOURNAL, journal)
    finish(state, journal)


def prepare(base, settings, database, mount):
    changes = storage.prepare(base, database, mount)
    parent = base / 'chronicle'
    paths = [storage.destination(base, database)]
    if database:
        keyring = parent / 'keyring'
        keyring.mkdir(mode=0o700)
        marker = parent / '.postgres-guard'
        storage.root_command('mv', '--', str(marker / 'initialize'), str(marker / 'installed'))
        enforcing = Path('/sys/fs/selinux/enforce')
        if enforcing.exists() and enforcing.read_text().strip() == '1':
            storage.root_command('semanage', 'fcontext', '-a', '-t', 'container_file_t', re.escape(str(keyring)) + '(/.*)?')
            storage.root_command('restorecon', '-RF', str(keyring))
        paths += [keyring, marker]
        if value(settings, 'CHRONICLE_BACKUP_ENGINE') == 'restic':
            mirror = parent / '.chronicle-passwords'
            mirror.mkdir(mode=0o700)
            paths.append(mirror)
        overlays = value(settings, 'COMPOSE_FILE').split(':')
        for name in (storage.OVERLAY, MOVE_OVERLAY):
            if name not in overlays:
                overlays.append(name)
        changes.update(CHRONICLE_STORAGE_GENERATION=secrets.token_hex(16), CHRONICLE_KEYRING_DIR=str(keyring),
                       COMPOSE_FILE=':'.join(overlays))
    sync_directory(parent)
    require(all(storage.mounted(path) == mount for path in paths), 'Destination mount changed')
    return changes, [files('identity', str(path), privileged=database) for path in paths]


def transfer(state, settings, journal):
    if journal['database']:
        close_ingress(state)
    stop(journal['services'])
    # Both the scheduled backup and the consent publisher take this same file lock.
    lock = backup_directory(state, settings) / '.backup.lock'
    descriptor = os.open(lock, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        copy_and_switch(state, settings, journal)
    finally:
        os.close(descriptor)


def check_move_passwords(state, database, *, destination=False):
    # A restore can succeed using only the old mirror. The move copies the state file.
    record = load(state / '.chronicle-passwords/setup.json')
    hashes = record.get('hashes') if isinstance(record, dict) else None
    if (not isinstance(hashes, list) or len(hashes) != 2 or hashes[0] == hashes[1]
            or not all(isinstance(item, str) and backup_setup.ID.fullmatch(item) for item in hashes)):
        raise ValueError('Check the original backup password enrollment before moving the database.')
    copies = files('password_copies', str(state), database, hashes[0])
    require(isinstance(copies, list) and len(copies) == (2 if database else 1)
            and all(type(item) is bool for item in copies) and copies[0],
            'Check backup password 1 in the server state folder before moving the database.')
    if destination:
        require(database and copies[1], 'Check backup password 1 on the new database disk.')


def copy_and_switch(state, settings, journal):
    database = journal['database']
    sources, targets = journal['sources'], journal['targets']
    if database:
        require(set(running()) <= {'postgres', 'web', 'web-forward'}, 'A writer is still running')
        journal['snapshot'] = snapshot(state)
        write_json(state / JOURNAL, journal)
        container = db.postgres_container()
        stop(['postgres'])
        require(storage.command('docker', 'inspect', '--format', '{{.State.Status}} {{.State.ExitCode}}', container)
                == 'exited 0', 'PostgreSQL did not shut down cleanly')
    require(locations(state, settings, database) == sources, 'Original storage changed')
    for source, target in zip(sources[:2], targets):
        files('copy', source['root'], target, database, privileged=database)
    if database:
        files('cluster_marker', sources[0]['root'], journal['cluster'])
        if value(settings, 'CHRONICLE_BACKUP_ENGINE') == 'restic':
            require(len(targets) == 4 and Path(targets[3][0]) == Path(targets[0][0]).parent / '.chronicle-passwords',
                    'Unexpected backup password directory on the new database disk.')
            password = state / '.chronicle-passwords/backup-password-1'
            mirror = Path(targets[3][0]) / password.name
            require(storage.root_command('stat', '-c', '%u:%a:%h:%F', str(password)) == '0:600:1:regular file',
                    'Unexpected server password file')
            storage.root_command('install', '-m', '600', '--', str(password), str(mirror))
            storage.root_command('cmp', '-s', '--', str(password), str(mirror))
            storage.root_command('sync', '-f', str(mirror), timeout=LIMIT)
            check_move_passwords(state, targets[0][0], destination=True)
        journal['phase'] = 'retiring'
        write_json(state / JOURNAL, journal)
        files('control', sources[0]['root'], True)
    else:
        drill(state, settings, Path(targets[0][0]), authority=True, proof_source=journal.get('proof'))
    journal['fingerprints'] = [files('fingerprint', source['root'], privileged=database) for source in sources]
    switch(state, journal, True)
    candidate = read_env('.env')
    if database:
        proposed = db.config_json()
        require({db.volume_name(proposed), db.verify_keyring(proposed)}.isdisjoint(db.docker_volumes()),
                'Destination volume already exists')
        start(['postgres'])
        require(snapshot(state) == journal['snapshot'], 'Database readback changed after copy')
        # A completed db-init container still pins the old keyring until Compose recreates it.
        compose('rm', '-f', 'db-init', check=True, timeout=30)
    require([entry['root'] for entry in locations(state, candidate, database)] == targets, 'Replacement storage changed')
    journal['phase'] = 'committed'
    write_json(state / JOURNAL, journal)


def move(state, settings, database, base, ask=None):
    storage.check(settings)
    require(not os.path.lexists(receipt(state, database)), 'Run storage cleanup for the previous move first')
    require(not os.path.lexists(fence_path(state)), 'Ingress is already closed')
    if database and value(settings, 'CHRONICLE_BACKUP_ENGINE') == 'restic':
        check_move_passwords(state, value(settings, 'CHRONICLE_DATA_DIR'))
    config = db.config_json()
    cluster = db.running_cluster(state, config)
    sources = locations(state, settings, database)
    other = locations(state, settings, not database)
    protected = [entry['root'] for entry in sources + other]
    second = value(settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR')
    if second:
        storage.check_optional(settings)
        protected.append(files('identity', second))
    destination = storage.destination(base, database)
    require(not any(destination.is_relative_to(root[0]) or Path(root[0]).is_relative_to(destination)
                    for root in protected), 'Storage directories overlap')
    if database:
        for name in ('keyring', '.chronicle-passwords'):
            require(not os.path.lexists(destination.parent / name), 'Existing key material at destination')
    size = sum(files('size', item['root'], privileged=database) for item in sources)
    reserve = max((size + 9) // 10, int(storage.free_disk_floor(settings)) * storage.GIB)
    mount, info = storage.probe(base, database, settings, needed=size + reserve)
    restic = value(settings, 'CHRONICLE_BACKUP_ENGINE') == 'restic'
    require(info['encrypted'] or (restic and not database) or reviewed_storage_waiver(value(settings, STORAGE_ENCRYPTION_WAIVER)),
            'Encryption cannot be confirmed on this destination')
    existing = storage.devices(storage.mounted(other[0]['root'][0] if database else
                              value(settings, 'CHRONICLE_DATA_DIR') or storage.command('docker', 'info', '--format', '{{.DockerRootDir}}')))
    storage.disk_warnings(info, existing, storage.check_optional(settings))
    note(f"Move {sources[0]['root'][0]} to {destination}. The original stays on disk until cleanup.")
    note(f'Current storage occupies {size / storage.GIB:.2f} GiB of logical data.')
    if database:
        warn('Uploads will pause during the copy.')
    if (ask or input)('Type yes to move or press Enter to cancel. ').strip() != 'yes':
        return
    services = running()
    require('db-backup' in services and 'postgres' in services, 'Start PostgreSQL and scheduled backups first')
    if database:
        services = [s for s in services if s not in ('postgres', 'web', 'web-forward')]
    else:
        services = [s for s in services if any(v.get('source') == sources[0]['root'][0]
                    for v in config['services'][s].get('volumes', []))]
        require('db-backup' in services, 'Wrong backup mount')
    start(['db-backup'])
    proof, scratch = drill(state, settings, backup_directory(state, settings), authority=not database)
    # The fresh backup and scratch restore may have grown both the backup tree and WAL.
    current = sum(files('size', item['root'], privileged=database) for item in sources)
    needed = current + max(reserve, (current + 9) // 10)
    if database:
        # The next backup restores its scratch database on PGDATA, even for a remote repository.
        needed += scratch
    storage.check_destination_space(base, database, settings, needed, info['lvm'])
    changes, targets = prepare(base, settings, database, mount)
    for target in targets:
        files('separate', target, protected)
    journal = dict(database=database, daemon=daemon(), project=compose_project(settings), cluster=cluster,
                   sources=sources, targets=targets, services=services, phase='prepared', proof=proof,
                   old={k: value(settings, k) for k in changes}, new=changes)
    write_json(state / JOURNAL, journal)
    try:
        transfer(state, settings, journal)
    except BaseException:
        recover(state, read_env('.env'))
        raise
    finish(state, journal)
    note('Move verified. To return, clean up the stale copy and move the current data back.')
    if database:
        storage.mount_hint(mount['target'])


def cleanup(state, settings, database, ask=None):
    path = receipt(state, database)
    journal = load(path)
    require(journal and journal['phase'] == 'committed' and journal['database'] is database,
            'No verified move to clean up')
    check_owner(state, settings, journal)
    storage.check(settings)
    require(db.running_cluster(state, db.config_json()) == journal['cluster'], 'Wrong cluster')
    live = [item['root'] for item in locations(state, settings, database)]
    require(journal['targets'] == live, 'Replacement directory changed')
    active_targets = list(live)
    live += [item['root'] for item in locations(state, settings, not database)]
    if value(settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR'):
        storage.check_optional(settings)
        live.append(files('identity', value(settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR')))
    drill(state, settings, backup_directory(state, settings), authority=True)
    sources = journal['sources']
    require(len(sources) == len(journal['fingerprints']) and sources, 'Missing cleanup evidence')
    if database:
        old_path = journal['old']['CHRONICLE_DATA_DIR']
        if old_path:
            require(old_path == sources[0]['root'][0] and
                    storage.mounted(old_path).get('uuid') == journal['old']['CHRONICLE_DATA_FS_UUID'],
                    'Inactive database disk changed')
        require([entry.get('key') for entry in sources[:2]] == list(VOLUMES), 'Invalid volume receipt')
        extras = [Path(item['root'][0]) for item in sources[2:]]
        parent = Path(sources[0]['root'][0]).parent
        expected = [parent / '.postgres-guard', parent / '.chronicle-passwords']
        require(extras == expected[:len(extras)] and (not extras or sources[0]['bind']), 'Invalid companion directories')
    else:
        original = Path(journal['old']['CHRONICLE_BACKUP_DIR'] or state / 'backups')
        if journal['old'].get('CHRONICLE_BACKUP_FS_ID'):
            require(storage.backup_identity(storage.mounted(original)) == journal['old']['CHRONICLE_BACKUP_FS_ID'],
                    'Inactive backup disk changed')
        require(len(sources) == 1 and set(sources[0]) == {'root'} and original == Path(sources[0]['root'][0]),
                'Invalid original backup directory')
    for item, digest in zip(sources, journal['fingerprints']):
        require(Path(item['root'][0]) not in mount_points(), 'Cannot remove a mount point')
        if 'name' in item:
            require(volume(state, journal['project'], item['key'], item['name']) == item, 'Inactive volume changed')
            require(not storage.command('docker', 'ps', '-aq', '--filter', 'volume=' + item['name']),
                    'A container still references the inactive copy')
        files('separate', item['root'], live)
        require(files('fingerprint', item['root'], privileged=database) == digest, 'Inactive files changed')
    if database:
        files('cluster_marker', sources[0]['root'], journal['cluster'])
    for item in sources:
        note(item['root'][0])
    if (ask or input)('Type delete to remove these inactive copies or press Enter to cancel. ').strip() != 'delete':
        return
    current = read_env('.env')
    require(current == settings, 'Deployment settings changed during cleanup')
    check_owner(state, current, journal)
    require(db.running_cluster(state, db.config_json()) == journal['cluster'], 'Live database changed')
    for item, digest in zip(sources, journal['fingerprints']):
        require(Path(item['root'][0]) not in mount_points(), 'Cannot remove a mount point')
        if 'name' in item:
            require(volume(state, journal['project'], item['key'], item['name']) == item, 'Inactive volume changed')
            require(files('fingerprint', item['root']) == digest, 'Inactive files changed')
            storage.command('docker', 'volume', 'rm', item['name'])
        if item.get('bind', True):
            files('separate', item['root'], live)
            files('remove', item['root'], digest, live if database else active_targets, privileged=database)
    path.unlink()
    sync_directory(path.parent)


def dispatch(state, settings, argv):
    db.require_no_restore(state)
    if argv == ['recover']:
        with refresh_sudo():
            recover(state, settings)
        return
    require(not os.path.lexists(state / JOURNAL), 'Run chronicle storage recover first')
    require(sys.stdin.isatty() and sys.stdout.isatty(), 'Use an interactive terminal to move or remove storage')
    if argv in (['cleanup'], ['cleanup', '--backups']):
        with refresh_sudo() as ask:
            cleanup(state, settings, len(argv) == 1, ask)
    elif len(argv) == 3 and argv[0] == 'move' and argv[1] in ('database', 'backups'):
        with refresh_sudo() as ask:
            move(state, settings, argv[1] == 'database', storage.folder_path(argv[2]), ask)
    else:
        raise ValueError('Expected move database|backups DIR, recover, or cleanup [--backups]')

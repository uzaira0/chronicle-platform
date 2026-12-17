"""Restore a missing PG19 keyring only from the verified generation of the running cluster."""
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path

from . import backup_setup as setup
from . import database_identity as db
from . import ingress, key_readiness, partitions
from . import replacement_jobs as jobs
from .common import KEY_RECOVERY_JOURNAL as JOURNAL
from .common import holds_operation_lock, require, run
from .receipts import sync_directory, write_json
from .startup import StartupBudget

KEYRING_FILE = key_readiness.KEY_FILE
STAGE = '/run/chronicle-keyring'
CHANGED = 'The PostgreSQL installation or key generation changed. Keep the original storage and services in place.'
RETRY = 'Key recovery is incomplete. Keep the installation intact and retry ./chronicle keys restore-from-backup.'


def read_generation(result):
    require(result.strip(), 'Cannot confirm the database and WAL keys use the configured keyring. '
            'Keep PostgreSQL running, preserve the key files and run ./chronicle doctor.')
    return json.loads(result)


def generation_sql(*, verify=False):
    checks = "SELECT public.pg_tde_verify_key(); SELECT public.pg_tde_verify_server_key();" if verify else ""
    checksum = f", 'sha256', encode(sha256(pg_read_binary_file('{KEYRING_FILE}')), 'hex')" if verify else ""
    return f"""
        BEGIN READ ONLY;
        SET LOCAL search_path = pg_catalog;
        SET LOCAL TIME ZONE 'UTC';
        {checks}
        SELECT json_build_object(
          'system_identifier', c.system_identifier::text, 'timeline', c.timeline,
          'database', current_database(), 'database_oid', db.oid::bigint,
          'database_key', json_build_object('provider_id', d.provider_id, 'provider_name', d.provider_name,
              'key_name', d.key_name, 'key_creation_time', extract(epoch FROM d.key_creation_time)::text),
          'server_key', json_build_object('provider_id', w.provider_id, 'provider_name', w.provider_name,
              'key_name', w.key_name, 'key_creation_time', extract(epoch FROM w.key_creation_time)::text)
          {checksum})
        FROM public.chronicle_coverage() c CROSS JOIN pg_database db
        CROSS JOIN public.pg_tde_key_info() d
        JOIN public.pg_tde_list_all_database_key_providers() p ON p.id = d.provider_id AND p.name = d.provider_name
        CROSS JOIN public.pg_tde_server_key_info() w
        JOIN public.pg_tde_list_all_global_key_providers() g ON g.id = w.provider_id AND g.name = w.provider_name
        WHERE db.datname = current_database() AND current_setting('server_version_num')::int / 10000 = 19
          AND current_setting('pg_tde.wal_encrypt') = 'on' AND current_setting('pg_tde.cipher') = 'aes_256'
          AND p.type = 'file' AND g.type = 'file'
          AND p.options->>'path' = '{KEYRING_FILE}' AND g.options->>'path' = '{KEYRING_FILE}';
        COMMIT;
    """


def _files(action, digest, size, inode, owner, *, directory=db.KEYRING, stage=STAGE):
    """Runs only inside the isolated backup image. No file content crosses stdout."""
    import hashlib
    import stat

    root = Path(directory)
    info = root.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 26 and stat.S_IMODE(info.st_mode) == 0o700, CHANGED)
    live = root / Path(KEYRING_FILE).name
    staged = root / ('.restore-' + digest)
    require(re.fullmatch('[0-9a-f]{64}', digest) and 0 < size <= 2**24, CHANGED)
    entries = set(root.iterdir())
    require(entries <= {live, staged} and (action == 'publish' or live not in entries), CHANGED)

    def read(path, uid, links=1):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as file:
            s = os.fstat(fd)
            require(stat.S_ISREG(s.st_mode) and stat.S_IMODE(s.st_mode) == 0o600 and s.st_nlink == links
                    and s.st_uid == uid and s.st_size == size, CHANGED)
            data = file.read(size + 1)
            require(len(data) == size and hashlib.sha256(data).hexdigest() == digest, CHANGED)
            return s.st_ino, data

    if action == 'copy':
        _, data = read(Path(stage) / 'candidate', owner)
        os.setgid(26)
        os.setuid(26)
        if not entries:
            # An interrupted copy must not leave a partial file that a retry can mistake for a candidate.
            if not hasattr(os, 'O_TMPFILE'):
                raise ValueError('Key recovery requires Linux anonymous temporary files.')
            fd = os.open(root, os.O_TMPFILE | os.O_RDWR, 0o600)
            with os.fdopen(fd, 'wb') as output:
                output.write(data)
                output.flush()
                os.fsync(fd)
                os.link(f'/proc/self/fd/{fd}', staged, dst_dir_fd=fd, follow_symlinks=True)
        sync_directory(root)
        return read(staged, 26)[0]

    require(action in ('check', 'publish') and entries, CHANGED)
    for path in entries:
        require(read(path, 26, len(entries))[0] == inode, CHANGED)
    if action == 'publish':
        if live not in entries:
            os.link(staged, live, follow_symlinks=False)
        sync_directory(root)
        if staged in entries:
            require(read(live, 26, 2)[0] == inode, CHANGED)
            staged.unlink()
            sync_directory(root)
        require(read(live, 26)[0] == inode, CHANGED)
    return inode


def _docker(*args, timeout=60):
    return run(['docker', *args], capture=True, stderr=subprocess.PIPE, check=True, timeout=timeout).stdout.strip()


ISOLATED = ('run', '--rm', '--pull=never', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges', '--no-healthcheck', '--log-driver', 'none')


def _key_file(binding, proof, action, inode=0, volume=None):
    args = ['--user', '26:26']
    if volume:
        args = ['--user', '0:0', '--cap-add', 'DAC_OVERRIDE', '--cap-add', 'SETUID', '--cap-add', 'SETGID',
                '--mount', f'type=volume,src={volume},dst={STAGE},readonly,volume-nocopy']
    result = _docker(*ISOLATED, *args, '--mount',
                     f'type=volume,src={binding["keyring"]},dst={db.KEYRING},volume-nocopy',
                     '--entrypoint', 'python3', binding['release']['backup'], '-I', '-B', '-c',
                     'import sys,json; sys.path.insert(0,"/"); from chronicle_ops.key_recovery import _files; '
                     'print(_files(*json.loads(sys.argv[1])))',
                     json.dumps([action, proof['keyring_proof']['sha256'], proof['bytes'], inode, os.geteuid()]))
    require(result.isdigit() and int(result) > 0 and (not inode or int(result) == inode), CHANGED)
    return int(result)


def _stage(binding, receipt, generation):
    nonce = secrets.token_hex(16)
    volume = 'chronicle-keyring-' + nonce
    # Keep a private tmpfs mounted between the repository reader and the offline copier.
    opts = f'size=16m,mode=0700,uid={os.geteuid()},gid={os.getegid()},nodev,nosuid,noexec'
    _docker('volume', 'create', '--driver', 'local', '--opt', 'type=tmpfs', '--opt', 'device=tmpfs',
            '--opt', 'o=' + opts, volume)
    try:
        keeper = _docker(*ISOLATED, '-d', '--user', '26:26', '--mount',
                         f'type=volume,src={volume},dst={STAGE},volume-nocopy',
                         '--entrypoint', 'sleep', binding['release']['backup'], '3900')
        try:
            raw = setup.invoke(*jobs._RUN, '-v', f'{volume}:{STAGE}', *jobs._PYTHON,
                               'keyring-stage', receipt['manifest_id'], nonce, timeout=3600)
            proof = jobs._proof(raw, manifest_id=receipt['manifest_id'], repository_id=receipt['repository_id'])
            checksum = proof['keyring_proof']['sha256']
            require(set(proof) == {'keyring_proof', 'manifest_id', 'repository_id', 'bytes'}
                    and type(proof['bytes']) is int and 0 < proof['bytes'] <= 2**24
                    and re.fullmatch('[0-9a-f]{64}', checksum)
                    and proof['keyring_proof'] == dict(generation, sha256=checksum), CHANGED)
            return proof, _key_file(binding, proof, 'copy', volume=volume)
        finally:
            _docker('rm', '--force', keeper)
    finally:
        _docker('volume', 'rm', volume)


def _release(config):
    from . import replacement

    root = Path.cwd().resolve()
    if os.path.lexists(root.parent / 'release-manifest.json'):
        return replacement._release(config)
    services = config['services']
    backup = services['db-backup']
    # verify_container already checked the PostgreSQL source installation and running image.
    require(backup['environment']['RELEASE_VERSION'] == 'development', 'Installed backup needs the release manifest.')
    pins = db.source_image_ids(root, postgres=services['postgres']['image'], backup=backup['image'])
    return dict(path=str(root), version='development', **pins)


def _binding(state, config):
    from . import replacement_target as target

    project = os.environ['CHRONICLE_OPS_PROJECT']
    db.require_no_restore(state)
    system = db.recorded(state)
    registration = db.read_identity(state / '.chronicle-passwords/setup.json', limit=16384)
    require(registration and re.fullmatch(db.SYSTEM_ID, system or '') and setup.fresh_restic_supported(), CHANGED)
    saved = json.loads(registration)
    require(isinstance(saved['entries'], dict) and set(saved['entries']) == {setup.REPOSITORY}
            and len(set(saved['hashes'])) == 2 and len(saved['hashes']) == 2,
            'Key recovery requires one enrolled repository and two distinct keys.')
    container = db.postgres_container(stopped=True)
    status = db.verify_container(container, config)
    key_readiness.check_command(config['services']['postgres'])
    keyring = db.check_default_keyring(state, config, project)
    backup = config['services']['db-backup']
    require(keyring and backup['user'] == f'{os.geteuid()}:{os.getegid()}'
            and backup['environment']['CHRONICLE_BACKUP_ENGINE'] == 'restic'
            and all(m.get('source') != db.KEYRING_VOLUME
                    and (config['volumes'].get(m.get('source')) or {}).get('name') != keyring
                    and not Path(m['target']).is_relative_to(STAGE) and not Path(m['target']).is_relative_to(db.KEYRING)
                    for m in backup['volumes']), CHANGED)
    return {'project': project, 'system': system, 'container': container, 'database': target._database(config),
            'registration': setup.digest(registration), 'release': _release(config),
            'keyring': keyring, 'data': db.volume_name(config)}, status


def _live(state, binding, config, *, verified=False):
    container = binding['container']
    require(db.running_cluster(state, config, pin=container) == binding['system'], CHANGED)
    if verified:
        key_readiness.check_keys(container)
    boot = db.postgres_sql(container, f"""
        BEGIN READ ONLY;
        SET LOCAL search_path = pg_catalog;
        {partitions.ACTIVE}
        SELECT extract(epoch FROM pg_postmaster_start_time())::text
        FROM public.chronicle_storage_history
        WHERE baseline = 'pg19-1' AND public.pg_tde_is_encrypted(tableoid)
          AND to_regnamespace('chronicle_v17') IS NULL AND NOT pg_is_in_recovery()
          AND current_setting('fsync') = 'on'
          AND split_part(current_setting('shared_preload_libraries'), ',', 1) = 'pg_tde'
          AND NOT EXISTS (SELECT FROM pg_prepared_xacts)
          AND pg_try_advisory_xact_lock(83411, 0);
        COMMIT;
    """)
    require(boot, CHANGED)
    generation = read_generation(db.postgres_sql(container, generation_sql(verify=verified)))
    require(generation['system_identifier'] == binding['system'] and generation['database'] == binding['database']
            and generation['database_key']['provider_name'] == 'chronicle_keyring'
            and generation['server_key']['provider_name'] == 'chronicle_wal', CHANGED)
    return boot, generation


def _services(binding, config):
    rows = _docker('ps', '-a', '--no-trunc', '--filter', 'label=com.docker.compose.project=' + binding['project'],
                   '--format', '{{.ID}}|{{.State}}|{{.Label "com.docker.compose.service"}}|'
                   '{{.Label "com.docker.compose.oneoff"}}')
    result = {}
    for row in rows.splitlines():
        identifier, status, service, oneoff = row.split('|')
        if status in ('created', 'exited') or identifier == binding['container']:
            continue
        require(re.fullmatch('[a-f0-9]{64}', identifier) and status == 'running' and oneoff.lower() == 'false'
                and service not in result and service != 'postgres'
                and config['services'][service].get('restart') in ('unless-stopped', 'always'), CHANGED)
        result[service] = identifier
    return result


def _wait_ready(container, services):
    # The backup service becomes healthy only after a full dump and restore test.
    serving = [container, *(services[name] for name in ('backend', 'web', 'web-forward') if name in services)]
    template = '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}'
    budget = StartupBudget.for_launcher()
    while True:
        states = _docker('inspect', '--format', template, *serving,
                         timeout=min(15, budget.remaining('key recovery'))).splitlines()
        require(len(states) == len(serving) and all(s in ('running healthy', 'running starting') for s in states), RETRY)
        if 'running starting' not in states:
            return
        time.sleep(min(1, budget.remaining('key recovery')))


def _shutdown(binding, config, started):
    container = binding['container']
    require(db.verify_container(container, config) == 'exited'
            and _docker('inspect', '--format', '{{.State.StartedAt}} {{.State.ExitCode}} {{.State.OOMKilled}}',
                        container) == started + ' 0 false'
            and db.volume_identity(config) == binding['system'], CHANGED)
    result = db.volume_probe(config, '/data/db', 'LC_ALL=C exec pg_controldata /data/db')
    require(not result.returncode and re.search(r'^Database cluster state:\s*shut down$', result.stdout, re.MULTILINE), CHANGED)


def _recover(state, journal):
    from .replacement_target import require_isolated

    config = db.config_json()
    binding, status = _binding(state, config)
    project, container = binding['project'], binding['container']
    fence = ingress.fence_path(state)
    require(not fence.is_symlink() and not fence.parent.is_symlink(), CHANGED)
    saved = db.read_identity(journal, limit=65536)

    def save(phase):
        tx['phase'] = phase
        write_json(journal, tx)

    if saved is None:
        require(status == 'running', 'Missing-key recovery needs the original running PostgreSQL container.')
        require(not run(['docker', 'exec', '-u', '26', container, '/bin/bash', '-euc',
                         '[[ ! -e "$1" && ! -L "$1" ]]', 'missing-key', KEYRING_FILE],
                        quiet=True, timeout=15).returncode,
                'Recovery requires a missing file. Preserve the existing keyring and check permissions.')
        boot, generation = _live(state, binding, config)
        setup.require_fresh_registration()
        receipt = jobs.status(state, binding['system'], binding['database'], key_only=True)
        try:
            proof, inode = _stage(binding, receipt, generation)
        except (ValueError, subprocess.SubprocessError):
            names = [generation[key]['key_name'] for key in ('database_key', 'server_key')]
            detail = ' Expected database and WAL generations ' + ', '.join(names) + '.' if all(
                re.fullmatch('[a-zA-Z0-9_-]{1,100}', name) for name in names) else ''
            raise ValueError('Cannot prove the backup keyring. Do not restart PostgreSQL.' + detail) from None
        require(_live(state, binding, config) == (boot, generation), CHANGED)
        started = _docker('inspect', '--format', '{{.State.StartedAt}}', container)
        require(started, CHANGED)
        tx = {'binding': binding, 'boot': boot, 'started': started, 'proof': proof, 'inode': inode,
              'services': _services(binding, config), 'owns_fence': not os.path.lexists(fence)}
        save('closing')
    else:
        tx = json.loads(saved)
        require(tx['binding'] == binding and type(tx['owns_fence']) is bool, CHANGED)
    proof, inode, services = tx['proof'], tx['inode'], tx['services']
    require(all(re.fullmatch('[a-f0-9]{64}', item) and item != container for item in services.values()), CHANGED)
    require(tx['phase'] in ('closing', 'stopping', 'starting', 'resuming') and type(inode) is int and inode > 0, CHANGED)

    def check_source():
        boot, generation = _live(state, binding, config)
        require(boot == tx['boot'] and dict(generation, sha256=proof['keyring_proof']['sha256'])
                == proof['keyring_proof'], CHANGED)

    if tx['phase'] == 'closing':
        require(status == 'running', CHANGED)
        _key_file(binding, proof, 'check', inode)
        if saved is not None:
            check_source()
    if tx['owns_fence']:
        ingress.close_ingress(state)
    require(fence.is_file(), CHANGED)
    if tx['phase'] == 'closing':
        running = _services(binding, config)
        require(running.items() <= services.items(), CHANGED)
        if running:
            _docker('stop', '-t', '300', *running.values(), timeout=600)
        require_isolated(project, container)
        save('stopping')
    if tx['phase'] == 'stopping':
        if status == 'running':
            require_isolated(project, container)
            _key_file(binding, proof, 'check', inode)
            check_source()
            # A timeout leaves the stop pending. Never let Docker escalate to SIGKILL.
            _docker('stop', '-t', '-1', container, timeout=600)
        _shutdown(binding, config, tx['started'])
        require_isolated(project, None)
        _key_file(binding, proof, 'publish', inode)
        save('starting')
    require(tx['phase'] in ('starting', 'resuming'), CHANGED)
    if tx['phase'] == 'starting':
        current = db.verify_container(container, config)
        if current == 'exited':
            _shutdown(binding, config, tx['started'])
            require_isolated(project, None)
            _key_file(binding, proof, 'publish', inode)
        else:
            require(current == 'running', CHANGED)
            require_isolated(project, container)
        db.start_pinned(container, db.DEFAULT_STARTUP_TIMEOUT_SECONDS)
    boot, verified = _live(state, binding, config, verified=True)
    require(boot != tx['boot'] and verified == proof['keyring_proof'], CHANGED)
    jobs._job('consent-ready')
    save('resuming')
    running = _services(binding, config)
    require(running.items() <= services.items(), CHANGED)
    for service, identifier in services.items():
        if service not in running:
            _docker('start', identifier)
    _wait_ready(container, services)
    require(_services(binding, config) == services, RETRY)
    if tx['owns_fence']:
        ingress.open_ingress(state)
    journal.unlink()
    sync_directory(journal.parent)
    print('Restored the missing keyring and verified the database and WAL keys.')


def restore():
    state = Path(os.environ['CHRONICLE_OPS_STATE'])
    require(holds_operation_lock(state), 'Use ./chronicle keys restore-from-backup to lock this installation.')
    journal = state / JOURNAL
    try:
        _recover(state, journal)
    except (KeyError, TypeError, OSError, ValueError, subprocess.SubprocessError) as error:
        if os.path.lexists(journal):
            raise ValueError(RETRY) from None
        if isinstance(error, ValueError):
            raise
        raise ValueError('Cannot confirm the installed PostgreSQL and backup. Do not restart PostgreSQL.') from None

"""Keep an installed deployment tied to its PostgreSQL cluster across container recreation."""
import json
import os
import re
import secrets
import stat
import subprocess
import time
from pathlib import Path

from .common import compose, interrupted_replacement, require, run, same_path
from .receipts import sync_directory, write_text
from .release import (
    OWNER_FILE,
    parse_version,
    postgres_sql,
    read_manifest,
    require_release_files,
)
from .startup import DEFAULT_STARTUP_TIMEOUT_SECONDS, startup_timeout

MARKER = '.chronicle-database/system-id'
RESTORING = '.chronicle-database/restore-reservation'
RESTORE_FENCE = '.chronicle-database/restore-required'
PASSWORD_REPLACEMENT = '.chronicle-passwords/replace-1.json'
PASSWORD_REPAIR = '.chronicle-passwords/restore-1.json'
UNINSTALL = '.chronicle-database/uninstall.json'
FRESH = 'awaiting-first-start'
SYSTEM_ID = r'[1-9][0-9]{0,19}'
RESERVATION = (r'starting-([0-9a-f]{64})(?: ([0-9a-f]{64}) ([a-zA-Z0-9][a-zA-Z0-9_.-]*)'
               rf'(?: ([0-9a-f]{{12}}) ({SYSTEM_ID}))?)?')
KEYRING = '/var/lib/postgresql/tde-keyring'
KEYRING_VOLUME = 'postgres_tde_keyring'
KEYRING_RESERVATION = '.chronicle-database/keyring-reservation'
# Compose 5 discovers project-labelled volumes during down -v even when external.
KEYRING_PROJECT = 'io.chronicle.project'
KEYRING_ROLE = 'io.chronicle.volume'
KEYRING_LABEL = 'io.chronicle.keyring-reservation'
# Compare container metadata only. No command runs on the host.
# nosemgrep: host-system-bash-argv
STORAGE_ENTRYPOINT = ['/bin/bash', '/storage-entrypoint.sh']
RESTORE_RESERVATION = RESERVATION + r'(?: keyring-([0-9a-f]{64}|plain))?'
PINNED_CONTAINER = 'CHRONICLE_OPS_POSTGRES_CONTAINER'
HINT = ('Check .chronicle-database/system-id, the Docker context and docker volume inspect for the original volume. '
        'Preserve the original volume, keyring and backups while checking the installation.')


class PostgresNotReady(ValueError):
    pass


def store_identity(state, identity, *, restoring=False):
    path = Path(state) / (RESTORING if restoring else MARKER)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    sync_directory(state)
    recorded(state)
    if restoring:
        restore_reservation(state)
    write_text(path, identity + '\n')


def restore_reservation(state):
    value = read_identity(Path(state) / RESTORING)
    reservation = re.fullmatch(RESTORE_RESERVATION, value or '')
    require(value is None or (reservation and reservation[2] and (not reservation[6] or reservation[5])),
            f'Invalid restore reservation. {HINT}')
    return value


def require_installed_storage(state):
    require(not os.path.lexists(Path(state) / UNINSTALL),
            'Storage removal has begun. Follow docs/UNINSTALL-DATA-DELETION.md to finish uninstalling.')


def restore_fence(state):
    content = read_identity(Path(state) / RESTORE_FENCE)
    if content is None:
        return None
    review = json.loads(content)
    fields = {'project', 'target', 'digest'}
    require(isinstance(review, dict) and set(review) in (fields, fields | {'rejected_target'})
            and all(isinstance(value, str) for value in review.values())
            and re.fullmatch('[a-z0-9][a-z0-9_-]{0,254}', review['project'])
            and re.fullmatch('[a-f0-9]{64}', review['digest'])
            and (review['target'] == 'empty' or re.fullmatch(SYSTEM_ID, review['target']))
            and ('rejected_target' not in review or (re.fullmatch(SYSTEM_ID, review['rejected_target'])
                 and review['target'] in ('empty', review['rejected_target']))),
            'Invalid restore fence. Preserve the state directory for review.')
    return review


def check_restore_approval(state, *, project, target, digest, abandon=False, supersede=None, observed=None):
    """Only a confirmed rejection on this exact cluster permits a new dump approval."""
    require_installed_storage(state)
    require(project and len(project) <= 255 and re.fullmatch('[a-z0-9][a-z0-9_-]*', project) and
            (target == 'empty' or re.fullmatch(SYSTEM_ID, target)) and re.fullmatch('[a-f0-9]{64}', digest),
            'Invalid restore project, destination or dump digest')
    previous = restore_fence(state)
    if abandon:
        require(target == 'empty' and supersede is None and
                (previous is not None or not restore_reservation(state)) and
                (previous is None or (previous['project'] == project and previous['digest'] == digest)),
                'Abandoning a reservation requires empty storage, the original project and the original reviewed dump')
    elif supersede is not None:
        require(observed and digest != supersede and previous == {
            'project': project, 'target': target, 'digest': supersede, 'rejected_target': observed},
            'Changing the dump requires a confirmed rejection of the prior digest on this project and database')
    elif previous is not None:
        require('rejected_target' not in previous or previous['rejected_target'] == observed,
                'The rejected dump belongs to a different database')
        require_restore_fence(state, project=project, target=target, digest=digest, allow_rejected=True)
    return previous


def fence_restore(state, *, project, target, digest, abandon=False, supersede=None, observed=None):
    """Atomically consume rejection evidence before another attempt. Never lift the startup block."""
    from .receipts import write_json
    previous = check_restore_approval(state, project=project, target=target, digest=digest, abandon=abandon,
                                      supersede=supersede, observed=observed)
    approval = {'project': project, 'target': target, 'digest': digest}
    if previous == approval:
        return
    path = Path(state) / RESTORE_FENCE
    path.parent.mkdir(mode=0o700, exist_ok=True)
    sync_directory(state)
    write_json(path, approval)


def record_rejected_restore(state, *, project, target, digest, observed):
    from .receipts import write_json
    approval = {'project': project, 'target': target, 'digest': digest}
    require(restore_fence(state) == approval and re.fullmatch(SYSTEM_ID, observed)
            and target in ('empty', observed), 'Cannot record a rejection against a different restore target')
    write_json(Path(state) / RESTORE_FENCE, {**approval, 'rejected_target': observed})


def require_restore_fence(state, *, project, target, digest, allow_rejected=False):
    current = restore_fence(state)
    require(current and current['project'] == project and current['target'] == target and current['digest'] == digest
            and (allow_rejected or 'rejected_target' not in current),
            'Restore must match the original project, destination and reviewed dump')


def clear_restore_fence(state, *, project, target, digest):
    if restore_fence(state) is not None:
        require_restore_fence(state, project=project, target=target, digest=digest)
        path = Path(state) / RESTORE_FENCE
        path.unlink()
        sync_directory(path.parent)


def require_no_restore(state, *, resuming_password_repair=False, replacing=False):
    require_installed_storage(state)
    # Startup can advance system-id and storage moves can replace the enrolled directories.
    # Both invalidate the original repair target, even after the service cache has been filled.
    require(replacing or not os.path.lexists(Path(state) / PASSWORD_REPLACEMENT),
            'Finish ./chronicle passwords replace 1 on the original server and disks first.')
    require(resuming_password_repair or not os.path.lexists(Path(state) / PASSWORD_REPAIR),
            'Finish ./chronicle passwords restore 1 with the original settings and disks first.')
    require(restore_fence(state) is None, f'An unfinished restore must be completed first. {HINT}')
    require(restore_reservation(state) is None, f'An unfinished restore must be completed first. {HINT}')


def recorded(state):
    value = read_identity(Path(state) / MARKER)
    require(value in (None, FRESH) or re.fullmatch(SYSTEM_ID, value) or re.fullmatch(RESERVATION, value),
            f'Invalid database identity file. {HINT}')
    return value


def recorded_previous(state, release_version):
    parse_version(release_version, 'previous database identity')
    value = read_identity((Path(state) / MARKER).with_name('previous-' + release_version))
    require(value is None or re.fullmatch(SYSTEM_ID, value), f'Invalid previous database identity. {HINT}')
    return value


def read_identity(path, *, limit=512):
    if os.path.lexists(path.parent):
        parent = path.parent.lstat()
        require(stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.geteuid()
                and not parent.st_mode & 0o077, f'Unsafe database identity directory. {HINT}')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and not info.st_mode & 0o077 and info.st_nlink == 1 and info.st_size <= limit,
                f'Unsafe database identity file. {HINT}')
        return os.read(fd, limit + 1).decode('ascii').strip()
    finally:
        os.close(fd)


def setup(state):
    # Re-running setup must never authorize a replacement for a missing database.
    require_no_restore(state)
    if not os.path.lexists(Path(state) / OWNER_FILE) and recorded(state) is None:
        store_identity(state, FRESH)


def default_keyring(project):
    require(re.fullmatch(r'[a-z0-9][a-z0-9_-]*', project), 'Invalid PostgreSQL project')
    return f'{project}_{KEYRING_VOLUME}_19'


def inspect_default_keyring(project, reservation):
    name = default_keyring(project)
    template = '{"driver":{{json .Driver}},"options":{{json .Options}},"labels":{{json .Labels}}}'
    spec = json.loads(run(['docker', 'volume', 'inspect', '--format', template, name],
                          capture=True, check=True, timeout=15).stdout)
    labels = spec.get('labels') or {}
    require(spec['driver'] == 'local' and spec['options'] in (None, {}) and
            'com.docker.compose.project' not in labels and 'com.docker.compose.volume' not in labels and
            labels.get(KEYRING_PROJECT) == project and labels.get(KEYRING_ROLE) == KEYRING_VOLUME and
            (reservation is None or labels.get(KEYRING_LABEL) == reservation),
            f'Wrong PostgreSQL key store {name}. Preserve the original volume and check the Docker context.')


def setup_keyring(state, project):
    """Called under the setup lock after publishing settings and checking encrypted storage."""
    require_no_restore(state)
    if recorded(state) != FRESH:
        return
    name = default_keyring(project)
    path = Path(state) / KEYRING_RESERVATION
    reservation = read_identity(path)
    existing = docker_volumes()
    if reservation is None:
        require(name not in existing and f'{project}_postgres_data_19' not in existing,
                'PostgreSQL volumes already exist. Resume the original installation.')
        # Docker volume create can return a volume that won a race. Only this setup can
        # accept the volume carrying its random label, including after an interrupted create.
        reservation = secrets.token_hex(16)
        write_text(path, reservation + '\n')
    require(re.fullmatch('[0-9a-f]{32}', reservation), 'Invalid key store reservation')
    if name not in existing:
        require(f'{project}_postgres_data_19' not in existing, 'Missing key store for existing PostgreSQL data')
        created = run(['docker', 'volume', 'create', '--driver', 'local',
                       '--label', f'{KEYRING_PROJECT}={project}',
                       '--label', f'{KEYRING_ROLE}={KEYRING_VOLUME}',
                       '--label', f'{KEYRING_LABEL}={reservation}', name],
                      capture=True, check=True, timeout=30).stdout.strip()
        require(created == name, 'Unexpected PostgreSQL key store')
    inspect_default_keyring(project, reservation)


def check_default_keyring(state, config, project, *, fresh=False):
    """The moved pair uses separately guarded, generation-specific disk bindings."""
    spec = config['volumes'].get(KEYRING_VOLUME) or {}
    data = config['volumes'].get('postgres_data') or {}
    name = default_keyring(project)
    reservation = read_identity(Path(state) / KEYRING_RESERVATION)
    moved = re.fullmatch(re.escape(name) + '_([0-9a-f]{32})', spec.get('name', ''))
    if moved:
        require(not spec.get('external') and spec.get('driver_opts') and data.get('driver_opts') and
                data['name'] == f'{project}_postgres_data_19_{moved[1]}' and
                verify_keyring(config) == spec['name'], 'Invalid moved PostgreSQL storage pair')
        verify_data_device(config, data['name'])
        return spec['name']
    if (reservation is None and not spec.get('external') and spec.get('name') != name and
            data.get('name') != f'{project}_postgres_data_19'):
        return
    require(spec.get('external') is True and spec.get('name') == verify_keyring(config) == name and
            not spec.get('driver_opts') and
            sum((item or {}).get('name') == name for item in config['volumes'].values()) == 1,
            'The default PostgreSQL key store must be a separate external volume for this project')
    require((not fresh and reservation is None) or re.fullmatch('[0-9a-f]{32}', reservation or ''),
            'Missing or invalid PostgreSQL key store reservation. Check the setup directory.')
    inspect_default_keyring(project, reservation)
    return name


def named_mount(config, service_name, target):
    service = config['services'].get(service_name, {})
    mounts = [m for m in service.get('volumes', []) if m['target'] == target]
    require(len(mounts) == 1 and mounts[0]['type'] == 'volume', f'PostgreSQL requires a named volume at {target}')
    require(not any(m['target'].startswith(target + '/') for m in service['volumes']) and
            not (mounts[0].get('volume') or {}).get('subpath'), 'PostgreSQL volume subpaths are unsupported')
    name = config['volumes'][mounts[0]['source']]['name']
    require(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', name), 'invalid PostgreSQL volume name')
    return name


def verify_keyring(config):
    keyring = named_mount(config, 'postgres', KEYRING)
    require(keyring != named_mount(config, 'postgres', '/data/db') and
            keyring == named_mount(config, 'db-init', KEYRING),
            'PostgreSQL and db-init must share a separate keyring volume')
    return keyring


def volume_name(config, target='/data/db'):
    service = config['services']['postgres']
    require((service.get('environment') or {}).get('PGDATA', '/data/db') == '/data/db',
            'PostgreSQL PGDATA overrides are unsupported')
    # Only accept the shipped form of PostgreSQL settings. -D, --data-directory and
    # config_file can move the server off the volume inspected by pg_controldata.
    command = service.get('command', ['postgres'])
    guarded = bool(config['volumes'].get('postgres_data', {}).get('driver_opts'))
    require(isinstance(command, list) and command and
            service.get('entrypoint') == (STORAGE_ENTRYPOINT if guarded else None),
            'Unsupported PostgreSQL command or entrypoint')
    options = command[1:] if command[0] == 'postgres' else command
    require(len(options) % 2 == 0 and all(
        flag == '-c' and '=' in setting and setting.partition('=')[0].strip().lower().replace('-', '_')
        not in ('data_directory', 'config_file') for flag, setting in zip(options[::2], options[1::2])),
        'PostgreSQL command cannot override data_directory or config_file')
    return named_mount(config, 'postgres', target)


def image_info(image):
    template = '{"id":{{json .Id}},"entrypoint":{{json .Config.Entrypoint}},"labels":{{json .Config.Labels}}}'
    return json.loads(run(['docker', 'image', 'inspect', '--format', template, image],
                          capture=True, check=True, timeout=15).stdout)


def probe_image(config, directory=None):
    from .envfile import read_env, value
    from .image_signatures import verify_release_images
    directory = Path(directory or Path.cwd()).resolve()
    path = directory.parent / 'release-manifest.json'
    template = directory / '.env.example'
    image = config['services']['postgres']['image']
    version = (config['services'].get('config-guard', {}).get('environment') or {}).get('RELEASE_VERSION')
    if os.path.lexists(path):
        manifest, _ = read_manifest(path, False, discovery=True, installed=True)
        require_release_files(directory.parent, path, {'selfhost/.env.example': manifest['files']['selfhost/.env.example']})
        pins = manifest['images']
        # Before the first-party PostgreSQL build, the pinned Percona image was a runtime-N entry.
        pinned = pins.get('postgres') == image if 'postgres' in pins else any(
            key.startswith('runtime-') and pin == image for key, pin in pins.items())
        require(pinned and value(read_env(template), 'POSTGRES_IMAGE') == image,
                'PostgreSQL image differs from the installed release inventory')
        verify_release_images(directory.parent, manifest)
        require(re.fullmatch(r'[^@\s]+@sha256:[0-9a-f]{64}', image), 'PostgreSQL probe needs a pinned release image')
        return image
    require(version == 'development' and (not template.exists() or
            value(read_env(template), 'RELEASE_VERSION') in ('', 'development')),
            'Installed PostgreSQL probe needs the release manifest')
    return source_image_ids(directory, postgres=image)['postgres']


def source_image_ids(directory, **images):
    from .images import INPUTS_TREE_LABEL, SOURCE_IMAGES, SOURCE_TAG_PREFIX
    pins = {}
    revision = tree = ''
    for component, image in images.items():
        name = 'PostgreSQL' if component == 'postgres' else component
        tag = re.fullmatch(rf'{SOURCE_TAG_PREFIX}-{component}:source-([0-9a-f]{{16}})', image)
        require(tag or re.fullmatch(r'[^@\s-][^@\s]*@sha256:[0-9a-f]{64}', image),
                f'{name} probe needs a pinned release or locally built source image')
        if not revision:
            revision, tree = run(['git', '-C', str(directory.parent), 'rev-parse', 'HEAD', 'HEAD^{tree}'],
                                 capture=True, check=True, timeout=15).stdout.split()
        info = image_info(image)
        labels = info['labels'] or {}
        require(re.fullmatch('[0-9a-f]{40}', revision) and re.fullmatch('[0-9a-f]{40}', tree)
                and (not tag or tag[1] == revision[:16]) and labels.get('org.opencontainers.image.revision') == revision
                and labels.get(INPUTS_TREE_LABEL) == tree and re.fullmatch('sha256:[0-9a-f]{64}', info['id']),
                f'{name} image does not match this source build')
        if not tag:
            # All first-party images share the same revision and tree labels.
            source = next(item for item in SOURCE_IMAGES if item.component == component)
            require(image_info(source.tag(revision))['id'] == info['id'],
                    f'Digest does not match the local {name} build')
        pins[component] = info['id']
    return pins


def docker_volumes():
    return run(['docker', 'volume', 'ls', '-q'], capture=True, check=True, timeout=15).stdout.splitlines()


def verify_data_device(config, name, directory=None):
    """Compose preserves existing named volumes even when the requested bind device changes."""
    spec = config['volumes'].get('postgres_data', {})
    if not spec.get('driver_opts'):
        return
    from .envfile import read_env, value
    from .storage import check_database
    settings = read_env(Path(directory or '.') / '.env')
    check_database(settings)
    path = value(settings, 'CHRONICLE_DATA_DIR')
    guard = value(settings, 'CHRONICLE_DATA_GUARD')
    service = config['services']['postgres']
    require(guard and service.get('environment', {}).get('CHRONICLE_DATA_GUARD') == guard,
            'Wrong PostgreSQL storage guard')
    verify_binding(spec, name, path)
    keyring = value(settings, 'CHRONICLE_KEYRING_DIR')
    if keyring:
        verify_binding(config['volumes']['postgres_tde_keyring'], verify_keyring(config), keyring)


def verify_binding(spec, name, path):
    expected = {'type': 'none', 'o': 'bind', 'device': path}
    require(path and spec.get('name') == name and spec.get('driver') == 'local' and
            spec['driver_opts'] == expected, 'Unexpected PostgreSQL volume options')
    actual = json.loads(run(['docker', 'volume', 'inspect', '--format',
                             '{"driver":{{json .Driver}},"options":{{json .Options}}}', name],
                            capture=True, check=True, timeout=15).stdout)
    require(actual == {'driver': 'local', 'options': expected}, 'Wrong PostgreSQL data disk. Check chronicle storage')


def volume_probe(config, target, probe, *, fresh=False, directory=None):
    name = volume_name(config, target)
    image = probe_image(config, directory)
    # A Docker volume mount can create a missing volume. Check existence first.
    if name not in docker_volumes():
        kind = 'keyring volume' if target == KEYRING else 'volume'
        require(fresh, f'PostgreSQL {kind} {name} is missing. {HINT}')
        return None
    if target == '/data/db':
        verify_data_device(config, name, directory)
    return run(['docker', 'run', '--rm', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges', '--mount',
                f'type=volume,src={name},dst=/data/db,readonly,volume-nocopy',
                '--entrypoint', '/bin/sh', image, '-c', probe], capture=True, timeout=60)


def volume_identity(config, *, fresh=False, directory=None, allow_empty=False, origin=None, target='/data/db',
                    initial=False, container=None):
    probe = """set -eu
    contents=$(ls -Aq /data/db)
    if [ -z "$contents" ]; then echo empty; exit; fi
    test -s /data/db/PG_VERSION && test -s /data/db/global/pg_control || exit 1
    """
    if origin:
        probe += """test -f /data/db/.chronicle-init && test ! -L /data/db/.chronicle-init || exit 1
        head -c 35 /data/db/.chronicle-init
        if [ "$(cat /data/db/PG_VERSION)" = 19 ]; then
            file=/data/db/.chronicle-wal-init
            test -s "$file" && test -f "$file" && test ! -L "$file" || exit 1
            printf 'wal '
            head -c 128 "$file"
        fi
        """
    probe += 'LC_ALL=C exec pg_controldata /data/db'
    if target == KEYRING:
        probe = 'set -eu; contents=$(ls -Aq /data/db); test -z "$contents" && echo empty'
    result = volume_probe(config, target, probe, fresh=fresh, directory=directory)
    if result is None:
        return None
    if (fresh or allow_empty) and not result.returncode and result.stdout.strip() == 'empty':
        return None
    require(target != KEYRING, f'Fresh PostgreSQL requires an empty keyring volume. {HINT}')
    match = re.search(rf'^Database system identifier:\s*({SYSTEM_ID})$', result.stdout, re.MULTILINE)
    if result.returncode or not match:
        raise ValueError(f'PostgreSQL volume {volume_name(config, target)} is empty or unreadable. {HINT}')
    if origin:
        require(result.stdout.startswith(origin[:12] + ' ' + match[1] + '\n'),
                f'Cannot prove this container initialized PostgreSQL. {HINT}')
        line = result.stdout.splitlines()[1]
        if line.startswith('wal '):
            verify_wal_init(config, line, origin[:12], match[1], container, directory)
        elif initial:
            empty_keyring(config, directory=directory)
    return match[1]


def verify_wal_init(config, line, origin, target, container, directory):
    verify_keyring(config)
    proof = re.fullmatch(r'wal ' + origin + ' ' + target + r' ([1-9][0-9]{0,6}) ([a-f0-9]{64})', line)
    if proof is None:
        raise ValueError('Missing or invalid initial WAL keyring proof')
    result = volume_probe(config, KEYRING, f"""set -eu
        # db-init appends the table key to the WAL keyring. Hash only the original bytes.
        file=/data/db/chronicle-keyring.per
        test "$(ls -Aq /data/db)" = chronicle-keyring.per && test -f "$file" && test ! -L "$file" &&
            test "$(stat -c '%u:%a' "$file")" = 26:600 || exit 1
        printf '%s ' "$(stat -c %s "$file")"
        head -c {proof[1]} "$file" | sha256sum | cut -d' ' -f1
    """, directory=directory)
    size, _, digest = result.stdout.strip().partition(' ')
    require(not result.returncode and digest == proof[2] and size.isdigit() and int(size) >= int(proof[1]),
            'Initial PostgreSQL WAL keyring changed')
    if container:
        table_check = 'SELECT public.pg_tde_verify_key();' if size != proof[1] else ''
        require(postgres_sql(container, f"""
            SET search_path = pg_catalog;
            {table_check}
            SELECT public.pg_tde_verify_server_key();
            SELECT system_identifier FROM pg_control_system()
            CROSS JOIN public.pg_tde_server_key_info() k
            JOIN public.pg_tde_list_all_global_key_providers() p ON p.id = k.provider_id AND p.name = k.provider_name
            WHERE current_setting('pg_tde.wal_encrypt') = 'on' AND k.key_name = 'chronicle_wal_key'
              AND p.name = 'chronicle_wal' AND p.type = 'file'
              AND p.options->>'path' = '{KEYRING}/chronicle-keyring.per'
        """) == target, 'Cannot verify the initial PostgreSQL WAL keyring provider')
        if table_check:
            verify_provider(container, target, digest)


def empty_keyring(config, *, fresh=False, directory=None):
    verify_keyring(config)
    volume_identity(config, fresh=fresh, allow_empty=True, target=KEYRING, directory=directory)


def keyring_identity(config):
    verify_keyring(config)
    enabled = (config['services']['db-init'].get('environment') or {}).get('ENABLE_ENCRYPTION', 'true')
    if enabled == 'false':
        empty_keyring(config)
        return 'plain'
    require(enabled == 'true', 'Cannot determine encryption settings for the PostgreSQL keyring')
    result = volume_probe(config, KEYRING, """set -eu
        file=/data/db/chronicle-keyring.per
        test -f "$file" && test ! -L "$file" && test -s "$file" || exit 1
        exec openssl dgst -sha256 -r "$file"
    """)
    digest = result.stdout.partition(' ')[0]
    require(not result.returncode and re.fullmatch('[0-9a-f]{64}', digest),
            'Missing or unreadable PostgreSQL keyring file')
    return digest


def paired_keyring(config, digest, *, container=None, target=None):
    actual = keyring_identity(config)
    require(actual == digest or (actual == 'plain' and digest is None),
            'Restore requires the matching --target-keyring-sha256 from a trusted copy of the target keyring')
    if container:
        verify_provider(container, target, actual)


def verify_provider(container, target, digest):
    # A running server can still have the old key in memory after a file substitution.
    # Check both the on-disk digest and the active provider of the intended cluster.
    if digest == 'plain':
        query = """SELECT system_identifier::text || '|plain' FROM pg_catalog.pg_control_system()
            WHERE NOT EXISTS (SELECT FROM pg_catalog.pg_class c JOIN pg_catalog.pg_am a ON a.oid = c.relam
                              WHERE a.amname = 'tde_heap')"""
        provider = 'plain'
    else:
        query = f"""SELECT system_identifier::text || '|' || k.provider_name FROM pg_catalog.pg_control_system()
            CROSS JOIN pg_tde_key_info() k JOIN pg_tde_list_all_database_key_providers() p ON p.name = k.provider_name
            WHERE k.key_name <> '' AND p.type = 'file' AND p.options->>'path' = '{KEYRING}/chronicle-keyring.per'"""
        provider = 'chronicle_keyring'
    require(postgres_sql(container, query) == f'{target}|{provider}', 'Cannot verify the PostgreSQL keyring provider')


def record_init_keyring(state, target, container):
    """Pin the result of db-init before replay so a retry can verify the same keyring."""
    config = config_json()
    proof = re.fullmatch(RESTORE_RESERVATION, restore_reservation(state) or '')
    if (not proof or proof[1] != container or proof[5] != target or postgres_container() != container
            or (proof[2], proof[3]) != reservation_config(config)):
        raise ValueError('Cannot verify the restore reservation for the keyring')
    require(live_identity(container, config, origin=proof[4]) == target, 'Restore target changed before keyring check')
    digest = keyring_identity(config)
    verify_provider(container, target, digest)
    if proof[6]:
        require(proof[6] == digest, 'Restore keyring changed after database initialization')
    else:
        store_identity(state, f'{proof[0]} keyring-{digest}', restoring=True)


def verify_mount(container, config, directory=None):
    result = run(['docker', 'inspect', '--format', '{{json .Mounts}}', container],
                 capture=True, check=True, timeout=15)
    actual = json.loads(result.stdout)
    targets = ['/data/db']
    if any(m['target'] == KEYRING for m in config['services']['postgres']['volumes']):
        if 'db-init' in config['services']:
            verify_keyring(config)
        targets.append(KEYRING)
    for target in targets:
        mounts = [m for m in actual if Path(m['Destination']).is_relative_to(target)
                  or m['Destination'] == '/etc/hostname']
        require(len(mounts) == 1 and mounts[0]['Destination'] == target and
                mounts[0].get('Type', 'volume') == 'volume' and mounts[0].get('Name') == volume_name(config, target) and
                not (mounts[0].get('Subpath') or mounts[0].get('SubPath')),
                f'Wrong live PostgreSQL mount. {HINT}')
        if target == '/data/db':
            verify_data_device(config, mounts[0]['Name'], directory)


def live_identity(container, config, *, directory=None, origin=None, initial=False):
    health = run(['docker', 'inspect', '--format', '{{.State.Health.Status}}', container],
                 capture=True, check=True, timeout=15).stdout.strip()
    # During interrupted recreation Docker can report unhealthy before Compose drops the old ID.
    if health in ('starting', 'unhealthy'):
        raise PostgresNotReady(f'PostgreSQL is {health}')
    require(health == 'healthy', 'PostgreSQL is not healthy enough to record its identity')
    verify_mount(container, config, directory)
    try:
        actual = postgres_sql(container, 'SELECT system_identifier FROM pg_control_system()')
    except subprocess.CalledProcessError as error:
        # Docker health can lag shutdown. psql exits 2 on a lost connection.
        if error.returncode == 2 or postgres_container() != container:
            raise PostgresNotReady('PostgreSQL disconnected during identity verification') from error
        raise
    require(actual == volume_identity(config, directory=directory, origin=origin, initial=initial, container=container),
            f'PostgreSQL is running from a different volume. {HINT}')
    return actual


def bind_running(state, container, config, *, legacy=False, target=None, directory=None):
    require_installed_storage(state)
    if target is None:
        require_no_restore(state)
    expected = recorded(state)
    pending = restore_reservation(state)
    require(not pending or target is not None, f'An unfinished restore must be completed first. {HINT}')
    reservation = re.fullmatch(RESTORE_RESERVATION if pending else RESERVATION,
                               (pending if target is not None else expected) or '')
    if reservation:
        if pending:
            require(reservation[5] == target and (reservation[2], reservation[3]) == reservation_config(config),
                    f'Restore reservation changed. {HINT}')
        else:
            require(reservation[1] == container, 'PostgreSQL initialization does not match the reserved container')
    origin = (reservation[4] or container) if reservation else None
    actual = live_identity(container, config, directory=directory, origin=origin, initial=bool(reservation and not target))
    if target is not None:
        require(target == actual, f'Restore target changed. {HINT}')
        if pending and reservation:
            require(reservation[6], 'Missing restore keyring proof')
            paired_keyring(config, reservation[6], container=container, target=actual)
    elif reservation:
        require(not reservation[5] or reservation[5] == actual, f'Recovered PostgreSQL cluster changed. {HINT}')
    else:
        require(expected == actual or (legacy and expected is None), f'PostgreSQL cluster identity changed. {HINT}')
    if expected != actual:
        store_identity(state, actual)
    if pending:
        path = Path(state) / RESTORING
        path.unlink()
        sync_directory(path.parent)
    return actual


def check(state, config, *, directory=None):
    require_no_restore(state)
    expected = recorded(state)
    require(expected, f'Missing PostgreSQL identity. {HINT}')
    first = expected == FRESH
    actual = volume_identity(config, fresh=first, directory=directory)
    require(actual == (None if first else expected), f'Wrong PostgreSQL cluster. {HINT}')
    if first:
        empty_keyring(config, fresh=True, directory=directory)
    return first


def postgres_container(*, stopped=False):
    return compose('ps', *(['--all'] if stopped else []), '-q', 'postgres',
                   capture=True, check=True, timeout=15).stdout.strip()


def running_cluster(state, config, *, target=None, pin=None, allow_stopped=False):
    container = postgres_container()
    if not container and allow_stopped:
        return check(state, config)
    require(container, f'No running PostgreSQL cluster to verify. {HINT}')
    require((pin is None or pin == container) and os.environ.get(PINNED_CONTAINER, container) == container,
            f'PostgreSQL container changed. {HINT}')
    return bind_running(state, container, config, target=target)


def require_abandonment(marker, pending, replace, expected):
    require(replace and expected is None and (pending or (marker or '').startswith('starting-')),
            'Abandoning an interrupted reservation requires explicit replacement with empty storage')


def stopped_restore_container(config, expected, *, repair=False):
    listed = postgres_container(stopped=True)
    containers = listed.splitlines()
    if len(containers) < 2:
        return listed
    require(expected and re.fullmatch(SYSTEM_ID, expected), 'Cannot repair an unverified PostgreSQL recreation')
    project = os.environ['CHRONICLE_OPS_PROJECT']
    original = interrupted_replacement(project, 'postgres', containers)
    if repair:
        require(verify_container(original, config, restore_id=expected) in ('created', 'exited')
                and volume_identity(config) == expected,
                'PostgreSQL changed during interrupted recreation')
        interrupted_replacement(project, 'postgres', containers, remove_for=original)
        require(postgres_container(stopped=True) == original, 'PostgreSQL changed during interrupted recreation')
    return original


def restore_preflight(state, *, expected=None, replace=False, abandon=False, keyring_sha256=None):
    """Resolve storage without starting services or publishing any identity before writer shutdown."""
    require_installed_storage(state)
    config = config_json()
    marker = recorded(state)
    pending = restore_reservation(state)
    first = marker == FRESH or (marker or '').startswith('starting-')
    if marker == FRESH:
        check_default_keyring(state, config, os.environ['CHRONICLE_OPS_PROJECT'], fresh=True)
    if abandon:
        require_abandonment(marker, pending, replace, expected)
    elif expected is not None:
        require(not replace and not pending and re.fullmatch(SYSTEM_ID, expected),
                f'Invalid recovery target. {HINT}')
    elif pending or (first and marker != FRESH):
        require(first or replace, 'Retry the reviewed restore with --replace-database')
        require(keyring_sha256 is None, 'An interrupted fresh restore uses its reserved keyring')
        actual = first_start(state, config, pending or marker, 'preflight', restoring=True)
        container = postgres_container()
        if container:
            require(actual and live_identity(container, config) == actual, f'Restore target changed. {HINT}')
            proof = re.fullmatch(RESTORE_RESERVATION, pending or '')
            if proof and proof[6]:
                verify_provider(container, actual, proof[6])
        return actual, True
    elif not replace:
        require(marker, f'Missing PostgreSQL identity. {HINT}')
        expected = None if first else marker

    actual = volume_identity(config, fresh=expected is None)
    require((replace and not abandon) or expected == actual, f'Restore target changed. {HINT}')
    require(keyring_sha256 is None or (replace and actual), 'Only a populated replacement accepts a keyring digest')
    if actual is None:
        empty_keyring(config, fresh=True)
    elif replace:
        paired_keyring(config, keyring_sha256)
    container = postgres_container()
    if container:
        require(actual and live_identity(container, config) == actual, f'Restore target changed. {HINT}')
        if replace:
            verify_provider(container, actual, keyring_sha256 or 'plain')
    else:
        container = stopped_restore_container(config, actual)
        if container:
            status = verify_container(container, config, restore_id=actual)
            require(status == 'created' or (actual and status == 'exited'), f'Unsafe restore container. {HINT}')
    return actual, actual is None


def restore_target(expected=None, *, state=None, fresh=False, replace=False, abandon=False, keyring_sha256=None, verified=None,
                   timeout=DEFAULT_STARTUP_TIMEOUT_SECONDS):
    """A known target must already be on disk. Only an explicit fresh restore may run initdb."""
    if state is not None:
        require_installed_storage(state)
    config = config_json()
    initializing = None
    reservation = None
    marker = recorded(state) if state is not None else None
    pending = restore_reservation(state) if state is not None else None
    first = marker == FRESH or (marker or '').startswith('starting-')
    require(not replace or state is not None, 'Replacement requires a reviewed restore')
    require(keyring_sha256 is None or (replace and expected and not fresh),
            'Only a populated replacement accepts a keyring digest')
    if abandon:
        require_abandonment(marker, pending, replace, expected)
        require(fresh, 'Abandoning a reservation requires empty storage')
        # Reserve the replacement atomically only after both volumes pass the empty check.
        pending = FRESH
    if state is not None:
        require(not pending or fresh, 'Restore reservation requires a fresh restore retry')
        require(not first or fresh or replace, f'First restore requires explicit initialization. {HINT}')
        if not replace and not first:
            require(marker and re.fullmatch(SYSTEM_ID, marker) and expected in (None, marker),
                    f'Missing or changed PostgreSQL restore target. {HINT}')
            require(not fresh, f'Restore target changed. {HINT}')
            expected = marker
    if expected is not None:
        require(re.fullmatch(SYSTEM_ID, expected) and volume_identity(config) == expected,
                f'Restore target changed. {HINT}')
        if replace and not fresh:
            paired_keyring(config, keyring_sha256)
    if fresh and state is not None and (first or replace):
        pending = pending or (marker if first else FRESH)
        initializing = first_start(state, config, pending, 'check', restoring=True)
        if not abandon:
            pending = restore_reservation(state) or pending
    elif fresh and state is None:
        # A major upgrade must create both volumes, never reuse an existing keyring.
        probe_image(config)
        names = {volume_name(config), verify_keyring(config)}
        require(names.isdisjoint(docker_volumes()), 'New PostgreSQL major needs two new database volumes')
        initializing = 'major'
    elif expected is None:
        raise ValueError(f'Missing PostgreSQL restore target. {HINT}')
    origin = None
    container = postgres_container()
    stopped = not container
    require(not container or initializing in (None, 'resume'), 'Unexpected running PostgreSQL restore target')
    if stopped:
        for service in ('secrets-init', 'config-guard', 'cert-init'):
            if service in config['services']:
                compose('run', '--rm', '--no-deps', service, check=True, timeout=300)
        container = stopped_restore_container(config, expected, repair=True)
        if not container:
            compose('create', '--no-recreate', 'postgres', check=True, timeout=300)
            container = postgres_container(stopped=True)
        if initializing == 'initialize':
            require(first_start(state, config, pending, 'reserve', restoring=True) == container,
                    'Restore container changed')
            pending = restore_reservation(state)
        if initializing == 'major':
            require(verify_container(container, config) == 'created' and
                    volume_identity(config, allow_empty=True) is None and
                    volume_identity(config, allow_empty=True, target=KEYRING) is None,
                    'New PostgreSQL major needs empty database volumes')
            origin = container
        elif not initializing:
            verify_container(container, config, restore_id=expected)
            require(volume_identity(config) == expected, f'Restore target changed. {HINT}')
            if replace:
                paired_keyring(config, keyring_sha256)
    if initializing in ('initialize', 'resume'):
        require(first_start(state, config, pending, 'prepared', restoring=True) == container,
                'Restore container changed')
        reservation = re.fullmatch(RESTORE_RESERVATION, restore_reservation(state) or '')
        if not reservation or reservation[1] != container:
            raise ValueError('Restore reservation changed')
        require(expected is None or reservation[5] == expected, f'Restore target changed. {HINT}')
        origin, expected = reservation[4] or container, reservation[5]
    if stopped:
        start_pinned(container, timeout)
    require(container and postgres_container() == container, f'PostgreSQL restore container changed. {HINT}')
    actual = live_identity(container, config, origin=origin, initial=bool(reservation and not reservation[6]))
    require(expected is None or actual == expected, f'Restore target changed. {HINT}')
    if reservation and reservation[6]:
        paired_keyring(config, reservation[6], container=container, target=actual)
    elif replace and not fresh:
        paired_keyring(config, keyring_sha256, container=container, target=actual)
    if reservation and expected is None:
        store_identity(state, f'{reservation[0]} {container[:12]} {actual}', restoring=True)
    if verified:
        verified(container)
    return actual


def uninstall_volumes(state, project):
    from .receipts import write_json
    from .reconcile import STOP_MARKER
    from .upgrade import owned_volume

    def daemon_id():
        identifier = run(['docker', 'info', '--format', '{{.ID}}'], capture=True, check=True, timeout=15).stdout.strip()
        require(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9:_.-]*', identifier), 'Cannot identify the Docker daemon')
        return identifier

    require(project and project == os.environ['CHRONICLE_OPS_PROJECT'], 'Confirm the exact project name')
    require((Path(state) / STOP_MARKER).is_file() and not (Path(state) / 'reconcile.sh').exists(),
            'Run ./chronicle down and ./chronicle reconcile uninstall first')
    daemon = daemon_id()
    wrong_daemon = 'Cannot verify the original Docker daemon. Check the Docker context and preserve the uninstall journal.'
    config = config_json()
    require(not compose('ps', '--all', '-q', capture=True, check=True, timeout=15).stdout.strip(),
            'Remove the project containers with ./chronicle down first')
    path = Path(state) / UNINSTALL
    raw = read_identity(path, limit=65536)
    data = volume_name(config)
    protected = check_default_keyring(state, config, project)
    # Retain the moved binding too. Even an interrupted uninstall must still be able to
    # check both disk bindings before deleting the final PostgreSQL volume.
    selected = {spec['name']: key for key, spec in config['volumes'].items()
                if not spec.get('external') and spec['name'] != protected}
    require(default_keyring(project) not in selected, 'Uninstall cannot remove the protected PostgreSQL key store')
    existing = set(docker_volumes())
    names = selected.keys() & existing
    if raw is None:
        require(not check(state, config), 'PostgreSQL has not been initialized')
        require(data in names, 'PostgreSQL storage must belong to this project')
        journal = {'daemon_id': daemon, 'project': project, 'identifier': recorded(state), 'data': data, 'volumes': selected,
                   'pending': sorted(names - {data}) + [data]}
    else:
        journal = json.loads(raw)
        require(isinstance(journal, dict) and journal.get('daemon_id') == daemon, wrong_daemon)
        pending = journal.get('pending')
        changed = 'Uninstall target changed. Preserve any remaining volumes for review.'
        require(journal.get('project') == project and
                journal.get('identifier') == recorded(state) and journal.get('data') == data and
                journal.get('volumes') == selected and isinstance(pending, list) and
                all(isinstance(name, str) and name in selected for name in pending), changed)
        expected = set(pending)
        require(not pending or pending == sorted(expected - {data}) + [data], changed)
        # Only the first pending removal can have completed before its journal update.
        require(names == expected or names == set(pending[1:]), changed)
        require(not names or (data in names and volume_identity(config) == journal['identifier']),
                'Uninstall cannot verify the remaining database volumes')
    # Validate the entire remainder before any removal.
    for name in names:
        require(owned_volume(name, project, selected[name]), f'Unverified volume ownership for {selected[name]}')
    if raw is None:
        write_json(path, journal)
    while journal['pending']:
        require(daemon_id() == daemon, wrong_daemon)
        name = journal['pending'][0]
        if name in names:
            run(['docker', 'volume', 'rm', name], check=True, timeout=30)
        journal['pending'].pop(0)
        write_json(path, journal)


def require_existing(state):
    config = config_json()
    require(not check(state, config), 'PostgreSQL has not been initialized')
    if postgres_container():
        running_cluster(state, config)


def before_start(directory, project, names):
    from .envfile import read_env, value
    from .upgrade import compose_release
    state = directory / value(read_env(directory / '.env'), 'CHRONICLE_STATE_DIR', '.')
    config = compose_release(directory, project, names, 'config', '--format', 'json',
                             capture=True, check=True)
    config = json.loads(config.stdout)
    require(not check(state, config, directory=directory), f'PostgreSQL has not been initialized. {HINT}')

    def dc(*args, **kwargs):
        return compose_release(directory, project, names, *args, **kwargs)

    pinned = None

    def verify_started(*, prepared=False):
        nonlocal pinned
        container = dc('ps', *(['--all'] if prepared else []), '-q', 'postgres',
                       capture=True, check=True, timeout=15).stdout.strip()
        if prepared:
            require(container, 'PostgreSQL container was not created')
            verify_container(container, config, directory=directory, dc=dc, project=project)
            require(not check(state, config, directory=directory), f'PostgreSQL changed before startup. {HINT}')
            pinned = container
            return pinned
        require(container and container == pinned and live_identity(container, config, directory=directory) == recorded(state),
                f'PostgreSQL changed during startup. {HINT}')
    return verify_started


def config_json():
    return json.loads(compose('config', '--format', 'json', capture=True, check=True, timeout=30).stdout)


def verify_recovery(state, journal, directory, project, names, *, reverting=False):
    from .upgrade import compose_release
    require_no_restore(state)
    marker = recorded(state)
    expected = journal.get('previous_database_id') or marker
    require(marker and (expected == marker or
            (reverting and journal.get('fresh_database') and marker == journal.get('candidate_database_id'))),
            f'PostgreSQL cluster changed during recovery. {HINT}')
    config = compose_release(directory, project, names, 'config', '--format', 'json',
                             capture=True, check=True)
    actual = volume_identity(json.loads(config.stdout), directory=directory)
    require(actual == expected, f'PostgreSQL cluster changed during recovery. {HINT}')
    if reverting and journal.get('fresh_database'):
        # A failed major upgrade may have enrolled its newly restored cluster.
        store_identity(state, actual)


def reservation_config(config, dc=None):
    rendered = (dc or compose)('config', '--hash', 'postgres', capture=True, check=True, timeout=30).stdout.split()
    require(len(rendered) == 2 and rendered[0] == 'postgres' and re.fullmatch('[0-9a-f]{64}', rendered[1]),
            'Could not verify the first PostgreSQL configuration')
    return rendered[1], volume_name(config)


def previous_buffers_match(config, previous, old_hash, restore_id):
    """Reproduce an exited server's Compose hash by reverting only its shared_buffers value."""
    current = config['services']['postgres'].get('command', [])
    state = os.environ.get('CHRONICLE_OPS_STATE')
    if not state or recorded(state) != restore_id or not isinstance(previous, list) or len(previous) != len(current):
        return False
    changes = [i for i, value in enumerate(current) if previous[i] != value]
    if len(changes) != 1:
        return False
    index = changes[0]
    setting = r'shared_buffers=([1-9][0-9]*(?:kB|MB|GB|TB)?)'
    if (not index or current[index - 1] != '-c' or not re.fullmatch(setting, current[index])
            or not isinstance(previous[index], str)):
        return False
    old = re.fullmatch(setting, previous[index])
    if not old:
        return False
    verify_keyring(config)
    env = {**os.environ, 'POSTGRES_SHARED_BUFFERS': old[1]}

    def prior(*args, **kwargs):
        return compose(*args, env=env, **kwargs)

    return reservation_config(config, prior)[0] == old_hash and volume_identity(config) == restore_id


def verify_container(container, config, *, directory=None, dc=None, binding=None, project=None, restore_id=None):
    from .services import CONFIG_HASH_LABEL
    require(re.fullmatch('[0-9a-f]{64}', container), 'Missing full PostgreSQL container ID')
    verify_mount(container, config, directory)
    binding = binding or reservation_config(config, dc)
    image = image_info(probe_image(config, directory))
    # Do not capture the rest of the container environment in the inspection.
    template = ('{{$pg := ""}}{{range .Config.Env}}{{if eq (index (split . "=") 0) "PGDATA"}}'
                '{{$pg = print $pg .}}{{end}}{{end}}'
                '{"pgdata":{{json $pg}},"hostname":{{json .Config.Hostname}},"status":{{json .State.Status}},'
                '"image_id":{{json .Image}},"entrypoint":{{json .Config.Entrypoint}},'
                '"image":{{json .Config.Image}},"command":{{json .Config.Cmd}},"labels":{{json .Config.Labels}}}')
    actual = json.loads(run(['docker', 'inspect', '--format', template, container],
                            capture=True, check=True, timeout=15).stdout)
    labels = actual['labels'] or {}
    service = config['services']['postgres']
    current_hash = labels[CONFIG_HASH_LABEL] == binding[0]
    # Compose 2.17 omits name from config JSON. Check the exact project passed with -p.
    project = project if project is not None else os.environ['CHRONICLE_OPS_PROJECT']
    require(project and labels['com.docker.compose.project'] == project and
            labels['com.docker.compose.service'] == 'postgres' and
            labels.get('com.docker.compose.oneoff', 'false').lower() == 'false' and
            same_path(labels['com.docker.compose.project.working_dir'], directory or Path.cwd()) and
            actual['image_id'] == image['id'] and actual['entrypoint'] == (service.get('entrypoint') or image['entrypoint']) and
            actual['image'] == service['image'] and
            actual['hostname'] == container[:12] and actual['pgdata'] == 'PGDATA=/data/db' and
            actual['status'] in ('created', 'running', 'exited') and
            ((current_hash and actual['command'] == service.get('command', ['postgres'])) or
             (not current_hash and restore_id and actual['status'] == 'exited'
              and previous_buffers_match(config, actual['command'], labels[CONFIG_HASH_LABEL], restore_id))),
            f'PostgreSQL container does not match this installation. {HINT}')
    return actual['status']


def start_pinned(container, timeout):
    """Start exactly the inspected container and wait for its own health check."""
    require(re.fullmatch('[0-9a-f]{64}', container), 'Missing verified PostgreSQL container ID')
    deadline = time.monotonic() + int(startup_timeout(str(timeout), 'START_WAIT_TIMEOUT_SECONDS'))

    def remaining():
        left = deadline - time.monotonic()
        require(left > 0, 'PostgreSQL did not become healthy before the startup timeout')
        return left

    template = '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}'
    started = False
    while True:
        state = run(['docker', 'inspect', '--format', template, container],
                    capture=True, check=True, timeout=min(15, remaining())).stdout.split()
        if state == ['running', 'healthy']:
            return
        if not started and state and state[0] in ('created', 'exited'):
            run(['docker', 'start', container], capture=True, check=True, timeout=min(60, remaining()))
        else:
            require(state == ['running', 'starting'], 'PostgreSQL exited or is unhealthy')
            time.sleep(min(1, remaining()))
        started = True


def first_start(state, config, expected, action, *, restoring=False):
    check_default_keyring(state, config, os.environ['CHRONICLE_OPS_PROJECT'], fresh=True)
    if expected == FRESH and action == 'check':
        require(volume_identity(config, fresh=True) is None, f'Wrong PostgreSQL cluster. {HINT}')
        empty_keyring(config, fresh=True)
        return 'initialize'
    container = postgres_container(stopped=True)
    binding = reservation_config(config)
    origin = proof = digest = None
    replacing = False

    def storage(*, allow_empty):
        initialized = restoring and proof and digest and restore_reservation(state) == expected
        actual = volume_identity(config, allow_empty=allow_empty and not proof, origin=origin, initial=not initialized)
        require(not proof or proof == actual, f'Recovered PostgreSQL cluster changed. {HINT}')
        # Only a verified restore retry may already have run db-init against this cluster.
        if initialized:
            paired_keyring(config, digest)
        elif not actual:
            empty_keyring(config)
        return actual

    if expected != FRESH:
        reservation = re.fullmatch(RESTORE_RESERVATION, expected)
        if not reservation:
            raise ValueError(f'Invalid PostgreSQL reservation. {HINT}')
        reserved, config_hash, volume, origin, proof, digest = reservation.groups()
        origin = origin or reserved[:12]
        if not container or action == 'reserve':
            # A missing container alone says nothing about whether it wrote a database.
            require(action in ('reserve', 'check', 'preflight') and binding == (config_hash, volume) and not run(
                ['docker', 'ps', '-aq', '--no-trunc', '--filter', 'id=' + reserved],
                capture=True, check=True, timeout=15).stdout.strip(),
                f'Cannot verify the interrupted PostgreSQL reservation. {HINT}')
            replacing = True
            if action in ('check', 'preflight'):
                actual = storage(allow_empty=True)
                if action == 'preflight':
                    return actual
                if actual and not proof:
                    # A new container may create an empty volume before reserve runs. Pin the ID now.
                    store_identity(state, f'{expected} {origin} {actual}', restoring=restoring)
                return 'initialize'
        else:
            require(container == reserved and (not config_hash or binding == (config_hash, volume)),
                    f'Interrupted first startup has a different container or configuration. {HINT}')
    status = verify_container(container, config, binding=binding)
    require(action != 'reserve' or status == 'created', 'First PostgreSQL container has already started')
    actual = storage(allow_empty=status == 'created')
    if status == 'created' and not (replacing or proof):
        require(actual is None, f'Wrong PostgreSQL cluster. {HINT}')
    if action == 'preflight':
        return actual
    if action == 'reserve' or (actual and not proof) or (restoring and action == 'prepared'):
        # A recreated container did not run initdb. Keep the original hostname and the ID it proved.
        recovered = f' {origin} {actual}' if actual else ''
        if digest:
            recovered += ' keyring-' + digest
        store_identity(state, 'starting-' + container + ' ' + ' '.join(binding) + recovered, restoring=restoring)
    return 'resume' if action == 'check' else container


def command(state, action):
    require_no_restore(state)
    if action == 'setup':
        setup(state)
        return
    try:
        if action == 'setup-keyring':
            setup_keyring(state, os.environ['CHRONICLE_OPS_PROJECT'])
            return
        config = config_json()
        expected = recorded(state)
        require(expected, f'Missing PostgreSQL identity. {HINT}')
        pending = expected == FRESH or expected.startswith('starting-')
        if pending:
            require(os.environ.get('CHRONICLE_RECONCILE_RUN') != 'true' and
                    (action in ('check', 'reserve', 'initialize') or
                     (expected != FRESH and action in ('prepared', 'start-pinned'))),
                    'Only an explicit up may initialize PostgreSQL')
        if action == 'initialize':
            require(pending and expected.split()[0] == 'starting-' + postgres_container(),
                    'PostgreSQL initialization does not match the reserved container')
            running_cluster(state, config)
        elif action in ('disk', 'prepared', 'start-pinned'):
            container = postgres_container(stopped=True)
            require(container and os.environ.get(PINNED_CONTAINER, container) == container,
                    f'PostgreSQL container missing or changed. {HINT}')
            if pending:
                require(first_start(state, config, expected, 'prepared') == container,
                        'PostgreSQL reservation changed')
            elif action == 'disk' and postgres_container() == container:
                verify_mount(container, config)
                check(state, config)
            elif verify_container(container, config) == 'running' and action != 'disk':
                running_cluster(state, config)
            else:
                check(state, config)
            if action == 'start-pinned':
                require(os.environ.get(PINNED_CONTAINER) == container, 'Missing verified PostgreSQL container ID')
                start_pinned(container, os.environ.get('START_WAIT_TIMEOUT_SECONDS') or DEFAULT_STARTUP_TIMEOUT_SECONDS)
            else:
                print(expected if action == 'disk' else container)
        elif pending:
            result = first_start(state, config, expected, action)
            if action == 'check':
                print(result)
        elif action == 'reserve':
            raise ValueError('PostgreSQL is already initialized')
        elif action == 'check':
            # After interrupted recreation, reselect the container and reprove its identity on every attempt.
            for attempt in range(31):
                try:
                    running_cluster(state, config, allow_stopped=True)
                    break
                except PostgresNotReady:
                    if attempt == 30:
                        raise ValueError('PostgreSQL is still unavailable. Check its logs and retry ./chronicle up.') from None
                    time.sleep(1)
        elif action in ('backup', 'keyring') or postgres_container():
            if action == 'keyring':
                verify_keyring(config)
            running_cluster(state, config)
        else:
            check(state, config)
    except subprocess.TimeoutExpired as error:
        from .startup import active_startup
        if active_startup.get():
            raise
        raise ValueError(f'PostgreSQL verification timed out after {error.timeout:g}s') from None
    except (KeyError, subprocess.SubprocessError) as error:
        raise ValueError(f'Could not verify the PostgreSQL volume. {HINT}') from error

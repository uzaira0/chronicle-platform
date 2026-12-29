"""Linux storage inventory, destination probes, first setup and verified moves."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile
from typing import TypedDict

from .common import (GIB, LOCK_FD_ENV, acquire_operation_lock, compose_project, database_volume_path, note,
                     release_operation_lock, require, run, spawn, warn)
from .envfile import parse_env_text, read_env, set_env_values, value
from .host_memory import memory_bytes
from .receipts import sync_directory, write_text
from .release import free_disk_floor
from .text import translated
from .ui import ask, table

OVERLAY = 'overlays/storage.yml'
REMOTE = {'iscsi', 'fc', 'nvme-tcp', 'nvme-fc', 'nvme-rdma', 'tcp', 'rdma'}
MOUNT_WIDE_OWNERSHIP = {'exfat', 'vfat'}
POSTGRES_UID = 26


def command(*args, timeout=10):
    try:
        result = run(list(args), capture=True, stderr=subprocess.PIPE, timeout=timeout, env=dict(os.environ, LC_ALL='C'))
    except subprocess.TimeoutExpired:
        raise ValueError(f'{args[0]} timed out') from None
    # Disk tools can include credentials in their diagnostics and mount options.
    require(not result.returncode, f'{args[0]} failed (exit {result.returncode})')
    return result.stdout.strip()


def root_command(*args, timeout=10):
    if os.geteuid() == 0:
        return command(*args, timeout=timeout)
    try:
        return command('sudo', '-n', *args, timeout=timeout)
    except (OSError, ValueError) as error:
        raise ValueError(f'Cannot run {args[0]} as administrator. Check sudo access and run sudo -v.') from error


def check_mount(path, actual, expected):
    listed = [Path(p) for p in expected if Path(path).is_relative_to(p)]
    if listed:
        mount = max(listed, key=lambda p: len(p.parts))
        require(Path(actual).is_relative_to(mount), f'L2/P6: mount {mount} is missing. Check findmnt -T {path}')


def fstab():
    try:
        lines = Path('/etc/fstab').read_text().splitlines()
    except FileNotFoundError:
        return
    for line in lines:
        fields = line.split()
        if len(fields) >= 2 and not fields[0].startswith('#') and fields[1].startswith('/'):
            yield re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), fields[1])


def mounts(*args):
    # VFS-OPTIONS excludes share passwords and credential-file options.
    raw = command('findmnt', '--json', '--list', '--nofsroot', '-o', 'TARGET,FSTYPE,SOURCE,UUID,VFS-OPTIONS', *args)
    return json.loads(raw)['filesystems']


def mounted(path, *, writable=True):
    rows = mounts('-T', str(path))
    require(len(rows) == 1, f'L2/P6: cannot identify mount for {path}')
    mount = rows[0]
    check_mount(path, mount['target'], fstab())
    if writable:
        require('ro' not in mount['vfs-options'].split(','), f'L2/P6: read-only mount at {path}')
    if mount['fstype'] == 'zfs' and not mount.get('uuid'):
        # ZFS exposes a persistent dataset GUID instead of a block filesystem UUID.
        guid = command('zfs', 'get', '-H', '-o', 'value', 'guid', '--', mount['source'])
        require(guid.isdigit(), 'L2: no ZFS dataset GUID')
        mount['uuid'] = 'zfs-' + guid
    return mount


class DiskInfo(TypedDict):
    disks: set[str]
    encrypted: bool
    local: bool
    removable: bool
    usb: bool
    lvm: set[str]


def disk_info(devices):
    info = DiskInfo(disks=set(), encrypted=True, local=bool(devices), removable=False, usb=False, lvm=set())

    def visit(node, protected=False):
        name, kind = node['name'], node['type']
        transport = node.get('tran') or ''
        if name.startswith(('nbd', 'rbd', 'drbd', 'loop')) or transport in REMOTE:
            info['local'] = False
        if kind == 'lvm':
            info['lvm'].add(name)
        if kind == 'disk':
            info['disks'].add(name)
            info['usb'] |= transport == 'usb'
            info['removable'] |= transport == 'usb' or any(node.get(k) in (True, '1') for k in ('rm', 'hotplug'))
            info['encrypted'] &= protected
        if node.get('children'):
            for parent in node['children']:
                visit(parent, protected or kind == 'crypt')
        elif kind != 'disk':
            info['local'] = False
            info['encrypted'] = False

    for device in devices:
        visit(device)
    info['encrypted'] &= bool(info['disks'])
    return info


def devices(mount):
    fs, source = mount['fstype'], mount['source']
    if fs == 'btrfs':
        details = command('btrfs', 'filesystem', 'show', mount['target'])
        paths = re.findall(r'^\s*devid\s+\d+\b.*?\bpath[ \t]+(/dev/\S+)[ \t]*$', details, re.M)
        count = re.search(r'Total devices\s+(\d+)', details)
        require(count and int(count[1]) == len(paths) == len(set(paths)) and paths, 'L1: cannot identify every Btrfs device')
    elif fs == 'zfs':
        details = command('zpool', 'list', '-v', '-H', '-P', '--', source.split('/')[0])
        paths = re.findall(r'^\s*(/dev/\S+)', details, re.M)
        require(paths and not re.search(r'^\s*/(?!dev/)', details, re.M), 'L1: cannot verify ZFS pool devices')
    elif source and source.startswith('/dev/'):
        paths = [source]
    else:
        return disk_info([])
    nodes = []
    for path in paths:
        raw = command('lsblk', '-s', '--json', '--tree', '-o', 'NAME,TYPE,TRAN,RM,HOTPLUG', '--', path)
        roots = json.loads(raw)['blockdevices']
        require(roots, 'L1: no physical disk found')
        nodes.extend(roots)
    return disk_info(nodes)


def database_devices(mount):
    # A mount-wide uid and permission mask can mimic the probe without per-file ownership.
    require(mount['fstype'] not in MOUNT_WIDE_OWNERSHIP,
            translated('L1: exFAT and VFAT are for backups only. Choose a local database filesystem with per-file ownership.',
                       'L1: exFAT y VFAT solo sirven para copias. Elige un sistema de archivos local con propietario por archivo.'))
    # Pool membership can change while the filesystem UUID stays the same.
    info = devices(mount)
    require(info['local'], 'L1: choose a local disk for the database. Check lsblk -s')
    require(mount.get('uuid'), 'L2: database disk UUID is unavailable')
    return info


def available(path):
    stats = os.statvfs(path)
    return stats.f_bavail * stats.f_frsize


def check_space(free, needed, lvm):
    require(free >= needed, f'L4/P5: need {needed} bytes available, found {free}')
    if not lvm:
        return
    raw = root_command('lvs', '-a', '--reportformat', 'json', '--units', 'b', '--nosuffix',
                       '-o', 'vg_name,lv_name,lv_dm_path,pool_lv,lv_size,data_percent,metadata_percent')
    rows: list[dict[str, str]] = json.loads(raw)['report'][0]['lv']
    paths = {row['lv_dm_path']: row for row in rows}
    devices = {'/dev/mapper/' + name for name in lvm}
    unknown = devices.difference(paths)
    for path in devices.intersection(paths):
        name = Path(path).name
        lv = paths[path]
        if lv['pool_lv']:
            pool = next((row for row in rows if row['vg_name'] == lv['vg_name'] and
                         row['lv_name'] == lv['pool_lv']), {})
            require(pool and pool['data_percent'] and pool['metadata_percent'],
                    f'L4/P5: cannot measure thin pool for {name}')
            require(float(pool['metadata_percent']) < 100 and
                    float(pool['lv_size']) * (100 - float(pool['data_percent'])) / 100 >= needed,
                    f'L4/P5: insufficient thin pool space for {name}')
            # lsblk includes the internal thin-pool target that lvs omits.
            unknown.discard(pool['lv_dm_path'] + '-tpool')
    if unknown:
        raise ValueError(f'L4/P5: lvs could not identify {Path(min(unknown)).name}')


def prepare_btrfs(path):
    require(not path.is_symlink() and not any(path.iterdir()), 'Btrfs needs an empty database directory')
    command('chattr', '+C', str(path))
    flags = command('lsattr', '-d', str(path)).split()
    require(flags and 'C' in flags[0], f'Could not confirm Btrfs +C on {path}')


def write_probe(parent, database, restic=False, *, btrfs=False):
    with tempfile.TemporaryDirectory(dir=parent, prefix='.chronicle-probe-') as folder:
        root = Path(folder)
        if database and btrfs:
            prepare_btrfs(root)
        first, final = root / 'new', root / 'old'
        data = os.urandom(1 << 20)
        final.write_bytes(b'old')
        with first.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        first.replace(final)
        sync_directory(root)
        require(final.read_bytes() == data, 'P3: durable write verification failed')
        if restic and not database:
            with final.open('rb+') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        root.chmod(0o700)
        final.chmod(0o600)
        require(root.stat().st_mode & 0o7777 == 0o700 and final.stat().st_mode & 0o7777 == 0o600,
                'P2: the directory must keep private permissions')
        if database:
            root_command('chown', '-h', '26:26', str(final))
            status = final.stat()
            require(status.st_uid == status.st_gid == POSTGRES_UID, 'P1: PostgreSQL ownership failed')
        else:
            # The installed rotation script still uses hard links for its daily and weekly sets.
            try:
                os.link(final, root / 'weekly')
            except OSError as error:
                raise ValueError('P4: backup hard links failed') from error
            require(final.samefile(root / 'weekly'), 'P4: backup hard links failed')


def warnings_for(mount, path, info, database):
    if database:
        fs = mount['fstype']
        if fs == 'btrfs':
            yield translated('Btrfs +C disables file data checksums. Snapshots can retain space after deletion.',
                             'Btrfs +C desactiva las sumas de comprobación de archivos. Las instantáneas pueden retener espacio tras borrar datos.')
            for config in Path('/etc/snapper/configs').glob('*'):
                match = re.search(r"""^\s*SUBVOLUME\s*=\s*["']?(/[^"'\n]*)""", config.read_text(), re.M)
                if match and path.is_relative_to(match[1].strip()):
                    yield translated('Snapper covers the database directory. Check snapshot retention.',
                                     'Snapper incluye la carpeta de la base de datos. Revisa cuánto tiempo conserva las instantáneas.')
                    break
        elif fs not in ('xfs', 'ext4'):
            yield translated('Database performance has not been measured on %s.',
                             'No se ha medido el rendimiento de la base de datos en %s.') % fs
        if info['removable']:
            yield translated('Removing this disk will interrupt the database.',
                             'Desconectar este disco interrumpirá el servicio de la base de datos.')
        if not info['encrypted']:
            yield translated('Disk encryption could not be confirmed. Check encryption before startup.',
                             'No se pudo confirmar el cifrado del disco. Revísalo antes de iniciar el servidor.')


def folder_path(raw):
    path = Path(raw)
    require(path.is_absolute() and path.resolve(strict=True) == path and path.is_dir()
            and all(c.isprintable() and c not in ':,$' for c in raw),
            'Use an absolute directory path without symlinks, commas, colons or dollar signs')
    return path


def destination(base, database):
    return base / 'chronicle' / ('postgres' if database else 'backups')


def create_parent(parent):
    if parent.exists():
        require(not parent.is_symlink() and parent.is_dir(), f'Check directory {parent}')
        return False
    try:
        parent.mkdir(mode=0o700)
    except PermissionError:
        # A newly mounted local disk normally belongs to root. Never change an existing folder.
        root_command('mkdir', '-m', '0700', '--', str(parent))
        root_command('chown', '-h', f'{os.geteuid()}:{os.getegid()}', str(parent))
    return True


def check_destination_space(base, database, settings, needed, lvm):
    floor = int(free_disk_floor(settings)) * GIB
    if database:
        # The copy already includes pg_wal. Reserve space for WAL growth after startup.
        wal = value(settings, 'POSTGRES_MAX_WAL_SIZE') or '2GB'
        needed += int(wal) * 1024 ** 2 if wal.isdigit() else memory_bytes(wal)
    check_space(available(base), max(needed, floor), lvm)


def probe(base, database, settings, needed=0):
    path = destination(base, database)
    mount = mounted(base)
    check_mount(path, mount['target'], fstab())
    info = database_devices(mount) if database else devices(mount)
    if database:
        require(not os.path.lexists(path.parent / '.postgres-guard'), 'Existing PostgreSQL guard at destination')
    check_destination_space(base, database, settings, needed, info['lvm'])
    parent = path.parent
    created = False
    try:
        created = create_parent(parent)
        require(not parent.is_symlink() and parent.is_dir() and not os.path.lexists(path),
                f'Choose a new directory without an existing {path} or linked parent')
        require(mounted(parent) == mount, f'L2/P6: unexpected nested mount at {parent}')
        write_probe(parent, database, value(settings, 'CHRONICLE_BACKUP_ENGINE') == 'restic',
                    btrfs=mount['fstype'] == 'btrfs')
    finally:
        if created:
            try:
                parent.rmdir()
            except PermissionError:
                root_command('rmdir', '--', str(parent))
    for message in warnings_for(mount, path, info, database):
        warn(message)
    return mount, info


def backup_identity(mount):
    # Some shares have no UUID. Keep the source out of settings and diagnostics.
    identity = mount.get('uuid') or (mount['fstype'] + ':' + mount['source'])
    return hashlib.sha256(identity.encode()).hexdigest()


def check_database(settings, *, writable=True):
    path = value(settings, 'CHRONICLE_DATA_DIR')
    uuid = value(settings, 'CHRONICLE_DATA_FS_UUID')
    overlay = OVERLAY in value(settings, 'COMPOSE_FILE').split(':')
    guard = value(settings, 'CHRONICLE_DATA_GUARD')
    generation = value(settings, 'CHRONICLE_STORAGE_GENERATION')
    keyring = value(settings, 'CHRONICLE_KEYRING_DIR')
    moved = 'overlays/storage-move.yml' in value(settings, 'COMPOSE_FILE').split(':')
    if generation or keyring or moved:
        require(moved and path and re.fullmatch('[0-9a-f]{32}', generation)
                and folder_path(keyring) == Path(path).parent / 'keyring'
                and mounted(keyring, writable=writable).get('uuid') == uuid, 'Wrong or missing moved key store')
    if not path and not uuid and not overlay and not guard:
        return
    require(path and uuid and overlay, 'Missing database path, filesystem UUID or storage overlay')
    selected = folder_path(path)
    mount = mounted(selected, writable=writable)
    require(selected.parts[-2:] == ('chronicle', 'postgres') and mount.get('uuid') == uuid,
            f'Wrong database disk. Check findmnt -T {path}')
    database_devices(mount)
    status = selected.stat()
    guard_dir = selected.parent / '.postgres-guard'
    require(not guard_dir.is_symlink() and guard_dir.is_dir() and
            guard.startswith(guard_prefix(selected)), 'Missing or changed PostgreSQL storage guard')
    require(status.st_uid == status.st_gid == POSTGRES_UID and status.st_mode & 0o7777 == 0o700,
            f'PostgreSQL needs ownership 26:26 and mode 0700 at {path}')


def check(settings, *, writable=True):
    check_database(settings, writable=writable)
    backups = value(settings, 'CHRONICLE_BACKUP_DIR')
    expected = value(settings, 'CHRONICLE_BACKUP_FS_ID')
    if backups or expected:
        require(backups and expected and Path(backups).parts[-2:] == ('chronicle', 'backups') and
                backup_identity(mounted(folder_path(backups), writable=writable)) == expected,
                f'Wrong backup disk. Check findmnt -T {backups}')


def upgrade_dump_identity(path, info):
    # doctor has a five-second disk timeout. Bind the warning to the original file
    # without rehashing a whole database every quarter hour. Restore still verifies SHA-256.
    # db-init and backup pruning reset owner and mode, changing ctime even on an unchanged copy.
    return [str(path), path.parent.stat().st_ino, info.st_ino, info.st_size, info.st_mtime_ns]


def recorded_upgrade_dump(root, name, info):
    state = os.environ.get('CHRONICLE_OPS_STATE')
    if not state or not re.fullmatch(r'pre-upgrade-[0-9]+-[0-9a-f]{32}\.sql\.gz', name):
        return False
    directory = root.stat()
    receipt = Path(state) / '.chronicle-database' / (name + '.json')
    try:
        record = receipt.lstat()
        return (stat.S_ISREG(record.st_mode) and record.st_nlink == info.st_nlink == 1
                and record.st_uid == info.st_uid == directory.st_uid == os.geteuid()
                and stat.S_IMODE(record.st_mode) == stat.S_IMODE(info.st_mode) == 0o600
                and stat.S_IMODE(directory.st_mode) == 0o700
                and json.loads(receipt.read_text()) == upgrade_dump_identity(root / name, info))
    except (OSError, ValueError):
        return False


def loose_dump(root, *, skip_repository=True):
    """The host checks adjacent files. The backup container checks inside the repository."""
    def unreadable(error):
        raise error

    found_safety_dump = False
    for folder, dirs, names, fd in os.fwalk(root, onerror=unreadable):
        if skip_repository and Path(folder) == root and 'restic' in dirs:
            dirs.remove('restic')
        for name in names:
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    continue
                if re.search(r'\.(sql|psql|dump|pgdump|backup)(\.(gz|zst|lz4|xz|bz2))?(\.partial)?$', name.lower()):
                    if skip_repository and Path(folder) == root and recorded_upgrade_dump(root, name, info):
                        found_safety_dump = True
                        continue
                    return True
                # Neither a custom archive nor the default SQL format requires an extension.
                source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            except FileNotFoundError:
                continue  # A concurrent backup may have renamed a temporary receipt.
            try:
                header = os.read(source, 512)
            finally:
                os.close(source)
            if header.startswith(b'PGDMP') or b'-- PostgreSQL database dump' in header:
                return True
    return 'safety' if found_safety_dump else False


def optional_worker(action, raw, identity, floor):
    path = folder_path(raw)
    if action == 'reachable':
        return True  # folder_path checked the directory without walking unrelated files.
    if action == 'loose-dump':
        return loose_dump(path)
    if action == 'probe':
        mount, info = probe(path, False, dict(CHRONICLE_BACKUP_ENGINE='restic', MIN_FREE_DISK_GIB=floor))
        return backup_identity(mount), sorted(info['disks'])
    mount = mounted(path, writable=action != 'inspect')
    require(identity and backup_identity(mount) == identity, 'Wrong second backup disk')
    if action == 'prepare':
        return prepare(path, False, mount)['CHRONICLE_BACKUP_DIR']
    require(action in ('inspect', 'check', 'new') and path.parts[-2:] == ('chronicle', 'backups'), 'Invalid second backup location')
    if action == 'new':
        require(not os.path.lexists(path / 'restic'), 'Second backup repository already exists')
    disks = sorted(devices(mount)['disks'])
    if action == 'inspect':
        return disks, 'ro' in mount['vfs-options'].split(',')
    return disks


def optional(action, path, identity='', floor=''):
    # A hard NFS mount can block even stat(). Keep the caller and its operation lock independent.
    env = dict(os.environ)
    env.pop(LOCK_FD_ENV, None)
    worker = spawn([sys.executable, '-m', 'chronicle_ops.storage'], keep_terminal=True,
                   env=env, stdin=subprocess.PIPE,
                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        result, _ = worker.communicate(json.dumps([action, path, identity, floor]),
                                       timeout=5 if action in ('inspect', 'check', 'new', 'loose-dump', 'reachable') else 30)
    except BaseException as error:
        worker.kill()
        if isinstance(error, subprocess.TimeoutExpired):
            raise ValueError('The second backup disk did not respond') from None
        raise
    require(worker.returncode == 0, f'Check the second backup disk, mount and permissions at {path}')
    return json.loads(result)


def check_optional(settings, *, new=False):
    path = value(settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR')
    if path:
        return set(optional('new' if new else 'check', path, value(settings, 'CHRONICLE_OPTIONAL_BACKUP_FS_ID')))
    return set()


def startup_files(names, directory):
    # A missing bind source prevents Docker creating even the primary backup container.
    # Drop only this run's optional mount. Preserve the saved choice for the next start.
    overlay = 'overlays/restic-copy.yml'
    if overlay not in names:
        return names
    settings = read_env(Path(directory) / '.env')
    require('overlays/restic.yml' in names, 'Missing required encrypted backup configuration')
    try:
        require(value(settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR'), 'Missing second backup path')
        check_optional(settings)
    except (OSError, ValueError, subprocess.SubprocessError):
        warn(translated('The second disk is unavailable. Only the main backup will run. Check the mount and run chronicle up again.',
                        'El segundo disco no está disponible. Solo se hará la copia principal. Revisa el montaje y ejecuta chronicle up de nuevo.'))
        return [entry for entry in names if entry != overlay]
    return names


def disk_notices(database, backup, second):
    if second and second & (database['disks'] | backup['disks']):
        yield '2', translated('This copy shares a disk with the original. It adds no protection against failure of that disk.',
                              'Esta copia comparte disco con el original. No protege contra fallos de ese disco.')
    if database['disks'] & backup['disks']:
        yield '1', translated('One disk failure can destroy both the database and its backups. Keep a copy on another disk.',
                              'Si falla un disco, podrías perder la base de datos y las copias de seguridad. Guarda otra copia en un disco distinto.')
    elif not database['disks'] or not backup['disks']:
        unknown = []
        if not database['disks']:
            unknown.append(translated('the database', 'la base de datos'))
        if not backup['disks']:
            unknown.append(translated('backup location 1', 'el destino de copia 1'))
        locations = translated(' and ', ' y ').join(unknown)
        yield 'unknown', translated(
            f'Chronicle could not identify the disks used by {locations}. Physical separation could not be verified.',
            f'Chronicle no pudo identificar los discos utilizados para {locations}. '
            'No se pudo confirmar que la base de datos y las copias estén en discos distintos.')


def disk_warnings(database, backup, second=None):
    for location, message in disk_notices(database, backup, second):
        (note if location == 'unknown' else warn)(message)


def doctor_disk_rows(settings, backups):
    rows = []

    def read_only(location, english, spanish, level='fail'):
        rows.append(('backup-disk-readonly-' + location, level, translated(english, spanish), 'chronicle storage'))

    def inspect(path, location, english, spanish):
        if path:
            try:
                mount = mounted(path, writable=False)
                if 'ro' in mount['vfs-options'].split(','):
                    read_only(location, english, spanish)
                return devices(mount)
            except (OSError, ValueError, subprocess.SubprocessError):
                if backups is None:
                    raise
        return {'disks': set()}

    database = value(settings, 'CHRONICLE_DATA_DIR')
    if not database:
        try:
            database = database_volume_path(os.environ.get('CHRONICLE_OPS_PROJECT') or compose_project(settings))
        except (OSError, ValueError, subprocess.SubprocessError):
            database = None
    data = inspect(database, 'database', 'The database disk is read-only.', 'El disco de la base de datos es de solo lectura.')
    inspect(value(settings, 'CHRONICLE_KEYRING_DIR'), 'keyring', 'The keyring disk is read-only.',
            'El disco de las claves es de solo lectura.')
    if backups is None:
        return rows
    backup = inspect(backups, '1', 'Backup location 1 is read-only.', 'La ubicación de copia 1 es de solo lectura.')
    second = None
    path = value(settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR')
    if path:
        try:
            disks, readonly = optional('inspect', path, value(settings, 'CHRONICLE_OPTIONAL_BACKUP_FS_ID'))
            second = set(disks)
            if readonly:
                read_only('2', 'Backup location 2 is read-only.', 'La ubicación de copia 2 es de solo lectura.', 'warn')
        except (OSError, ValueError, subprocess.SubprocessError):
            rows.append(('backup-disk-unavailable-2', 'warn', translated(
                'Could not verify backup location 2.', 'No se pudo verificar la ubicación de copia 2.'), 'chronicle storage'))
    rows.extend(('backup-disk-' + location, 'warn', message, 'chronicle storage')
                for location, message in disk_notices(data, backup, second))
    return rows


def volume_location(project, name):
    try:
        return command('docker', 'volume', 'inspect', '--format', '{{.Mountpoint}}', project + '_' + name)
    except (OSError, ValueError):
        return name


def usage(path):
    if Path(path).is_absolute():
        try:
            count = command('du', '-sx', '-B1', '--', path, timeout=5).split()[0]
            return f'{int(count) / GIB:.2f} GiB'
        except (OSError, ValueError, IndexError):
            pass
    return translated('unavailable', 'sin datos')


def status(settings, choices=None):
    database = value(settings, 'CHRONICLE_DATA_DIR')
    backup = value(settings, 'CHRONICLE_BACKUP_DIR') or str(Path(os.environ.get('CHRONICLE_OPS_STATE', '.')).absolute() / 'backups')
    check(settings)
    docker_root = command('docker', 'info', '--format', '{{.DockerRootDir}}')
    project = compose_project(settings)
    locations = [(translated('Database', 'Base de datos'), database or volume_location(project, 'postgres_data_19')),
                 (translated('Key store', 'Almacén de claves'), value(settings, 'CHRONICLE_KEYRING_DIR') or volume_location(project, 'postgres_tde_keyring_19')),
                 (translated('Backups', 'Copias de seguridad'), backup)]
    second = value(settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR')
    if second:
        locations.append((translated('Second copy', 'Segunda copia'), second))
    table((translated('Use', 'Uso'), translated('Location', 'Ubicación'), translated('Size', 'Tamaño')),
          [(label, path, usage(path)) for label, path in locations])
    targets = mounts()
    system = devices(mounted('/'))['disks']
    rows = []
    for mount in targets:
        target, fs = mount['target'], mount['fstype']
        if target != '/' and fs in {'proc', 'sysfs', 'tmpfs', 'devtmpfs', 'devpts', 'cgroup', 'cgroup2', 'overlay',
                                    'debugfs', 'tracefs', 'autofs', 'mqueue', 'securityfs', 'squashfs', 'nsfs'}:
            continue
        try:
            blocks, size = command('stat', '-f', '-c', '%a %S', '--', target, timeout=3).split()
            free = f'{int(blocks) * int(size) / GIB:.1f} GiB'
        except (OSError, ValueError):
            free = translated('unavailable', 'sin datos')
        try:
            info = devices(mount)
            labels = sorted(info['disks'])
            if system & info['disks']:
                labels.append(translated('system disk', 'disco del sistema'))
            if info['lvm']:
                labels.append('LVM')
            if info['usb']:
                labels.append('USB')
            if info['removable']:
                labels.append(translated('removable', 'extraíble'))
            labels.append(translated('encrypted', 'cifrado') if info['encrypted']
                          else translated('encryption unverified', 'cifrado sin verificar'))
            if not info['local'] or fs in MOUNT_WIDE_OWNERSHIP:
                labels.append(translated('backups only', 'solo copias'))
            elif fs not in ('ext4', 'xfs'):
                labels.extend(warnings_for(mount, Path(target), info, True))
        except (OSError, ValueError) as error:
            labels = [str(error)]
        if choices is not None:
            number = str(len(choices) + 1)
            choices[number] = mount
            target = f'[{number}] {target}'
        rows.append((target, fs, mount['vfs-options'], free, ', '.join(labels)))
    table((translated('Mount', 'Montaje'), translated('Type', 'Tipo'), translated('Options', 'Opciones'),
           translated('Available', 'Disponible'), translated('Disks', 'Discos')), rows)
    for missing in sorted(set(fstab()) - {m['target'] for m in targets}):
        label = missing if missing.isprintable() else ascii(missing)
        message = translated('Mount listed in /etc/fstab is missing: %s',
                             'Falta un montaje de /etc/fstab: %s') % label
        if missing.isprintable() and '..' not in Path(missing).parts:
            # The entry already exists. Target only this mount, preserving the filesystem.
            target = shlex.quote(missing)
            message += (f'\nlsblk -o NAME,SIZE,FSTYPE,UUID,MOUNTPOINTS\nsudo mkdir -p -- {target}'
                        f'\nsudo mount --target {target}\nfindmnt --mountpoint {target}')
        warn(message)
    backup_path = Path(backup)
    copy_disks = None
    if second:
        try:
            copy_disks = check_optional(settings)
        except (OSError, ValueError) as error:
            warn(str(error))
    disk_warnings(devices(mounted(database or docker_root)),
                  devices(mounted(backup_path if backup_path.exists() else backup_path.parent)), copy_disks)
    if database:
        mount = mounted(database)['target']
        try:
            required = command('systemctl', 'show', 'docker.service', '-p', 'RequiresMountsFor', '--value')
        except (OSError, ValueError):
            required = ''
        if mount not in required.split():
            mount_hint(mount)
    if os.environ.get('CHRONICLE_OPS_STATE'):
        from .storage_move import report_copies
        report_copies(Path(os.environ['CHRONICLE_OPS_STATE']))


def mount_hint(mount):
    warn(translated('Ask IT to add these lines to /etc/systemd/system/docker.service.d/chronicle-data.conf',
                    'Pide al equipo técnico que añada estas líneas a /etc/systemd/system/docker.service.d/chronicle-data.conf')
         + f'\n[Unit]\nRequiresMountsFor={mount}')


def guard_prefix(path):
    fsid = command('stat', '-f', '-c', '%i', str(path))
    require(re.fullmatch('[0-9a-fA-F]+', fsid) and int(fsid, 16), 'Cannot verify filesystem identity')
    return f'{fsid}:{path.stat().st_ino}:'


def prepare(base, database, mount):
    require(folder_path(str(base)) == base and mounted(base) == mount, f'Mount changed for {base}')
    path = destination(base, database)
    check_mount(path, mount['target'], fstab())
    if database:
        database_devices(mount)
    parent = path.parent
    create_parent(parent)
    require(not parent.is_symlink() and mounted(parent) == mount, f'Mount changed for {parent}')
    path.mkdir(mode=0o700)
    require(not path.is_symlink() and mounted(path) == mount, f'Mount changed for {path}')
    if database:
        if mount['fstype'] == 'btrfs':
            prepare_btrfs(path)
        marker = parent / '.postgres-guard'
        marker.mkdir(mode=0o700)
        enforcing = Path('/sys/fs/selinux/enforce')
        if enforcing.exists() and enforcing.read_text().strip() == '1':
            for folder in (path, marker):
                root_command('semanage', 'fcontext', '-a', '-t', 'container_file_t', re.escape(str(folder)) + '(/.*)?')
                root_command('restorecon', '-RF', str(folder))
        guard = guard_prefix(path) + secrets.token_hex(16)
        write_text(marker / 'initialize', guard + '\n')
        root_command('chown', '-h', '26:26', str(path), str(marker / 'initialize'), str(marker))
        sync_directory(parent)
        return dict(CHRONICLE_DATA_DIR=str(path), CHRONICLE_DATA_FS_UUID=mount['uuid'], CHRONICLE_DATA_GUARD=guard)
    sync_directory(parent)
    return dict(CHRONICLE_BACKUP_DIR=str(path), CHRONICLE_BACKUP_FS_ID=backup_identity(mount))


def fresh_restic_supported():
    # The release manifest lists legacy Flyway migrations. PG19 installs its own storage baseline.
    compose = Path('docker-compose.yml')
    return compose.is_file() and '    name: "${COMPOSE_PROJECT_NAME}_postgres_data_19"' in compose.read_text().splitlines()


def storage_choices(settings, choices):
    """Yield each selection for review. Resuming after Back reopens just the last question."""
    engine = value(settings, 'CHRONICLE_BACKUP_ENGINE')
    supported = fresh_restic_supported()
    require(engine != 'restic' or supported,
            translated('This release cannot start encrypted backup sets on a new database.',
                       'Esta versión no admite copias cifradas en una base de datos nueva.'))
    questions = ['storage.data', 'storage.backups']
    if supported:
        engine = 'restic'
        questions.append('storage.second')
    answers: list[str] = []
    while True:
        if len(answers) == len(questions):
            folders = [answers[0], answers[1], answers[2] if supported else '']
            # Resolve the original row, never a different device that acquired the same number.
            if any(folder in choices for folder in folders):
                live = mounts()
                for index, folder in enumerate(folders):
                    if folder in choices:
                        mount = choices[folder]
                        require([row for row in live if row['target'] == mount['target']] == [mount],
                                'Storage has changed. Run chronicle storage setup again.')
                        folders[index] = mount['target']
            yield folders[0], folders[1], engine, folders[2]
            answers.pop()
            continue
        question = questions[len(answers)]
        answer = ask(question, number=len(answers) + 1)
        if answer.lower() == 'q':
            return
        if answer.lower() == 'b':
            if answers:
                answers.pop()
            continue
        if answer.isdecimal() and answer not in choices:
            continue
        answers.append(answer)


def setup(settings, state):
    from .database_identity import FRESH, recorded, require_no_restore
    require_no_restore(state)
    require(recorded(state) == FRESH, translated('Choose storage before the first database startup. Existing data stays in place.',
                                                 'Elige el almacenamiento antes del primer inicio. Se conservarán los datos actuales.'))
    require(database_volume_path(compose_project(settings)) is None, translated('A database volume already exists.',
                                                                                'Ya existe un volumen de base de datos.'))
    require(not value(settings, 'CHRONICLE_DATA_DIR') and not value(settings, 'CHRONICLE_BACKUP_DIR')
            and not value(settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR'),
            translated('Storage has already been selected. Existing folders stay in place.',
                       'Ya elegiste las ubicaciones. Se conservarán las carpetas actuales.'))
    backup_path = state / 'backups'
    require(not backup_path.is_symlink() and (not backup_path.exists() or not any(backup_path.iterdir())),
            translated('Existing backups must stay in place.',
                       'Conserva las copias existentes en su ubicación.'))
    choices: dict[str, dict] = {}
    status(settings, choices)
    try:
        for data, backups, engine, second in storage_choices(settings, choices):
            if not data and not backups and not engine:
                return
            selected = {}
            probe_settings = dict(settings, CHRONICLE_BACKUP_ENGINE=engine)
            for database, raw in ((True, data), (False, backups)):
                if raw:
                    base = folder_path(raw)
                    try:
                        mount, info = probe(base, database, probe_settings)
                    except (OSError, ValueError) as error:
                        raise ValueError(f'{base}: {error}') from None
                    selected[database] = (base, mount, info)
                    note(str(destination(base, database)))
            copy_disks = None
            if second:
                primary = destination(selected[False][0], False) if backups else backup_path
                secondary = destination(Path(second), False)
                require(not primary.is_relative_to(secondary) and not secondary.is_relative_to(primary),
                        'Use separate folders for the two backup locations')
                identity, disks = optional('probe', second, floor=free_disk_floor(settings))
                copy_disks = set(disks)
                note(str(secondary))
            disk_warnings(selected[True][2] if data else devices(mounted(command('docker', 'info', '--format', '{{.DockerRootDir}}'))),
                          selected[False][2] if backups else devices(mounted(state)), copy_disks)
            answer = ask('storage.confirm')
            if answer.lower() == 'b':
                continue
            if answer != 'yes':
                return
            break
        else:
            return
    except EOFError:
        return
    changes = {}
    if second:
        changes['CHRONICLE_OPTIONAL_BACKUP_DIR'] = optional('prepare', second, identity)
        changes['CHRONICLE_OPTIONAL_BACKUP_FS_ID'] = identity
    for database, (base, mount, info) in selected.items():
        changes.update(prepare(base, database, mount))
        if database:
            changes['COMPOSE_FILE'] = value(settings, 'COMPOSE_FILE') + ':' + OVERLAY
    if engine:
        changes['CHRONICLE_BACKUP_ENGINE'] = engine
    text = set_env_values(Path('.env').read_text(), changes, require_existing=False)
    candidate = parse_env_text(text)
    check(candidate)
    check_optional(candidate)
    write_text('.env', text)
    if data:
        mount_hint(selected[True][1]['target'])
    if engine == 'restic':
        note(translated('Run chronicle passwords setup to finish setting up encrypted backups before startup.',
                        'Ejecuta chronicle passwords setup para configurar las copias cifradas antes de iniciar el servidor.'))
    else:
        note(translated('Storage settings saved. Run chronicle check before starting the server.',
                        'Se guardaron las ubicaciones. Ejecuta chronicle check antes de iniciar el servidor.'))


def main(argv):
    if argv[:1] in (['move'], ['recover'], ['cleanup']):
        from .storage_move import dispatch
        state = Path(os.environ['CHRONICLE_OPS_STATE'])
        lock = acquire_operation_lock(state, blocking=False, storage_recovery=argv == ['recover'])
        try:
            dispatch(state, read_env('.env'), argv)
        finally:
            release_operation_lock(lock)
    elif argv == ['setup']:
        state = Path(os.environ['CHRONICLE_OPS_STATE'])
        lock = acquire_operation_lock(state, blocking=False)
        try:
            setup(read_env('.env'), state)
        finally:
            release_operation_lock(lock)
    elif argv in (['check'], ['check', '--doctor']):
        check(read_env('.env'), writable=argv == ['check'])
    elif len(argv) == 3 and argv[0] == 'probe' and argv[1] in ('database', 'backups'):
        probe(folder_path(argv[2]), argv[1] == 'database', read_env('.env') if Path('.env').exists() else {})
        note(translated('The destination passed its filesystem checks. No location was changed.',
                        'El destino pasó las pruebas del sistema de archivos. Se mantienen las ubicaciones actuales.'))
    elif not argv:
        status(read_env('.env') if Path('.env').exists() else {})
    else:
        raise ValueError('chronicle storage [setup | check | probe database|backups DIR | move database|backups DIR '
                         '| recover | cleanup [--backups]]')
    return 0


if __name__ == '__main__':
    print(json.dumps(optional_worker(*json.load(sys.stdin))))

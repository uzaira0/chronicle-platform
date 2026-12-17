"""Filesystem operations for private PostgreSQL trees. Run isolated, without deployment imports."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from typing import Callable


def identity(path):
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir() or path == path.parent:
        raise ValueError('Expected a real, absolute directory')
    info = path.stat()
    return [str(path), info.st_dev, info.st_ino]


def checked(record):
    if identity(record[0]) != record:
        raise ValueError('Storage directory changed')
    return Path(record[0])


def mount_points():
    if sys.platform == 'linux':
        for line in Path('/proc/self/mountinfo').read_text().splitlines():
            yield Path(re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), line.split()[4]))


def separate(source, others):
    path = checked(source)
    for other in others:
        live = checked(other)
        if any(path.samefile(p) for p in (live, *live.parents)) or any(live.samefile(p) for p in path.parents):
            raise ValueError('Overlapping storage directories')
    return path


def walk(root):
    if any(root in mount.parents for mount in mount_points()):
        raise ValueError('Storage tree contains a mount point')

    def failed(error):
        raise error

    for folder, dirs, names in os.walk(root, onerror=failed):
        dirs.sort()
        for name in dirs + sorted(names):
            path = Path(folder) / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) and name.endswith('-latest.sql.gz'):
                # The SQL backup image maintains relative pointers in each rotation tier.
                linked = os.readlink(path)
                if Path(linked).name == linked and stat.S_ISREG((path.parent / linked).lstat().st_mode):
                    yield path, info
                    continue
            if not stat.S_ISDIR(info.st_mode) and not stat.S_ISREG(info.st_mode):
                raise ValueError('Unsupported linked or special file in storage')
            yield path, info


def size(record):
    total = 0
    links = set()
    for _, info in walk(checked(record)):
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            key = info.st_dev, info.st_ino
            if key in links:
                continue
            links.add(key)
        total += info.st_size
    return total


def digest(root):
    result = hashlib.sha256()
    for path, info in walk(root):
        result.update(os.fsencode(path.relative_to(root)) + b'\0')
        result.update(str((info.st_mode, info.st_uid, info.st_gid)).encode() + b'\0')
        if stat.S_ISLNK(info.st_mode):
            result.update(os.fsencode(os.readlink(path)) + b'\0')
        if stat.S_ISREG(info.st_mode):
            content = hashlib.sha256()
            with open(path, 'rb', opener=no_follow) as stream:
                while chunk := stream.read(1024 * 1024):
                    content.update(chunk)
            result.update(content.digest())
    return result.hexdigest()


def no_follow(name, flags):
    return os.open(name, flags | os.O_NOFOLLOW)


def flush(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def copy(source, target, database):
    root, new = separate(source, [target]), checked(target)
    if any(new.iterdir()):
        raise ValueError('Destination must be empty')
    before = digest(root)
    flags = '-aHA' if database else '-aH'
    subprocess.run(['rsync', flags, '--numeric-ids', '--', str(root) + '/', str(new) + '/'], check=True)
    if sys.platform == 'linux':
        subprocess.run(['sync', '-f', '--', str(new)], check=True)
    if digest(checked(target)) != before or digest(checked(source)) != before:
        raise ValueError('Storage checksum mismatch')
    return before


def cluster_marker(source, expected):
    root = checked(source)
    with open(root / '.chronicle-init', opener=no_follow) as marker:
        if not re.fullmatch(r'[0-9a-f]{12} ' + re.escape(expected), marker.read(64).strip()):
            raise ValueError('Wrong cluster marker')


def control(source, retire):
    folder = checked(source) / 'global'
    if folder.is_symlink():
        raise ValueError('Linked PostgreSQL control directory')
    current, old = folder / 'pg_control', folder / 'pg_control.old'
    if not retire:
        current, old = old, current
    if current.is_symlink() or old.is_symlink() or current.is_file() == old.is_file():
        raise ValueError('Ambiguous PostgreSQL control files')
    if current.is_file():
        current.rename(old)
    flush(folder)


def remove(source, expected, live):
    root = separate(source, live)
    # rmtree can erase the contents before failing to remove the mounted directory.
    if root in mount_points():
        raise ValueError('Cannot remove a mount point')
    if not live or digest(root) != expected or not shutil.rmtree.avoids_symlink_attacks:
        raise ValueError('Inactive copy changed or no safe cleanup available')
    shutil.rmtree(checked(source))
    flush(root.parent)


def fingerprint(record):
    return digest(checked(record))


def password_copies(state, database, expected):
    """Check enrolled copies as root. Return one boolean per configured source."""
    if not re.fullmatch('[0-9a-f]{64}', expected):
        raise ValueError('Invalid password enrollment')
    primary = Path(state) / '.chronicle-passwords'

    def matches(directory):
        try:
            original = identity(directory)
            path = directory / 'backup-password-1'
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode):
                return False
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                if not (os.path.samestat(before, info) and stat.S_ISREG(info.st_mode)
                        and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o600
                        and info.st_nlink == 1 and info.st_size == 29):
                    return False
                digest = hashlib.sha256(os.read(fd, 30)).hexdigest()
                after = path.lstat()
                return (hmac.compare_digest(digest, expected) and os.path.samestat(before, after)
                        and before.st_ctime_ns == after.st_ctime_ns and original == identity(directory))
            finally:
                os.close(fd)
        except (OSError, ValueError):
            return False

    first = matches(primary)
    if not database:
        return [first]
    mirror = Path(database).parent / '.chronicle-passwords'
    second = matches(mirror)
    if second and (mirror.stat().st_dev != Path(database).stat().st_dev or (first and primary.samefile(mirror))):
        second = False
    return [first, second]


if __name__ == '__main__':
    action, *arguments = json.load(sys.stdin)
    operations: dict[str, Callable] = dict(identity=identity, size=size, copy=copy, control=control, remove=remove,
                      cluster_marker=cluster_marker, password_copies=password_copies,
                      fingerprint=fingerprint, separate=separate)
    print(json.dumps(operations[action](*arguments), default=str))

"""Run the pinned Git history scan, with optional local reuse of complete passes."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path


def file_digest(path, *, optional=False):
    try:
        metadata = path.stat()
    except FileNotFoundError:
        if optional and not path.is_symlink():
            return None
        raise
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("expected a regular file")
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def packed(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def verify_history(git, revision):
    if git('rev-parse', '--is-shallow-repository').strip() != b'false':
        raise ValueError('shallow repository or unknown history depth')
    grafts = Path(os.fsdecode(git('rev-parse', '--path-format=absolute', '--git-path', 'info/grafts').strip()))
    if grafts.exists() or git('for-each-ref', '--format=%(refname)', 'refs/replace').strip():
        raise ValueError('Git grafts or replacement objects change the reachable history')
    objects = git('-c', 'core.commitGraph=false', 'rev-list', '--objects', '--no-object-names', '--missing=print', revision)
    names = objects.splitlines()
    if revision.encode() not in names or not all(re.fullmatch(rb'[a-f0-9]{40}|[a-f0-9]{64}', name) for name in names):
        raise ValueError('missing or unreadable reachable Git objects')
    return hashlib.sha256(b'\n'.join(sorted(names))).hexdigest()


def config_chain(repo):
    custom = os.environ.get('GITLEAKS_CONFIG')
    inline = os.environ.get('GITLEAKS_CONFIG_TOML')
    path = repo / (custom or '.gitleaks.toml')
    if inline and not custom:
        data = inline.encode()
    elif file_digest(path, optional=not custom) is not None:
        data = path.read_bytes()
    else:
        return []  # Built into the identified scanner binary.
    chain = []
    while True:
        chain.append(hashlib.sha256(data).hexdigest())
        extension = tomllib.loads(data.decode())
        # Gitleaks' TOML configuration keys are case-insensitive.
        links = [value for key, value in extension.items() if key.lower() == 'extend']
        if len(links) > 1:
            raise ValueError('ambiguous scanner configuration')
        paths = [value for key, value in (links[0] if links else {}).items() if key.lower() == 'path']
        if not paths or paths == ['']:
            return chain
        if len(paths) != 1 or len(chain) >= 3:
            raise ValueError('unverified scanner config extension')
        path = repo / paths[0]
        file_digest(path)
        data = path.read_bytes()


def receipt_key(git, repo, scanner, git_path, revision, history, ignore, arguments):
    common = Path(os.fsdecode(git('rev-parse', '--path-format=absolute', '--git-common-dir').strip())).resolve(strict=True)
    location = common.stat()
    origin = git('remote', 'get-url', 'origin').strip()
    if not origin:
        raise ValueError('repository identity is missing')
    git_config = git('config', '--null', '--list')
    keys = [item.split(b'\n', 1)[0] for item in git_config.split(b'\0')]
    if os.environ.get('GIT_EXTERNAL_DIFF') or any(
        re.fullmatch(rb'diff\.(external|.*\.(command|textconv))', key) for key in keys
    ):
        raise ValueError('external Git diff program has unproven inputs')
    attributes = {}
    for variable in ('GIT_ATTR_GLOBAL', 'GIT_ATTR_SYSTEM'):
        for name in git('var', variable).splitlines():
            path = Path(os.fsdecode(name))
            attributes[str(path)] = file_digest(path, optional=True)
    local_attributes = Path(os.fsdecode(git('rev-parse', '--path-format=absolute', '--git-path', 'info/attributes').strip()))
    attributes[str(local_attributes)] = file_digest(local_attributes, optional=True)
    # Git uses worktree and index attributes when producing the historical diffs.
    # Only ancestors of historical paths can affect them. Do not walk build output.
    names = git('log', '--format=', '-z', '--name-only', '--no-renames', '--no-ext-diff', '--no-textconv', revision, '--')
    directories = {Path('.')}
    for name in set(names.split(b'\0')) - {b''}:
        path = Path(os.fsdecode(name))
        if path.is_absolute() or '..' in path.parts:
            raise ValueError('unverified Git attribute path')
        directories.update(path.parents)
    for directory in directories:
        path = directory / '.gitattributes'
        attributes[str(path)] = file_digest(repo / path, optional=True)
    index_attributes = git('ls-files', '--stage', '-z', '--', '.gitattributes', ':(glob)**/.gitattributes')
    environment = {key: value for key, value in os.environ.items()
                   if key.startswith(('GIT_', 'GITLEAKS_', 'LC_')) or key in ('LANG', 'PATH')}
    here = Path(__file__).resolve()
    return hashlib.sha256(packed({
        'repository': [str(common), location.st_dev, location.st_ino, origin.hex()],
        'source': revision, 'history': history, 'git': file_digest(git_path),
        'git_config': hashlib.sha256(git_config).hexdigest(), 'attributes': attributes,
        'index_attributes': hashlib.sha256(index_attributes).hexdigest(),
        'scanner': file_digest(scanner), 'arguments': arguments, 'config': config_chain(repo),
        'policy': [file_digest(here), file_digest(here.with_name('local-ci.sh'))],
        'ignores': [None if ignore == Path('/dev/null') else file_digest(ignore),
                    file_digest(repo / '.gitleaksignore', optional=True)],
        'environment': environment,
    })).hexdigest()


def receipt_directory(root):
    requested = os.environ.get('CHRONICLE_GITLEAKS_RECEIPT_DIR')
    if not requested:
        return None
    path = Path(requested)
    try:
        metadata = path.lstat()
        if (path == path.resolve(strict=True) and not path.is_relative_to(root)
                and stat.S_ISDIR(metadata.st_mode) and stat.S_IMODE(metadata.st_mode) == 0o700
                and metadata.st_uid == os.getuid()):
            return path
    except (OSError, RuntimeError):
        pass
    print('[local-ci] gitleaks: receipt directory is untrusted, scanning without reuse', flush=True)
    return None


def read_pass(path, expected):
    try:
        metadata = path.lstat()
        return (stat.S_ISREG(metadata.st_mode) and metadata.st_uid == os.getuid()
                and stat.S_IMODE(metadata.st_mode) == 0o600 and metadata.st_size == len(expected)
                and path.read_bytes() == expected)
    except OSError:
        return False


def write_pass(path, expected):
    pending = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            pending = Path(handle.name)
            handle.write(expected)
        pending.replace(path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def main(root, repo, revision, ignore, scanner):
    if not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', revision):
        raise ValueError('expected a full pinned commit ID')
    for variable in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_NAMESPACE',
                     'GIT_SHALLOW_FILE', 'GIT_GRAFT_FILE', 'GIT_REPLACE_REF_BASE'):
        if os.environ.get(variable):
            raise ValueError(f'{variable} changes the history source')
    git_path = shutil.which('git')
    if not git_path:
        raise ValueError('Git executable is missing')
    git_path = Path(git_path).resolve(strict=True)
    env = dict(os.environ, GIT_NO_LAZY_FETCH='1')

    def git(*args):
        return subprocess.check_output([git_path, *args], cwd=repo, env=env, stderr=subprocess.PIPE)

    history = verify_history(git, revision)
    arguments = ['git', '--no-banner', '--redact', '--gitleaks-ignore-path', str(ignore), f'--log-opts={revision}', '.']
    directory = receipt_directory(root)
    receipt = None
    if directory is not None:
        try:
            key = receipt_key(git, repo, scanner, git_path, revision, history, ignore, arguments)
            receipt = directory / f'{key}.json'
            expected = packed({'input': key, 'status': 'passed'}) + b'\n'
            if read_pass(receipt, expected):
                print(f'[local-ci] gitleaks: reused successful history scan for {revision}', flush=True)
                return 0
        except (OSError, ValueError, TypeError, AttributeError, subprocess.CalledProcessError):
            receipt = None
            print('[local-ci] gitleaks: scan identity unavailable, scanning without reuse', flush=True)
    result = subprocess.run([scanner, *arguments], cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=False)
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    if result.returncode:
        return result.returncode if result.returncode > 0 else 1
    output = result.stdout + b'\n' + result.stderr
    if not re.search(rb'(?m)\bno leaks found\s*$', output) or re.search(rb'(?m)^.*\b(?:ERR|FTL)\b', output):
        raise ValueError('scanner did not confirm a complete clean scan')
    if verify_history(git, revision) != history:
        raise ValueError('reachable history changed during the scan')
    if receipt is not None:
        try:
            after = receipt_key(git, repo, scanner, git_path, revision, history, ignore, arguments)
        except (OSError, ValueError, TypeError, AttributeError, subprocess.CalledProcessError):
            raise ValueError('scan identity became unavailable during the scan') from None
        if after != key:
            raise ValueError('scan inputs changed during the scan')
        try:
            write_pass(receipt, expected)
        except OSError:
            print('[local-ci] gitleaks: clean result could not be saved', flush=True)
    return 0


if __name__ == '__main__':
    root, repo, revision, ignore, scanner = sys.argv[1:]
    try:
        sys.exit(main(Path(root).resolve(), Path(repo).resolve(), revision, Path(ignore), Path(scanner).resolve(strict=True)))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        reason = ('Git could not verify reachable history'
                  if isinstance(error, subprocess.CalledProcessError) else str(error))
        print(f'[local-ci] gitleaks: {reason}', file=sys.stderr)
        sys.exit(1)

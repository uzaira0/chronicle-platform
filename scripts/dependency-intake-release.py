"""Refresh the scheduled runner's detached policy from the newest published release branch."""

import os
import re
import runpy
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT_URL = 'https://github.com/uzaira0/chronicle-platform-dev.git'
WEB_URL = 'https://github.com/uzaira0/chronicle-web-dev.git'
WEB_PATH = 'chronicle-web'
RELEASE_REPO = 'uzaira0/methodic'
PUBLISHED_TAGS = '.[] | select(.draft == false and .prerelease == false) | .tag_name'
VERSION = re.compile(r'([0-9]{4})\.(0?[1-9]|1[0-2])\.(0|[1-9][0-9]*)')
RELEASE_REF = re.compile(r'refs/heads/rel/' + VERSION.pattern)
OID = re.compile(r'[0-9a-f]{40}')
ABSOLUTE_PATH = re.compile(r'/(?:[a-zA-Z0-9_. @()-]+/)*[a-zA-Z0-9_. @()-]+')
ARGV_TOKEN = re.compile(r'[-a-zA-Z0-9_. @()/:=+*?{}^]+|' + re.escape(PUBLISHED_TAGS))
GIT = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false']


def object_id(value: str) -> str:
    if not OID.fullmatch(value):
        raise SystemExit('dependency-intake: invalid Git object ID')
    return value


def local_path(value: str) -> str:
    if not ABSOLUTE_PATH.fullmatch(value) or {'.', '..'}.intersection(value.split('/')):
        raise SystemExit('dependency-intake: invalid local Git path')
    return value


def command(root: Path, args: list[str], failure: str, *, index: str | None = None,
            accepted: tuple[int, ...] = (0,)) -> str:
    cwd = local_path(str(root))
    if not args or args[0] not in ('git', 'gh'):
        raise SystemExit('dependency-intake: invalid Git command')
    argv = ['git' if args[0] == 'git' else 'gh']
    for arg in args[1:]:
        match = ARGV_TOKEN.fullmatch(arg)
        if not match:
            raise SystemExit('dependency-intake: invalid Git command argument')
        argv.append(match[0])
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0')
    if index is not None:
        env['GIT_INDEX_FILE'] = local_path(index)
    try:
        result = subprocess.run(argv, shell=False, cwd=cwd, env=env, capture_output=True, text=True,
                                timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise SystemExit(f'dependency-intake: {failure}') from None
    if result.returncode not in accepted:
        raise SystemExit(f'dependency-intake: {failure} (exit {result.returncode})')
    return result.stdout.strip()


def published_versions(root: Path) -> set[str]:
    tags = command(root, ['gh', 'api', '--paginate', f'repos/{RELEASE_REPO}/releases?per_page=100', '--jq', PUBLISHED_TAGS],
                   'cannot read published Chronicle releases from GitHub')
    versions = {tag.removeprefix('v') for tag in tags.splitlines()}
    return {version for version in versions if VERSION.fullmatch(version)}


def published_heads(root: Path) -> list[tuple[str, str]]:
    heads = command(root, [*GIT, 'ls-remote', '--heads', ROOT_URL, 'refs/heads/rel/*'],
                    'cannot list release branches on GitHub')
    published = published_versions(root)
    releases = {}
    for line in heads.splitlines():
        sha, _, ref = line.partition('\t')
        match = RELEASE_REF.fullmatch(ref)
        if not match:
            continue
        version = ref.removeprefix('refs/heads/rel/')
        if version in published:
            releases[tuple(map(int, match.groups()))] = (object_id(sha), ref)
    if not releases:
        raise SystemExit('dependency-intake: no published Chronicle release has a release branch')
    return [releases[key] for key in sorted(releases, reverse=True)]


def refresh(root: Path) -> str:
    head = command(root, [*GIT, 'rev-parse', '--abbrev-ref', 'HEAD'], 'cannot inspect policy checkout')
    if head != 'HEAD':
        raise SystemExit('dependency-intake: the policy checkout must be detached')
    if command(root, [*GIT, 'status', '--porcelain', '--untracked-files=no', '--ignore-submodules=all'],
               'cannot inspect policy checkout'):
        raise SystemExit('dependency-intake: the policy checkout has tracked changes')
    override = root / 'scripts/dependency-release-branch'
    pinned = override.read_text().strip() if override.is_file() else ''
    if pinned and not RELEASE_REF.fullmatch(f'refs/heads/{pinned}'):
        raise SystemExit('dependency-intake: invalid configured release branch')
    options = published_heads(root)
    selected = next((item for item in options if not pinned or item[1] == f'refs/heads/{pinned}'), None)
    if selected is None:
        raise SystemExit(f'dependency-intake: configured release {pinned!r} is not published')
    expected, ref = selected
    target = fetch_tip(root, ROOT_URL, ref, destination='refs/chronicle/intake-policy')
    if target != expected:
        raise SystemExit('dependency-intake: the release branch moved during discovery; retry on the next run')
    command(root, [*GIT, 'cat-file', '-e', f'{target}:scripts/dependency-intake-release.py'],
            f'{ref.removeprefix("refs/heads/")} does not contain the dependency intake launcher')
    command(root, [*GIT, 'checkout', '--quiet', '--detach', '--no-recurse-submodules', target],
            'cannot advance detached policy checkout')
    return ref.removeprefix('refs/heads/')


def reconcile(root: Path, previous_release: str, intake: str, release: str,
              gitlinks: dict[str, str] | None = None) -> str:
    previous_release, intake, release = map(object_id, (previous_release, intake, release))
    for path, pin in (gitlinks or {}).items():
        if path != WEB_PATH:
            raise SystemExit('dependency-intake: invalid release gitlink path')
        object_id(pin)
    # The old published branch can have release-only commits that were superseded in the new cut.
    # Replay only what intake added after that old release, while keeping both parents for Git.
    failure = 'cannot merge the release with previously gated updates'
    output = command(root, [*GIT, 'merge-tree', '--write-tree', '--name-only', '--no-messages', '-z',
                            f'--merge-base={previous_release}', release, intake], failure, accepted=(0, 1))
    tree, *conflicts = output.strip('\0').split('\0')
    unresolved = set(conflicts) - (gitlinks or {}).keys()
    if unresolved:
        raise SystemExit(f'dependency-intake: release conflicts in {", ".join(map(repr, sorted(unresolved)))}')
    if not OID.fullmatch(tree):
        raise SystemExit(f'dependency-intake: {failure}')
    if gitlinks:
        with tempfile.TemporaryDirectory(dir=root) as scratch:
            index = str(Path(scratch) / 'index')
            command(root, [*GIT, 'read-tree', tree], 'cannot stage the release tree', index=index)
            for path, pin in sorted(gitlinks.items()):
                command(root, [*GIT, 'update-index', '--add', '--cacheinfo', '160000', pin, path],
                        f'cannot stage {path}', index=index)
            tree = object_id(command(root, [*GIT, 'write-tree'], 'cannot write the merged release tree', index=index))
    return object_id(command(root, [*GIT, '-c', 'user.name=Chronicle Dependency Gate',
                                    '-c', 'user.email=dependency-gate@users.noreply.github.com',
                                    'commit-tree', tree, '-p', intake, '-p', release,
                                    '-m', 'Bring published release into deps/auto'],
                             'cannot commit the release merge'))


def fetch_tip(root: Path, url: str, ref: str, *, destination: str = 'refs/chronicle/intake-fetched') -> str:
    if url not in (ROOT_URL, WEB_URL):
        raise SystemExit('dependency-intake: invalid intake repository URL')
    if ref != 'refs/heads/deps/auto' and not (RELEASE_REF.fullmatch(ref) or OID.fullmatch(ref)):
        raise SystemExit('dependency-intake: invalid intake fetch ref')
    if destination not in ('refs/chronicle/intake-fetched', 'refs/chronicle/intake-policy'):
        raise SystemExit('dependency-intake: invalid intake fetch destination')
    command(root, [*GIT, 'fetch', '--quiet', '--no-tags', '--no-write-fetch-head', '--no-recurse-submodules',
                   '--', url, f'+{ref}:{destination}'],
            f'cannot fetch {ref.removeprefix("refs/heads/")} from GitHub ({url})')
    return object_id(command(root, [*GIT, 'rev-parse', f'{destination}^{{commit}}'], 'cannot read the fetched commit'))


def gitlink(root: Path, ref: str, path: str) -> str:
    if path != WEB_PATH:
        raise SystemExit('dependency-intake: invalid release gitlink path')
    entry = command(root, [*GIT, 'ls-tree', object_id(ref), '--', path], f'cannot inspect {path}')
    match = re.fullmatch(r'160000 commit ([0-9a-f]{40})\t' + re.escape(path), entry)
    if not match:
        raise SystemExit(f'dependency-intake: {ref} has no {path} gitlink')
    return match[1]


def gate_base(gate: dict, root: Path, work: Path, candidate: str, release: str) -> Path:
    candidate, release = map(object_id, (candidate, release))
    started = time.monotonic()
    logs = work / 'logs' / f'base-{candidate[:12]}'
    logs.mkdir(parents=True, exist_ok=True)
    tree = work / 'candidate'
    gate['require_disk_space']()
    gate['prepare'](root, tree, candidate, None, logs / 'git.log')
    problems = gate['protected_changes'](tree, release)
    if problems:
        raise SystemExit(f'dependency-intake: base red: {", ".join(problems)} (logs {logs})')
    paths = command(tree, [*GIT, 'ls-files'], 'cannot list base files').splitlines()
    paths.append('chronicle-web/package.json')
    steps = gate['gate_steps'](root, tree, paths, logs, work, release)
    failed = gate['run_steps'](steps, tree, work, logs)
    if failed:
        names = []
        for step in failed:
            logfile = logs / f'{step}.log'
            jobs = []
            if logfile.is_file():
                jobs = re.findall(r'^\[local-ci\] job failed: ([\w-]+)', logfile.read_text(errors='replace'), re.MULTILINE)
            names.extend(jobs or [step])
        raise SystemExit(f'dependency-intake: base red: {", ".join(dict.fromkeys(names))} (logs {logs})')
    print(f'dependency-intake: base {candidate[:12]} passed in {time.monotonic() - started:.0f}s (logs {logs})', flush=True)
    return tree


def sync(root: Path, dry_run: bool) -> None:
    gate = runpy.run_path(str(root / 'scripts/dependency-gate-runner.py'))
    gate['require_disk_space']()
    if dry_run:
        expected, ref = published_heads(root)[0]
        release = fetch_tip(root, ROOT_URL, ref)
        if release != expected:
            raise SystemExit('dependency-intake: the release branch moved during discovery; retry the run')
        selected = ref.removeprefix('refs/heads/')
    else:
        selected = os.environ.get('CHRONICLE_DEPENDENCY_INTAKE_RELEASE')
        if not selected:
            raise SystemExit('dependency-intake: run release refresh from the scheduled intake')
        if not RELEASE_REF.fullmatch(f'refs/heads/{selected}'):
            raise SystemExit('dependency-intake: invalid selected release branch')
        release = object_id(command(root, [*GIT, 'rev-parse', 'HEAD'], 'cannot read release policy commit'))
    print(f'dependency-intake: selected release branch {selected} at {release[:12]}', flush=True)
    intake = fetch_tip(root, ROOT_URL, 'refs/heads/deps/auto')
    ancestor = gate['is_ancestor']
    previous = release
    if not ancestor(root, release, intake):
        previous = next((sha for sha, _ in published_heads(root)
                         if gate['is_commit'](root, sha) and ancestor(root, sha, intake)), None)
        if previous is None:
            raise SystemExit('dependency-intake: no published release is an ancestor of deps/auto')
    work = gate['work_dir']()
    common_dir = command(root, [*GIT, 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                         'cannot locate local module repositories')
    module_dirs = Path(local_path(common_dir)) / 'modules'
    web_path = WEB_PATH
    web_url = gate['push_url'](root, web_path)
    web = module_dirs / web_path
    web_intake = fetch_tip(web, web_url, 'refs/heads/deps/auto')
    web_release = gitlink(root, release, web_path)
    if not gate['is_commit'](web, web_release):
        fetch_tip(web, web_url, web_release)
    if ancestor(web, web_intake, web_release):
        web_candidate = web_release
    elif ancestor(web, web_release, web_intake):
        web_candidate = web_intake
    else:
        web_previous = gitlink(root, previous, web_path)
        if not gate['is_commit'](web, web_previous):
            fetch_tip(web, web_url, web_previous)
        if not ancestor(web, web_previous, web_intake):
            raise SystemExit('dependency-intake: web deps/auto does not contain its old release pin')
        web_candidate = reconcile(web, web_previous, web_intake, web_release)
    candidate = intake if ancestor(root, release, intake) else release
    if (not ancestor(root, intake, candidate) or gitlink(root, candidate, web_path) != web_candidate):
        candidate = reconcile(root, previous, intake, release, {web_path: web_candidate})
    try:
        tree = gate_base(gate, root, work, candidate, release)
        if not dry_run:
            if web_candidate != web_intake:
                gate['push'](web, web_candidate, web_url, work)
            if candidate != intake:
                gate['push'](tree, candidate, ROOT_URL, work)
            if candidate != gate['load_state']().get('trusted_base'):
                gate['trust_base'](root, candidate)
    finally:
        gate['cleanup'](work)


if __name__ == '__main__':
    try:
        root = Path(__file__).resolve().parents[1]
        if '--sync' in sys.argv:
            sync(root, '--dry-run' in sys.argv)
        else:
            print(refresh(root))
    except SystemExit as error:
        if '--sync' in sys.argv and isinstance(error.code, str):
            print(error.code, flush=True)
        raise

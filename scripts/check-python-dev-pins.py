#!/usr/bin/env python3
"""Verify the hashed requirements for each Python environment.

Generated contracts and gate results depend on their package versions. The host uses
requirements-dev.txt. Android replay and capacity tooling have isolated locks. This check fails when:

- an entry in requirements-dev.txt is not `name==version` with at least one --hash;
- the python3 that runs the gate has a different version installed, or none;
- a tracked .py file imports a third-party module the lock does not pin;
- a machine module (MACHINE_MODULES: a helper this workstation provides, not a PyPI distribution) is
  missing from the directory the importing scripts load it from.

Run by scripts/verify-toolchain.sh. Stdlib only, so it runs before the pins are installed.
"""

from __future__ import annotations

import ast
import os
import pkgutil
import re
import subprocess
import sys
import sysconfig
from collections.abc import Callable, Iterable
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK_FILE = 'requirements-dev.txt'
DRIVER = 'tools/capacity-model/driver/'
ISOLATED_LOCKS = {
    'tests/research/replay_android_download.py': 'tests/research/android-replay-requirements.txt',
    'tools/capacity-model/page/check_page.py': 'tools/capacity-model/page/capacity-requirements.txt',
    **{DRIVER + name: DRIVER + 'capacity-requirements.txt' for name in (
        'capdrive.py', 'calib_payload.py', 'cap-mq98/cap_mq98_byrel.py', 'diag/codec_spread.py',
        'diag/payload_fixtures.py', 'diag/payload_tail.py', 'diag/btree_fill.py')},
}
# Local source trees added to sys.path by these callers, outside the platform checkout.
SOURCE_MODULES = {
    'tests/deployment/storage-preprocessing.py': {'models', 'preprocessors'},
    DRIVER + 'capdrive.py': {'bench_lib'},
    DRIVER + 'calib_payload.py': {'bench_lib'},
    DRIVER + 'diag/codec_spread.py': {'bench_lib'},
    DRIVER + 'cap-mq98/cap_mq98_byrel.py': {'bench_lib', 'mq2_retry', 'run_item14_cap', 'run_scale'},
}
INSTALL_HINT = ('uv pip install --system --break-system-packages --python "$(command -v python3)" '
                '--require-hashes -r requirements-dev.txt')
# Import name -> distribution name where they differ.
IMPORT_DISTRIBUTION = {'yaml': 'pyyaml', 'slhdsa': 'slh-dsa'}
# Import name -> (environment variable naming its directory, default directory). These are the
# workstation's shared helpers, loaded by path; a missing file fails here before a gate needs it.
MACHINE_MODULES = {
    # Network fetches with retries, IPv4/IPv6 fallback and a deadline (scripts/check-dependency-age.py,
    # scripts/deps-regenerate.py).
    'robust_fetch': ('ROBUST_FETCH_DIR', Path.home() / 'agent-skills' / 'lib'),
}
REQUIREMENT = re.compile(r'^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\\;]+)')


def normalize(name: str) -> str:
    return re.sub(r'[-_.]+', '-', name).lower()


def parse_lock(text: str, label: str = LOCK_FILE) -> dict[str, tuple[str, int]]:
    """{distribution: (version, hash count)}; every entry must be an exact pin with a hash."""
    entries: dict[str, tuple[str, int]] = {}
    current: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if raw[0].isspace():
            if current is not None and line.startswith('--hash='):
                version, hashes = entries[current]
                entries[current] = (version, hashes + 1)
            continue
        requirement = line.rstrip('\\').strip()
        match = REQUIREMENT.match(requirement)
        if not match:
            raise ValueError(f'{label}: {requirement} is not an exact name==version pin')
        current = normalize(match.group(1))
        inline = re.findall(r'(?:^|\s)--hash=sha256:[0-9a-f]{64}(?=\s|$)', requirement.partition('#')[0])
        entries[current] = (match.group(2), len(inline))
    unhashed = sorted(name for name, (_, hashes) in entries.items() if hashes == 0)
    if unhashed:
        raise ValueError(f'{label}: {", ".join(unhashed)} has no --hash; regenerate with --generate-hashes')
    return entries


def installed_version(distribution: str) -> str | None:
    try:
        return metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return None


def version_problems(lock: dict[str, tuple[str, int]],
                     installed: Callable[[str], str | None] = installed_version) -> list[str]:
    problems = []
    for name, (pinned, _) in sorted(lock.items()):
        actual = installed(name)
        if actual is None:
            problems.append(f'{name} is not installed; {LOCK_FILE} pins {pinned} ({INSTALL_HINT})')
        elif actual != pinned:
            problems.append(f'{name} {actual} is installed, {LOCK_FILE} pins {pinned} ({INSTALL_HINT})')
    return problems


def tracked_python_files(root: Path) -> list[str]:
    listed = subprocess.run(['git', '-C', str(root), 'ls-files', '-z', '--', '*.py'],
                            capture_output=True, text=True, check=True).stdout
    return sorted(name for name in listed.split('\0') if name)


def _imports(source: str) -> Iterable[str]:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module.split('.')[0]


def stdlib_modules() -> set[str]:
    names = getattr(sys, 'stdlib_module_names', None)
    if names is not None:
        return set(names)
    # Python 3.9 has no stdlib_module_names; inspect only its library directories, never site-packages.
    paths = {sysconfig.get_path('stdlib'), sysconfig.get_config_var('DESTSHARED')} - {None}
    return set(sys.builtin_module_names) | {module.name for module in pkgutil.iter_modules(sorted(paths))}


def unpinned_imports(root: Path, files: list[str], pinned: set[str]) -> dict[str, list[str]]:
    """{import name: files} for third-party imports whose distribution the lock does not pin."""
    local = {Path(name).stem for name in files} | {part for name in files for part in Path(name).parts[:-1]}
    stdlib = stdlib_modules() | {'__future__'}
    pinned = {normalize(name) for name in pinned}
    found: dict[str, set[str]] = {}
    for name in files:
        file_pins = pinned
        if lock := ISOLATED_LOCKS.get(name):
            file_pins = set(parse_lock((root / lock).read_text(encoding='utf-8'), lock))
        if name in {'selfhost/chronicle_ops/ui.py', 'selfhost/chronicle_ops/verify.py'}:
            vendor = 'selfhost/chronicle_ops/vendor/requirements.txt'
            file_pins = file_pins | set(parse_lock((root / vendor).read_text(encoding='utf-8'), vendor))
        for module in _imports((root / name).read_text(encoding='utf-8')):
            if module in SOURCE_MODULES.get(name, ()):
                continue
            if module in stdlib or module in local or module in MACHINE_MODULES:
                continue
            if normalize(IMPORT_DISTRIBUTION.get(module, module)) not in file_pins:
                found.setdefault(module, set()).add(name)
    return {module: sorted(names) for module, names in sorted(found.items())}


def machine_module_problems(environ: dict[str, str] | None = None) -> list[str]:
    environ = dict(os.environ) if environ is None else environ
    problems = []
    for module, (variable, default) in sorted(MACHINE_MODULES.items()):
        path = Path(environ.get(variable, default)) / f'{module}.py'
        if not path.is_file():
            problems.append(f'{module} is imported from {path}, which does not exist (set {variable})')
    return problems


def main() -> int:
    try:
        lock = parse_lock((ROOT / LOCK_FILE).read_text(encoding='utf-8'))
        unpinned = unpinned_imports(ROOT, tracked_python_files(ROOT), set(lock))
    except (OSError, ValueError) as error:
        print(f'[fail] {error}', file=sys.stderr)
        return 1
    problems = version_problems(lock) + machine_module_problems()
    for module, names in unpinned.items():
        for name in names:
            problems.append(f'{module} is imported by {name} but {ISOLATED_LOCKS.get(name, LOCK_FILE)} does not pin it')
    for problem in problems:
        print(f'[fail] {problem}', file=sys.stderr)
    if not problems:
        print(f'[ok] python tooling matches {LOCK_FILE}: '
              + ', '.join(f'{name} {version}' for name, (version, _) in sorted(lock.items())))
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())

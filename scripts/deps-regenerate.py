#!/usr/bin/env python3
"""Carry a dependency bump into every file derived from it, the way scripts/verify-toolchain.sh checks.

Renovate changes the pins that are the source of truth (toolchain-manifest.yaml, Dockerfile FROM
lines, the root Gradle files and wrapper, chronicle-web's package.json, go.mod) and updates no
lockfile itself (renovate.json skipArtifactsUpdate: it holds the GitHub token, so it runs no package
manager). This script brings the derived pins and lockfiles in the root and the submodules into
line, so the candidate the gate runner tests is complete:

  - Bun: toolchain-manifest.yaml `bun` -> chronicle-web/package.json engines.bun and
    devDependencies.bun-types (tests/security/supply-chain-guardrails.sh reads the manifest);
  - Gradle wrapper: Renovate may only edit distributionUrl (running ./gradlew wrapper would execute the
    build with its token), so the distributionSha256Sum is set from services.gradle.org and
    `./gradlew wrapper` runs in the sandbox; then gradle/wrapper/* is copied to chronicle-server,
    chronicle-api, rhizome and rhizome-client (chronicle/'s Android wrapper is pinned separately);
  - Postgres: toolchain-manifest.yaml postgres.image/index_digest -> chronicle-server's pgTAP
    Dockerfile default and ChronicleContractTestSchema.PROD_POSTGRES_IMAGE;
  - self-host image references: copy the manifest's tag and index digest into release inputs;
  - chronicle-web/bun.lock: `bun install --ignore-scripts` when package.json and the lock disagree;
  - Gradle lockfiles and gradle/verification-metadata.xml: `--write-locks --write-verification-metadata
    sha256` over every included project, when a Gradle input changed against --base;
  - go.mod/go.sum of each Go module (GO_MODULES): `go mod tidy` when either changed against --base. A
    go.mod that replaces a module with an absolute directory (selfhost/caddy/module: /go-jose-v3, which
    only selfhost/Dockerfile.caddy's build makes) gets that directory in the sandbox, made from the
    Dockerfile's own version and patch (GO_REPLACEMENTS). The Go step runs with --network gomodules:
    proxy.golang.org redirects the zip of a large module to storage.googleapis.com, which only the Go
    image may reach (scripts/sandbox/egress-allowlist-gomodules.txt);
  - OS-package pins (selfhost/os-packages/ helper calls) of each Dockerfile whose package installation
    stage changed base images: scripts/os-package-pins.py --write. It reads base image package databases with
    docker create/cp (nothing in the image runs) and resolves apt pins by running the base image's
    own apt against the distribution snapshot; no credentials reach either.

Every step that executes or fetches dependency code (Gradle, bun install, go) runs in
scripts/deps-sandbox.sh (no credentials, no host environment, registries only through the
allowlisting proxy) on a copy of the tree under --scratch, never on the tree itself, and only the
files that step may produce (its `outputs`) come back: regular files at their own paths, never a
symlink. Whatever else the dependency code writes stays in the scratch copy. The sandbox script is
this script's own (scripts/deps-sandbox.sh next to it), not the one in --root.

    deps-regenerate.py [--root DIR] [--base REF] [--scratch DIR] [--skip-gradle]

Prints each file it changed. Exit 0 when done, 1 when a step failed.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import os_packages

SANDBOX = Path(__file__).resolve().parent / 'deps-sandbox.sh'
JVM_SUBMODULES = ('chronicle-server', 'chronicle-api', 'rhizome', 'rhizome-client')
GO_MODULES = ('selfhost/caddy/module', 'selfhost/backup-image/go-cron')


@dataclasses.dataclass(frozen=True)
class GoReplacement:
    """How an image build makes the directory a go.mod `replace M => /directory` points at."""
    module: str        # the replaced module
    dockerfile: str    # the Dockerfile that makes the directory
    version_arg: str   # its ARG holding the module version it downloads
    patch: str         # the patch it applies to that version


# go mod tidy reads a replacement's go.mod and sources, and the sandbox has only the module's own directory.
# Keyed by (Go module, replacement directory); tests/quality/test_deps_regenerate.py fails when a go.mod in
# GO_MODULES gains an absolute replacement that is not listed here.
GO_REPLACEMENTS = {
    ('selfhost/caddy/module', '/go-jose-v3'): GoReplacement(
        'github.com/go-jose/go-jose/v3', 'selfhost/Dockerfile.caddy', 'GO_JOSE_V3_VERSION',
        'selfhost/caddy/go-jose-v3-rsa-bounds.patch'),
}
ABSOLUTE_REPLACE = re.compile(r'^replace\s+(\S+)\s+=>\s+(/\S+)\s*$', re.MULTILINE)
# Runs in the sandbox over a directory holding replacement.patch; $1 is module@version. The same three steps
# as selfhost/Dockerfile.caddy: download the module, copy it out of the read-only module cache, apply the patch.
GO_REPLACEMENT_SCRIPT = r'''dir=$(go mod download -json "$1" | sed -n 's/^\t"Dir": "\(.*\)",$/\1/p')
test -n "$dir"
cp -R "$dir" /work/tree
chmod -R u+w /work/tree
cd /work/tree
git apply /work/replacement.patch
'''
OS_PINS = Path(__file__).resolve().parent / 'os-package-pins.py'
# Relative to the tree copy the sandbox runs Gradle in.
POM_INIT = 'scripts/deps-regenerate-poms.init.gradle'
MAX_OUTPUT_BYTES = 256 * 1024 * 1024
GRADLE_PROJECTS = ('chronicle-models', 'chronicle-api', 'chronicle-server', 'rhizome', 'rhizome-client')
GRADLE_INPUTS = re.compile(r'^(build\.gradle\.kts|settings\.gradle\.kts|gradle\.properties|gradles/|gradle/wrapper/|'
                           r'(chronicle-server|chronicle-api|chronicle-models|rhizome|rhizome-client)(/|$))')


def manifest_value(root: Path, pattern: str) -> str:
    match = re.search(pattern, (root / 'toolchain-manifest.yaml').read_text(), re.MULTILINE)
    if not match:
        raise SystemExit(f'deps-regenerate: toolchain-manifest.yaml has no match for {pattern}')
    return match.group(1)


def rewrite(path: Path, pattern: str, replacement: str, changed: list[str], root: Path) -> None:
    if not path.is_file():
        return
    text = path.read_text()
    updated = re.sub(pattern, replacement, text, flags=re.MULTILINE)
    if updated != text:
        path.write_text(updated)
        changed.append(str(path.relative_to(root)))


def sync_bun(root: Path, changed: list[str]) -> bool:
    bun = manifest_value(root, r'^bun: "([^"]+)"')
    package_path = root / 'chronicle-web/package.json'
    if not package_path.is_file():
        return False
    text = package_path.read_text()
    package = json.loads(text)
    before = json.dumps(package, sort_keys=True)
    package.setdefault('engines', {})['bun'] = bun
    if 'bun-types' in package.get('devDependencies', {}):
        package['devDependencies']['bun-types'] = bun
    if json.dumps(package, sort_keys=True) == before:
        return False
    package_path.write_text(json.dumps(package, indent=2, ensure_ascii=False) + '\n')
    changed.append('chronicle-web/package.json')
    return True


def update_wrapper(root: Path, scratch: Path, changed: list[str]) -> bool:
    properties = root / 'gradle/wrapper/gradle-wrapper.properties'
    text = properties.read_text()
    distribution = re.search(r'^distributionUrl=https\\://services\.gradle\.org/distributions/gradle-([0-9][^/]*?)-bin\.zip$',
                             text, re.MULTILINE)
    if distribution is None:
        print(f'deps-regenerate: unexpected distributionUrl in {properties.relative_to(root)}', file=sys.stderr)
        return False
    version = distribution[1]
    checksum = re.compile(r'^distributionSha256Sum=(.*)$', re.MULTILINE)
    current = checksum.search(text)
    sys.path.insert(0, os.environ.get('ROBUST_FETCH_DIR', str(Path.home() / 'agent-skills' / 'lib')))
    import robust_fetch
    url = f'https://services.gradle.org/distributions/gradle-{version}-bin.zip.sha256'
    try:
        expected = robust_fetch.fetch([url], deadline=120, min_bytes=64)[1].decode().strip()
    except robust_fetch.FetchError as error:
        print(f'deps-regenerate: cannot read {url}: {error}', file=sys.stderr)
        return False
    if not re.fullmatch(r'[0-9a-f]{64}', expected):
        print(f'deps-regenerate: {url} is not a sha256', file=sys.stderr)
        return False
    if current and current.group(1) == expected:
        return True
    # The old wrapper verifies the new distribution before the wrapper task gets a chance to run.
    line = f'distributionSha256Sum={expected}'
    properties.write_text(checksum.sub(line, text) if current else f'{text.rstrip()}\n{line}\n')
    changed.append(str(properties.relative_to(root)))
    return sandbox(root, scratch, '', ['./gradlew', '--no-daemon', '--console=plain', 'wrapper', '--gradle-version',
                                       version, '--distribution-type', 'bin', '--gradle-distribution-sha256-sum',
                                       expected],
                   ('gradle/wrapper/gradle-wrapper.properties', 'gradle/wrapper/gradle-wrapper.jar'), changed,
                   image='jdk')


def sync_wrapper(root: Path, changed: list[str]) -> None:
    for module in JVM_SUBMODULES:
        target = root / module / 'gradle/wrapper'
        if not target.is_dir():
            continue
        for name in ('gradle-wrapper.properties', 'gradle-wrapper.jar'):
            source = root / 'gradle/wrapper' / name
            if source.read_bytes() != (target / name).read_bytes():
                shutil.copyfile(source, target / name)
                changed.append(f'{module}/gradle/wrapper/{name}')


def sync_postgres(root: Path, changed: list[str]) -> None:
    image = manifest_value(root, r'^postgres:\n  image: "([^"]+)"')
    digest = manifest_value(root, r'^postgres:\n(?:  .*\n)*?  index_digest: "(sha256:[0-9a-f]{64})"')
    rewrite(root / 'chronicle-server/src/test/docker/pgtap/Dockerfile', r'^ARG PROD_POSTGRES_IMAGE=\S+',
            f'ARG PROD_POSTGRES_IMAGE={image}@{digest}', changed, root)
    rewrite(root / 'chronicle-server/src/test/kotlin/com/openlattice/chronicle/contract/ChronicleContractTestSchema.kt',
            r'PROD_POSTGRES_IMAGE = "[^"]+"', f'PROD_POSTGRES_IMAGE = "{image.split(":")[0]}@{digest}"', changed, root)


def sync_selfhost_images(root: Path, changed: list[str]) -> None:
    percona = manifest_value(root, r'^postgres:\n  image: "([^"]+)"')
    digest = manifest_value(root, r'^postgres:\n(?:  .*\n)*?  index_digest: "(sha256:[0-9a-f]{64})"')
    references = {f'{percona}@{digest}': ('Dockerfile.postgres', 'Dockerfile.backup')}
    for key, files in (
        ('fluent_bit', ('Dockerfile.fluentbit',)),
        ('grafana', ('Dockerfile.grafana',)),
        ('cadvisor', ('overlays/monitoring.yml',)),
        ('docker_socket_proxy', ('overlays/monitoring.yml',)),
        ('victoria_metrics', ('overlays/monitoring.yml',)),
        ('victoria_logs', ('overlays/monitoring.yml',)),
    ):
        pin = manifest_value(root, rf'^selfhost_images:\n(?:[ \t]+.*\n)*?  {key}: "([^"]+)"')
        references[pin] = files
    for pin, files in references.items():
        repo = re.escape(pin.split('@', 1)[0].rsplit(':', 1)[0])
        for relative in files:
            rewrite(root / 'selfhost' / relative, rf'^([ \t]*(?:FROM|image:)[ \t]+"?){repo}:[^\s"@]+@sha256:[a-f0-9]{{64}}',
                    rf'\g<1>{pin}', changed, root)


def copy_tree(source: Path, target: Path) -> None:
    """A copy of source at target (an APFS clone on macOS, so it costs no space)."""
    if target.exists():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    clone = ['cp', '-cR'] if sys.platform == 'darwin' else ['cp', '-a', '--reflink=auto']
    subprocess.run([*clone, str(source), str(target)], check=True)


def take_back(copy: Path, target: Path, outputs: tuple[str, ...], changed: list[str], root: Path) -> bool:
    """Copy each output that the sandbox step produced from copy back to target.

    Only regular files at exactly their own path count: a symlink (which would make this host process
    read a host file of the sandbox's choosing into the tree) or a symlinked directory on the way is
    refused, and so is anything over MAX_OUTPUT_BYTES."""
    ok = True
    for relative in outputs:
        source = copy / relative
        parent = copy
        for part in Path(relative).parts[:-1]:
            parent = parent / part
            if parent.is_symlink() or not parent.is_dir():
                print(f'deps-regenerate: refusing {relative}: {parent.relative_to(copy)} is not a directory',
                      file=sys.stderr)
                ok = False
                break
        else:
            try:
                mode = os.lstat(source).st_mode
            except FileNotFoundError:
                continue  # the step did not produce it
            if not stat.S_ISREG(mode):
                print(f'deps-regenerate: refusing {relative}: not a regular file', file=sys.stderr)
                ok = False
                continue
            descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, 'rb') as handle:
                data = handle.read(MAX_OUTPUT_BYTES + 1)
            if len(data) > MAX_OUTPUT_BYTES:
                print(f'deps-regenerate: refusing {relative}: larger than {MAX_OUTPUT_BYTES} bytes', file=sys.stderr)
                ok = False
                continue
            destination = target / relative
            if not destination.is_file() or destination.read_bytes() != data:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)
                changed.append(str(destination.relative_to(root)))
    return ok


def sandbox_command(source: Path, command: list[str], image: str, network: str, mounts: tuple[str, ...] = ()) -> list[str]:
    """The deps-sandbox.sh call that runs command over source; each mount is /host:/container[:ro]."""
    args = ['bash', str(SANDBOX), '--image', image, '--network', network]
    for mount in mounts:
        args += ['--mount', mount]
    return [*args, str(source), '--', *command]


def run_sandbox(source: Path, command: list[str], image: str, network: str, mounts: tuple[str, ...] = ()) -> bool:
    args = sandbox_command(source, command, image, network, mounts)
    print('+ ' + ' '.join(args), flush=True)
    return subprocess.run(args, check=False).returncode == 0


def sandbox(root: Path, scratch: Path, subdir: str, command: list[str], outputs: tuple[str, ...], changed: list[str],
            image: str = 'deps', network: str = 'registries', mounts: tuple[str, ...] = ()) -> bool:
    """Run command in the sandbox over a copy of root/subdir and take back only outputs (relative to subdir)."""
    target = root / subdir if subdir else root
    copy = scratch / (subdir.replace('/', '_') or 'root')
    if os.environ.get('CHRONICLE_DEPENDENCY_DISK_FLOOR'):  # the gate runner's host steps (its DISK_FLOOR_ENV)
        subprocess.run([sys.executable, str(SANDBOX.with_name('dependency-gate-runner.py')), '--check-disk'], check=True)
    copy_tree(target, copy)
    ok = run_sandbox(copy, command, image, network, mounts)
    return take_back(copy, target, outputs, changed, root) and ok


def relock_web(root: Path, scratch: Path, changed: list[str]) -> bool:
    web = root / 'chronicle-web'
    if not (web / 'package.json').is_file():
        return True
    # Frozen first: when package.json and bun.lock agree there is nothing to do.
    if sandbox(root, scratch, 'chronicle-web', ['bun', 'install', '--frozen-lockfile', '--ignore-scripts', '--dry-run'],
               (), changed):
        return True
    return sandbox(root, scratch, 'chronicle-web', ['bun', 'install', '--ignore-scripts', '--lockfile-only'],
                   ('bun.lock',), changed)


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(['git', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', '-C', str(root),
                           *args], capture_output=True, text=True, check=False)


def changed_against(root: Path, base: str | None, pattern: re.Pattern) -> bool:
    if base is None:
        return True
    return any(pattern.match(path) for path in git(root, 'diff', '--name-only', base).stdout.splitlines())


def refresh_os_packages(root: Path, base: str | None, changed: list[str]) -> bool:
    """Resolve OS-package pins when their stage changes base images, or on an explicit refresh."""
    def package_stages(text: str) -> list[tuple[str, str | None]]:
        return [(call.helper, call.stage_from) for call in os_packages.helper_calls(text)]

    paths = (git(root, 'diff', '--name-only', base).stdout if base else git(root, 'ls-files').stdout).splitlines()
    chosen = []
    for rel in paths:
        path = root / rel
        if 'Dockerfile' not in path.name or not path.is_file() or path.is_symlink():
            continue
        text = path.read_text()
        stages = package_stages(text)
        if not stages:
            continue
        before = git(root, 'show', f'{base}:{rel}').stdout if base else ''
        if base and package_stages(before) == stages:
            continue
        chosen.append(rel)
    if not chosen:
        return True
    args = [sys.executable, '-I', str(OS_PINS), '--root', str(root)]
    for rel in chosen:
        args += ['--dockerfile', rel]
    print('+ ' + ' '.join(args + ['--write']), flush=True)
    result = subprocess.run([*args, '--write'], stdout=subprocess.PIPE, text=True, check=False)
    for line in result.stdout.splitlines():
        if line.strip() and line.strip() not in changed:
            changed.append(line.strip())
    return result.returncode == 0


def gradle_inputs_changed(root: Path, base: str | None) -> bool:
    return changed_against(root, base, GRADLE_INPUTS)


def regenerate_gradle(root: Path, scratch: Path, changed: list[str]) -> bool:
    outputs = ('gradle/verification-metadata.xml', *(f'{p}/gradle.lockfile' for p in GRADLE_PROJECTS))
    # resolveVerificationPoms (POM_INIT) records the POMs Dependency-Check and the CycloneDX BOM fetch.
    tasks = [task for project in GRADLE_PROJECTS
             for task in (f':{project}:dependencies', f':{project}:resolveVerificationPoms')]
    return sandbox(root, scratch, '', ['./gradlew', '--no-daemon', '--console=plain', '--init-script', POM_INIT,
                                       '--write-locks', '--write-verification-metadata', 'sha256',
                                       'buildEnvironment', *tasks],
                   outputs, changed, image='jdk')


def remove_tree(path: Path) -> None:
    """Remove a directory a sandboxed step filled; a copy of the Go module cache has read-only directories."""
    if not path.exists():
        return
    for current, directories, _files in os.walk(path):
        for name in directories:
            os.chmod(os.path.join(current, name), stat.S_IRWXU)
    shutil.rmtree(path)


def go_replacement_mounts(root: Path, scratch: Path, module: str) -> tuple[str, ...] | None:
    """The sandbox mounts for the absolute `replace` directories of module's go.mod; None when one cannot be made."""
    mounts = []
    for replaced, directory in ABSOLUTE_REPLACE.findall((root / module / 'go.mod').read_text()):
        source = GO_REPLACEMENTS.get((module, directory))
        if source is None or source.module != replaced:
            print(f'deps-regenerate: {module}/go.mod replaces {replaced} with {directory}, and GO_REPLACEMENTS '
                  'does not say how that directory is made', file=sys.stderr)
            return None
        version = re.search(rf'^ARG {re.escape(source.version_arg)}=(\S+)$', (root / source.dockerfile).read_text(), re.MULTILINE)
        if version is None:
            print(f'deps-regenerate: {source.dockerfile} has no ARG {source.version_arg}', file=sys.stderr)
            return None
        work = scratch / f"{module.replace('/', '_')}_replace_{directory.strip('/').replace('/', '_')}"
        remove_tree(work)
        work.mkdir(parents=True)
        shutil.copyfile(root / source.patch, work / 'replacement.patch')
        made = run_sandbox(work, ['sh', '-ec', GO_REPLACEMENT_SCRIPT, 'sh', f'{replaced}@{version.group(1)}'],
                           image='go', network='gomodules')
        if not made or not (work / 'tree' / 'go.mod').is_file():
            print(f'deps-regenerate: could not make {directory} for {module} from {replaced}@{version.group(1)}',
                  file=sys.stderr)
            return None
        mounts.append(f'{work}/tree:{directory}:ro')
    return tuple(mounts)


def tidy_go(root: Path, scratch: Path, base: str | None, changed: list[str]) -> bool:
    """go mod tidy for each Go module whose go.mod or go.sum changed (Renovate edits go.mod only)."""
    ok = True
    for module in GO_MODULES:
        if not (root / module / 'go.mod').is_file():
            continue
        if not changed_against(root, base, re.compile(rf'^{re.escape(module)}/go\.(mod|sum)$')):
            continue
        mounts = go_replacement_mounts(root, scratch, module)
        if mounts is None:
            ok = False
            continue
        ok = sandbox(root, scratch, module, ['go', 'mod', 'tidy'], ('go.mod', 'go.sum'), changed, image='go',
                     network='gomodules', mounts=mounts) and ok
    return ok


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--base', help='regenerate Gradle and Go state only when their inputs differ from this ref')
    parser.add_argument('--scratch', type=Path,
                        default=Path(os.environ.get('XDG_CACHE_HOME', Path.home() / '.cache')) / 'chronicle-deps-regenerate',
                        help='where the sandboxed steps get their copies of the tree')
    parser.add_argument('--skip-gradle', action='store_true')
    args = parser.parse_args(argv)
    root = args.root.resolve()
    scratch = args.scratch.resolve()
    changed: list[str] = []
    sync_bun(root, changed)
    ok = update_wrapper(root, scratch, changed)
    sync_wrapper(root, changed)
    sync_postgres(root, changed)
    sync_selfhost_images(root, changed)
    ok = relock_web(root, scratch, changed) and ok
    ok = tidy_go(root, scratch, args.base, changed) and ok
    ok = refresh_os_packages(root, args.base, changed) and ok
    if not args.skip_gradle and gradle_inputs_changed(root, args.base):
        ok = regenerate_gradle(root, scratch, changed) and ok
    for path in changed:
        print(f'regenerated {path}')
    print(f'deps-regenerate: {len(changed)} file(s) changed, {"ok" if ok else "FAILED"}')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

"""Release inventory, ownership and deployment operations."""

from pathlib import Path, PurePosixPath
import gzip
import fcntl
import json
import os
import re
import shutil
import shlex
import subprocess
from typing import NamedTuple

from .reconcile import RECOVERY_FILE, UPGRADE_LOCK

from .common import DEFAULT_MIN_FREE_DISK_GIB, after_compose, before_compose, require, run, same_path
from . import envfile
from .dump import backup_release_header, CATALOG_GATE_SQL, DUMP_EXCLUDE_OPTIONS, file_sha256, validate_dump, installed_backup_version
from .receipts import write_text


def free_disk_floor(settings):
    # Same precedence as need_env: .env, then the inherited environment, then DEFAULT_MIN_FREE_DISK_GIB. Empty is unset.
    return envfile.value(settings, "MIN_FREE_DISK_GIB") or os.environ.get("MIN_FREE_DISK_GIB") or str(DEFAULT_MIN_FREE_DISK_GIB)


def record_source_images(values):
    path = Path('.env')
    from .images import SOURCE_IMAGES
    required = {image.variable for image in SOURCE_IMAGES if not image.overlay}
    text = envfile.set_env_values(path.read_text(encoding='utf-8'),
                                  {key: pin for key, pin in values.items() if key in required}, require_existing=True)
    text = envfile.set_env_values(text, {key: pin for key, pin in values.items() if key not in required}, require_existing=False)
    write_text(path, text)


version_re = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
revision_re = re.compile(r"^[0-9a-f]{40}$")
digest_re = re.compile(r"^[0-9a-f]{64}$")
RELEASE_KEEP_COUNT = 3
UPDATE_DIRECTORY_PREFIX = "chronicle-update-"
RELEASE_SIGNER = "chronicle-release"
UPDATE_AVAILABLE_EXIT = 3
PUBLICATION_FLOOR = "2026.10.18"
UPGRADE_FROM_MINIMUM = "2026.12.20"
UPGRADE_FLOOR_KEY = "upgrade_from_minimum"
# The platform every first-party release image is built for (scripts/publish-images.sh release_platform,
# toolchain-manifest.yaml release_platform). Manifests since 2026.11.12 record it; earlier releases were
# linux/amd64 too, so a manifest without the key means linux/amd64.
RELEASE_PLATFORM = "linux/amd64"
PLATFORM_KEY = "platform"
platform_re = re.compile(r"^linux/[a-z0-9]+(?:/v[0-9]+)?$")


def manifest_platform(manifest):
    """The OS/architecture a release's images run on, from its manifest."""
    return manifest.get(PLATFORM_KEY, RELEASE_PLATFORM)
ANDROID_COMPATIBILITY = dict(minimum_version_code=106, version_name="2026.12.20-internal.open.1", play_track="internal")
MIGRATIONS_KEY = "migrations"
FRESH_INSTALL_REQUIRED = "fresh install required for pre-reset releases; see docs/UPGRADE-ROLLBACK.md"
OWNER_FILE = ".chronicle-owner"
# Updates since 2026.11.12 install each release at <root>/chronicle-releases/<version>/.
RELEASES_DIRECTORY = "chronicle-releases"
# The operator's original selfhost/ directory, recorded at the first update this release commits.
FRONT_DOOR_FILE = ".chronicle-front-door"
FRONT_DOOR_MARKER = "# chronicle-front-door"
# The front door's own launcher, kept so that release can run again after a rollback to it.
RELEASED_LAUNCHER = "chronicle.release"
FRONT_DOOR = """#!/bin/bash
{header}
set -eu
owner_file={owner_file}
releases={releases}
{gate}
owner=
if [[ -f "$owner_file" && ! -L "$owner_file" ]]; then
  owner=$(<"$owner_file") || owner=
fi
{owner_dispatch}
if [[ "$owner" != /* || "$owner" == *$'\\n'* || ! -f "$owner/chronicle" || -L "$owner/chronicle" ||
      ! -x "$owner/chronicle" || "$owner/chronicle" -ef "$0" ]]; then
  # Never guess: an older release run against a newer stack starts the wrong configuration.
  # Plain operator text (chronicle_ops/ui.py layout); Python may not run here.
  {{
    echo "▲  ACTION NEEDED"
    echo "Chronicle cannot tell which installed version runs this installation"
    echo
    if [ -z "$owner" ]; then
      echo "To run Chronicle commands, you need the record of the version in use, $owner_file. The record is missing or unreadable."
    else
      echo "To run Chronicle commands, you need the version in use. The record $owner_file names $owner, where Chronicle cannot find the running version."
    fi
    echo
    echo "What to do now:"
    echo "  1. Run the update from the version that last ran this installation. The installed versions are:"
    for release in "$releases"/chronicle-selfhost-*/selfhost "$releases"/{release_store}/*/chronicle-selfhost-*/selfhost; do
      if [[ -f "$release/chronicle" && -x "$release/chronicle" ]]; then
        printf '       %q update\\n' "$release/chronicle"
      fi
    done
    echo
    echo "Why this matters:"
    echo "  - Why Chronicle stopped: An earlier version run against a newer installation could start the wrong settings."
    echo
    echo "Details: no release owns this deployment: $owner_file is ${{owner:+stale (}}${{owner:-missing}}${{owner:+)}}."
  }} >&2
  exit 1
fi
cd "$owner"
exec "$owner/chronicle" ${{1+"$@"}}
"""


def owner_forwarder(state, root, header, *, gate="", owner_dispatch=""):
    return FRONT_DOOR.format(header=header, owner_file=shlex.quote(str(Path(state) / OWNER_FILE)),
                             releases=shlex.quote(str(root)), release_store=RELEASES_DIRECTORY,
                             gate=gate, owner_dispatch=owner_dispatch)


def releases_root(selfhost):
    """The directory that holds the installed bundle, chronicle-update-* staging (2026.11.2's
    updater) and chronicle-releases/<version>/ (this one)."""
    parent = Path(selfhost).parent.parent
    while True:
        if parent.name.startswith(UPDATE_DIRECTORY_PREFIX):
            parent = parent.parent
        elif parent.parent.name == RELEASES_DIRECTORY:
            parent = parent.parent.parent
        else:
            return parent


def is_staging_directory(path):
    path = Path(path)
    return path.name.startswith(UPDATE_DIRECTORY_PREFIX) or path.parent.name == RELEASES_DIRECTORY


def is_front_door(launcher):
    try:
        with open(launcher, "rb") as handle:
            return FRONT_DOOR_MARKER.encode() in handle.read(512)
    except OSError:
        return False


def front_door_target(previous, state):
    """The directory whose ./chronicle the operator runs: the recorded front door while it still
    holds a launcher, else the release this update replaces (the first update, or a front door the
    operator moved or deleted; the record is rewritten when the update installs it)."""
    from .common import warn
    record = Path(state) / FRONT_DOOR_FILE
    require(not record.is_symlink(), "unsafe front door record")
    if record.is_file():
        front = Path(record.read_text().strip())
        if front.is_absolute() and (front / "chronicle").is_file():
            return front.resolve()
        warn("release.front-door-moved", front=front, previous=Path(previous).resolve())
    return Path(previous).resolve()


def install_front_door(front, state):
    """Make front/chronicle forward to the owning release and record front as the front door.
    Idempotent, so a resumed committed update installs it again."""
    state, front = Path(state).resolve(), Path(front).resolve()
    record = state / FRONT_DOOR_FILE
    require(not record.is_symlink(), "unsafe front door record")
    launcher, released = front / "chronicle", front / RELEASED_LAUNCHER
    forwarder = owner_forwarder(state, releases_root(front), FRONT_DOOR_MARKER, owner_dispatch=f'''\
here=$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd -P)
if [[ "$owner" == "$here" ]]; then
  exec "$here/{RELEASED_LAUNCHER}" ${{1+"$@"}}
fi''')
    if not is_front_door(launcher):
        require(launcher.is_file() and not launcher.is_symlink(), f"no launcher to forward from in {front}")
        if not os.path.lexists(released):
            staged = released.with_name("." + RELEASED_LAUNCHER + ".partial")
            shutil.copy2(launcher, staged)
            os.replace(staged, released)
    if not is_front_door(launcher) or launcher.read_text() != forwarder:
        staged = launcher.with_name(".chronicle.front-door.partial")
        staged.write_text(forwarder)
        staged.chmod(0o755)
        os.replace(staged, launcher)
    if not record.is_file() or record.read_text().strip() != str(front):
        write_text(record, str(front) + "\n")
        record.chmod(0o644)
    return front


def edited_front_door_env(directory, state=None):
    """The front door's .env when it was modified after directory's .env, else None. After an update
    that file is kept only for a rollback to its release, so an edit there changes nothing. Compares
    modification times only: both files hold secrets. Without state, directory's .env is read for the
    state location alone; the front door's .env is never read."""
    try:
        active = Path(directory) / ".env"
        if state is None:
            if active.is_symlink() or not active.is_file():
                return None
            state = Path(directory) / (envfile.value(envfile.read_env(active), "CHRONICLE_STATE_DIR", ".") or ".")
        record = Path(state) / FRONT_DOOR_FILE
        if record.is_symlink() or not record.is_file():
            return None
        front = Path(record.read_text().strip())
        if not front.is_absolute() or same_path(front, directory):
            return None
        edited = front / ".env"
        if edited.is_symlink() or not edited.is_file():
            return None
        return edited if edited.stat().st_mtime_ns > active.stat().st_mtime_ns else None
    except (OSError, ValueError, RuntimeError):
        return None


def current_owner(state):
    """The release directory .chronicle-owner names, or None."""
    marker = Path(state) / OWNER_FILE
    require(not marker.is_symlink(), "unsafe release ownership marker")
    if not marker.is_file():
        return None
    text = marker.read_text().strip()
    return Path(text).resolve() if text and Path(text).is_absolute() else None


def transfer_deployment(owner, front, state):
    """The commit step's ownership: .chronicle-owner names owner (checked by reading it back) and
    front/chronicle forwards to it. Both are mandatory; a failure here fails the update."""
    set_current_owner(owner, state)
    require(current_owner(state) == Path(owner).resolve(), f"could not record {owner} as the owning release")
    return install_front_door(front, state)


def compose_projects():
    rows = json.loads(run(["docker", "compose", "ls", "--all", "--format", "json"],
                          capture=True, check=True).stdout)
    require(isinstance(rows, list), "invalid Compose project inventory")
    return rows


def foreign_project(directory, project):
    owners = {Path(directory).resolve()}
    for row in compose_projects():
        if row.get("Name") != project:
            continue
        configs = [path for path in (row.get("ConfigFiles") or "").split(",") if path]
        if configs and not any(Path(path).resolve().parent in owners for path in configs):
            return ",".join(configs)
    return ""


def set_current_owner(directory, state):
    marker = Path(state) / OWNER_FILE
    require(not marker.is_symlink(), "unsafe release ownership marker")
    write_text(marker, str(Path(directory).resolve()) + "\n")
    # Ownership is not secret; predecessors scan the state directory for unreadable files.
    marker.chmod(0o644)


def require_current_owner(directory, state, project, *, claim=True):
    directory, state = Path(directory).resolve(), Path(state).resolve()
    recovery = state / UPGRADE_LOCK / RECOVERY_FILE
    if recovery.is_file() and same_path(json.loads(recovery.read_text()).get("owner"), directory):
        return
    marker = state / OWNER_FILE
    require(not marker.is_symlink(), "unsafe release ownership marker")
    if marker.exists():
        owner = marker.read_text().strip()
        require(owner and Path(owner).is_absolute() and Path(owner).resolve() == directory,
                "release.superseded", owner=owner or marker,
                detail=f"this release was superseded; the active selfhost directory is {owner or marker}")
    foreign = foreign_project(directory, project)
    require(not foreign, "release.not-owner",
            detail=f"this release does not own the live Compose project {project} ({foreign})")
    if not marker.exists():
        script = state / "reconcile.sh"
        if script.exists():
            owner = next((shlex.split(line)[1] for line in script.read_text().splitlines()
                          if line.startswith("cd ")), None)
            require(owner is not None and Path(owner).resolve() == directory,
                    "release.superseded", owner=owner or script,
                    detail=f"this release was superseded; the active selfhost directory is {owner or script}")
        if claim:
            set_current_owner(directory, state)


def release_bundles(parent):
    """Every unpacked release bundle under parent, with its validated manifest."""
    bundles = []
    candidates = [*parent.glob("chronicle-selfhost-*"), *parent.glob(f"{UPDATE_DIRECTORY_PREFIX}*/chronicle-selfhost-*"),
                  *parent.glob(f"{RELEASES_DIRECTORY}/*/chronicle-selfhost-*")]
    for path in candidates:
        manifest = path / "release-manifest.json"
        if path.is_symlink() or not manifest.is_file():
            continue
        data = json.loads(manifest.read_text())
        version = data["release_version"]
        require(path.name == "chronicle-selfhost-" + version, "unexpected release directory name")
        require(all(isinstance(pin, str) and "@sha256:" in pin
                    and digest_re.fullmatch(pin.rsplit("@sha256:", 1)[1])
                    for pin in data.get("images", {}).values()), "invalid cleanup image pin")
        bundles.append((parse_version(version, manifest), path, data))
    return bundles


def protected_releases(bundles, state, active, rollback_target):
    """Bundles cleanup must keep: active, rollback and recovery owners, state holders, live Compose
    projects, and the newest RELEASE_KEEP_COUNT."""
    protected = {active}
    front_door = state / FRONT_DOOR_FILE
    if front_door.is_file() and not front_door.is_symlink():
        protected.add(Path(front_door.read_text().strip()).resolve().parent)  # where the operator runs ./chronicle
    if rollback_target is not None:
        protected.add(Path(rollback_target).resolve())
    marker = state / UPGRADE_LOCK / RECOVERY_FILE
    if marker.exists():
        protected.add(Path(json.loads(marker.read_text())["owner"]).resolve().parent)
    protected.update(path for _, path, _ in bundles if path == state or path in state.parents)
    live_directories = {Path(config).resolve().parent for row in compose_projects()
                        for config in (row.get("ConfigFiles") or "").split(",") if config}
    for _, path, _ in bundles:
        host = path / "selfhost"
        if (os.path.lexists(host / ".env") or any(os.path.lexists(host / name) and
                (not (host / name).is_dir() or any((host / name).iterdir()))
                for name in ("backups", "tls", "operator-receipts", "upgrade-receipts"))
                or any(directory == path or path in directory.parents for directory in live_directories)):
            protected.add(path)
            from . import ui
            ui.show("cleanup.keeping", path=path)
    # Interrupted stagings leave <version>.<n> copies of one release: the newest distinct versions
    # are kept, each counted once, by a copy already kept for another reason or its first staging.
    copies: dict = {}
    for key, path, data in bundles:
        repeated = path.parent.parent.name == RELEASES_DIRECTORY and path.parent.name != data["release_version"]
        copies.setdefault(key, []).append((repeated, str(path), path))
    for key in sorted(copies, reverse=True)[:RELEASE_KEEP_COUNT]:
        if not any(path in protected for _, _, path in copies[key]):
            protected.add(min(copies[key])[2])
    return protected


def retained_image_pins(bundles, owners):
    """Image pins the owning bundles' manifests and deployment settings still reference."""
    retained = {pin for _, path, data in bundles if path in owners for pin in data.get("images", {}).values()}
    for owner in owners:
        env = owner / "selfhost" / ".env"
        if env.is_file() and not env.is_symlink():
            settings = envfile.read_env(env)
            retained.update(envfile.value(settings, key) for key in settings if key.endswith("_IMAGE"))
    return retained


def cleanup_releases(parent, state, apply=False, rollback_target=None):
    parent, state, active = Path(parent).resolve(), Path(state).resolve(), Path.cwd().resolve().parent
    owner = state / OWNER_FILE
    if owner.is_file() and not owner.is_symlink():
        active = Path(owner.read_text().strip()).resolve().parent
    bundles = release_bundles(parent)
    protected = protected_releases(bundles, state, active, rollback_target)
    from . import ui
    bundles.sort(key=lambda row: row[0], reverse=True)
    retained_images = retained_image_pins(bundles, protected)
    listed = 0
    for _, path, data in bundles:
        if path in protected:
            continue
        listed += 1
        ui.show("cleanup.removing" if apply else "cleanup.would-remove", path=path)
        if apply:
            shutil.rmtree(path)
            for suffix in (".tar.gz", ".tar.gz.sha256", ".tar.gz.sha256.sig", ".tar.gz.sha256.slh-dsa"):
                path.with_name(path.name + suffix).unlink(missing_ok=True)
            wrapper = path.parent
            if is_staging_directory(wrapper) and not any(wrapper.iterdir()):
                wrapper.rmdir()
    obsolete_images = {pin for _, _, data in bundles for pin in data.get("images", {}).values()} - retained_images
    for pin in sorted(obsolete_images):
        listed += 1
        ui.show("cleanup.removing-image" if apply else "cleanup.would-remove-image", pin=pin)
        if apply:
            # Docker refuses removal while any container still references the image.
            run(["docker", "image", "rm", "--", pin], quiet=True, timeout=60)
    if not apply:
        if listed:
            ui.show("cleanup.review", count=RELEASE_KEEP_COUNT, releases=shlex.quote(str(parent)))
        else:
            ui.show("cleanup.nothing", releases=parent)



def parse_version(version, manifest_path):
    match = version_re.fullmatch(version)
    if not match:
        raise ValueError(f"invalid release version in {manifest_path}: {version!r}")
    prerelease = match.group(4)
    pre_key: tuple
    if prerelease is None:
        pre_key = (1,)
    else:
        identifiers: list[tuple[int, int | str]] = []
        for part in prerelease.split("."):
            if part.isdigit():
                if len(part) > 1 and part.startswith("0"):
                    raise ValueError(
                        f"invalid numeric prerelease identifier in {manifest_path}: {part!r}"
                    )
                identifiers.append((0, int(part)))
            else:
                identifiers.append((1, part))
        pre_key = (0, *identifiers)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)), pre_key)


def require_upgrade(current, candidate):
    current_key = parse_version(current, "current release")
    floor = parse_version(candidate.get(UPGRADE_FLOOR_KEY, ""), "upgrade floor")
    require(current_key >= max(floor, parse_version(UPGRADE_FROM_MINIMUM, "reset floor")),
            "update.fresh-install-required", selfhost=Path.cwd(), detail=FRESH_INSTALL_REQUIRED)
    require(current_key <= parse_version(candidate["release_version"], "candidate release"),
            "update.downgrade-refused", selfhost=Path.cwd(),
            detail="downgrade refused; use guarded rollback with its pre-update dump")


def require_release_files(bundle, manifest_path, files, *, installed=False):
    """Verify every listed file. For an installed release (installed=True) a file the operator
    edited or removed is returned as (relative path, path or None) instead of refused."""
    edits = []
    for relative_text, expected in sorted(files.items()):
        if not isinstance(relative_text, str) or not isinstance(expected, str):
            raise ValueError(f"malformed file inventory entry in {manifest_path}")
        relative = PurePosixPath(relative_text)
        if relative.is_absolute() or ".." in relative.parts or relative.as_posix() != relative_text:
            raise ValueError(f"unsafe file path in {manifest_path}: {relative_text!r}")
        if not digest_re.fullmatch(expected):
            raise ValueError(f"invalid checksum for {relative_text} in {manifest_path}")
        candidate = bundle.joinpath(*relative.parts)
        if not candidate.is_file() or candidate.is_symlink():
            if installed:
                edits.append((relative_text, None))
                continue
            raise ValueError(f"release file is missing or unsafe: {candidate}")
        actual = file_sha256(candidate)
        if actual != expected:
            if installed:
                edits.append((relative_text, candidate))
                continue
            raise ValueError(
                f"release file checksum mismatch: {candidate} (expected {expected}, got {actual})"
            )
    return edits



LOCAL_EDITS_DIR = "local-edits"


def preserve_local_edits(previous_bundle, manifest, candidate_bundle, state):
    """Keep what the operator changed in the installed bundle: the update replaces the bundle, so
    each edited file is copied into the private state with a diff against the new release's copy."""
    import difflib
    from .common import warn
    from .receipts import write_bytes
    version = manifest["release_version"]
    target = Path(state) / LOCAL_EDITS_DIR / version
    found = require_release_files(previous_bundle, previous_bundle / "release-manifest.json", manifest["files"], installed=True)
    edits = []
    for relative, path in found:
        if relative == "selfhost/chronicle" and path is not None and is_front_door(path):
            # The front door forwarder is ours; the release's own launcher is kept beside it.
            path = path.with_name(RELEASED_LAUNCHER)
            if not path.is_file() or path.is_symlink():
                path = None
            elif file_sha256(path) == manifest["files"][relative]:
                continue
        edits.append((relative, path))
    for relative, path in edits:
        if path is None:
            warn("release.local-file-missing", relative=relative, previous=previous_bundle)
            continue
        replacement = Path(candidate_bundle).joinpath(*PurePosixPath(relative).parts)
        kept = target.joinpath(*PurePosixPath(relative).parts)
        kept.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        content = path.read_bytes()
        write_bytes(kept, content)
        if relative == "selfhost/caddy/download-app/chronicle.apk":
            candidate_digest = file_sha256(replacement) if replacement.is_file() else "absent"
            diff = f"Released APK SHA-256: {candidate_digest}\nEdited APK SHA-256: {file_sha256(kept)}\n"
        else:
            edited = content.decode("utf-8", errors="replace")
            released = replacement.read_bytes().decode("utf-8", errors="replace") if replacement.is_file() else ""
            diff = "".join(difflib.unified_diff(
                released.splitlines(keepends=True), edited.splitlines(keepends=True),
                fromfile=f"{Path(candidate_bundle).name}/{relative}", tofile=f"edited {version}/{relative}"))
        write_text(kept.with_name(kept.name + ".diff"), diff)
        warn("release.local-edit-kept", relative=relative, previous=previous_bundle, kept=kept.parent)
    return edits


def require_exact_inventory(bundle, manifest_path, files):
    actual_files = set()
    for entry in bundle.rglob("*"):
        if entry.is_symlink():
            raise ValueError(f"unsafe symlink in new release: {entry}")
        if entry.is_file():
            relative = entry.relative_to(bundle).as_posix()
            if relative != "release-manifest.json":
                actual_files.add(relative)
        elif not entry.is_dir():
            raise ValueError(f"unsupported file type in new release: {entry}")
    inventory_files = set(files)
    if actual_files != inventory_files:
        unlisted = sorted(actual_files - inventory_files)
        absent = sorted(inventory_files - actual_files)
        details = []
        if unlisted:
            details.append("unlisted files: " + ", ".join(unlisted[:10]))
        if absent:
            details.append("missing files: " + ", ".join(absent[:10]))
        raise ValueError(
            f"new release file inventory is not exact in {manifest_path}: "
            + "; ".join(details)
        )



def require_migration_inventory(manifest):
    migrations = manifest.get(MIGRATIONS_KEY)
    require(isinstance(migrations, dict) and bool(migrations) and all(
        isinstance(name, str) and not PurePosixPath(name).is_absolute() and '..' not in PurePosixPath(name).parts
        and PurePosixPath(name).as_posix() == name
        and re.fullmatch(r'V[0-9][0-9_]*__[^/]+\.sql', PurePosixPath(name).name)
        and isinstance(digest, str) and digest_re.fullmatch(digest) for name, digest in migrations.items()),
        'release manifest requires versioned migration hashes')


class ReleaseManifest(NamedTuple):
    manifest: dict
    version_key: tuple


def read_manifest(path, require_upgrade_script, *, discovery=False, installed=False):
    manifest_path = Path(path)
    bundle = manifest_path.parent
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError(f"release manifest is missing or unsafe: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 1:
        raise ValueError(f"unsupported release manifest schema in {manifest_path}")
    parse_version(manifest.get(UPGRADE_FLOOR_KEY, ''), manifest_path)
    require_migration_inventory(manifest)
    version = manifest.get("release_version", "")
    version_key = parse_version(version, manifest_path)
    revision = manifest.get("source_revision", "")
    if not revision_re.fullmatch(revision):
        raise ValueError(f"invalid source revision in {manifest_path}")
    platform = manifest_platform(manifest)
    if not isinstance(platform, str) or not platform_re.fullmatch(platform):
        raise ValueError(f"invalid release platform {platform!r} in {manifest_path}")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError(f"release manifest has no file inventory: {manifest_path}")
    required = {
        "selfhost/.env.example",
        "selfhost/chronicle",
        "selfhost/docker-compose.yml",
        "selfhost/restore.sh",
    }
    if discovery:
        required = {'selfhost/chronicle'}
    if require_upgrade_script and not discovery:
        required.update(
            {
                "selfhost/network-subnet.py",
                "selfhost/rotate-secret.sh",
                "selfhost/docs/DEPLOYMENT-COMPATIBILITY.md",
                "selfhost/docs/SECRET-ROTATION.md",
                "selfhost/docs/UNINSTALL-DATA-DELETION.md",
            }
        )
    missing = sorted(required - set(files))
    if missing:
        raise ValueError(
            f"release manifest omits required files in {manifest_path}: {', '.join(missing)}"
        )
    require_release_files(bundle, manifest_path, files, installed=installed)
    if require_upgrade_script:
        require_exact_inventory(bundle, manifest_path, files)
    if discovery:
        return ReleaseManifest(manifest, version_key)

    settings = envfile.read_env(bundle / "selfhost" / ".env.example")
    env = {key: envfile.value(settings, key) for key in settings}
    if env.get("RELEASE_VERSION") != version:
        raise ValueError(
            f"manifest version does not match selfhost/.env.example in {manifest_path}"
        )
    images = manifest.get("images")
    from .images import IMAGE_INPUTS_KEY, SOURCE_IMAGES
    expected_images = {image.component: env.get(image.variable) for image in SOURCE_IMAGES}
    if (not isinstance(images, dict) or not images or not expected_images.items() <= images.items()
            or any(not isinstance(pin, str) or not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", pin) for pin in images.values())):
        raise ValueError(
            f"manifest image inventory does not match selfhost/.env.example in {manifest_path}"
        )
    inputs = manifest.get(IMAGE_INPUTS_KEY)
    require(isinstance(inputs, dict) and bool(inputs) and set(inputs) == set(expected_images)
            and all(isinstance(tree, str) and revision_re.fullmatch(tree) for tree in inputs.values())
            and len(set(inputs.values())) == 1, 'first-party images require one immutable source inputs tree')
    # Before anything is pulled: each first-party digest must carry the release's cosign signature and
    # provenance (releases from before 2026.11.12 ship none and pass unchanged).
    from .image_signatures import verify_release_images
    verify_release_images(bundle, manifest)
    return ReleaseManifest(manifest, version_key)


def release_command(directory, project, names):
    files = [directory / name for name in names]
    environment = os.environ.copy()
    env_file = directory / ".env"
    for path in [env_file, *files]:
        require(path.is_file() and not path.is_symlink(),
                f"validated Compose file is missing or unsafe: {path}")
        text = path.read_text()
        keys = re.findall(r"^\s*#?\s*([A-Z][A-Z0-9_]*)=", text, re.M)
        keys += re.findall(r"\$\{([A-Z][A-Z0-9_]*)", text)
        for key in keys:
            environment.pop(key, None)
    environment = {key: val for key, val in environment.items() if not key.startswith("COMPOSE_")}
    environment.update(CHRONICLE_HOST_UID=str(os.getuid()), CHRONICLE_HOST_GID=str(os.getgid()))
    from .egress import ALERT_EGRESS_ENV, environment_alert_egress
    from .services import cadvisor_view
    environment[ALERT_EGRESS_ENV] = environment_alert_egress(env_file)
    environment["CHRONICLE_CADVISOR_VIEW"] = cadvisor_view()
    return (["docker", "compose", "--env-file", str(env_file), "--project-name", project,
             *[arg for path in files for arg in ("-f", str(path))]], environment)


CERTIFICATE_MARKER = Path("tls") / ".applied-certificates"


def certificate_digest(state):
    """`sha256sum` lines for the certificates services load at start (the marker's format since 2026.9)."""
    lines = []
    for path in (Path(state) / "tls").rglob("*"):
        if path.is_symlink() or not path.is_file() or not (path.name.endswith("cert.pem") or path.suffix in (".crt", ".sha256")):
            continue
        try:
            lines.append(f"{file_sha256(path)}  {path}")
        except OSError:
            continue  # sha256sum skipped unreadable files too; services cannot load them either.
    return "\n".join(sorted(lines))


def certificates_changed(state, current):
    """Whether `current` differs in content from the digest recorded by the last verified start."""
    try:
        recorded = (Path(state) / CERTIFICATE_MARKER).read_text(encoding="utf-8")
    except OSError:
        return True
    # Hashes only: the same certificates under a differently spelled state path are still loaded.
    hashes = lambda digest: sorted(line.split()[0] for line in digest.splitlines() if line.strip())
    return hashes(recorded) != hashes(current)


def record_applied_certificates(state, digest):
    """Records the certificates a verified start loaded, so the next `up` does not recreate services."""
    write_text(Path(state) / CERTIFICATE_MARKER, digest)


def compose_release(directory, project, names, *args, **kwargs):
    command, environment = release_command(directory, project, names)
    volumes = before_compose(project, args)
    try:
        return run([*command, *args], cwd=directory, env=environment, **kwargs)
    finally:
        after_compose(project, volumes)


def postgres_major(version_text, image):
    match = re.search(r"PostgreSQL\)?\s+([0-9]+)", version_text)
    if match is None:
        raise ValueError(f"could not parse the PostgreSQL version in {image}")
    return int(match[1])


def postgres_sql(container, query):
    result = run(["docker", "exec", "-i", container, "/bin/bash", "-ceu",
                  'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" exec psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 '
                  '-U "${POSTGRES_USER:-chronicle_owner}" -d "${POSTGRES_DB:-chronicle}" -tAq -f -'],
                 capture=True, check=True, input=query, timeout=30)
    return result.stdout.strip()


def require_rollback_layout(container, expected_id):
    """V17 archive erasures are not covered by the same-major rollback checkpoint."""
    result = postgres_sql(container, """
        SELECT system_identifier::text,
               pg_catalog.to_regnamespace('chronicle_v17') IS NOT NULL
               OR pg_catalog.to_regclass('public.v17_record_identity') IS NOT NULL
        FROM pg_catalog.pg_control_system()
    """)
    require(result in (f'{expected_id}|t', f'{expected_id}|f'),
            'Cannot verify the PostgreSQL cluster for the rollback backup')
    require(result == f'{expected_id}|f',
            'Update or repair stopped before shutdown. Rollback cannot yet verify that erased records '
            'in the converted V17 archive stay erased. Keep the current release and its backups.')


# Run inside the enrolled container. Keep the checked session open until pg_dump
# has imported its snapshot and finished, as restore.sh does for its safety dump.
ROLLBACK_DUMP = r'''
[[ "$1" =~ ^[1-9][0-9]{0,19}$ ]] || exit 1
export PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" PGHOSTADDR=127.0.0.1
connection=(-h 127.0.0.1 -U "${POSTGRES_USER:-chronicle_owner}" -d "${POSTGRES_DB:-chronicle}")
coproc {
  psql -XqAt -v ON_ERROR_STOP=1 "${connection[@]}" \
    -c "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL idle_in_transaction_session_timeout = 0;
        DO \$\$ BEGIN
          IF (SELECT system_identifier::text FROM pg_catalog.pg_control_system()) IS DISTINCT FROM '$1'
          THEN RAISE EXCEPTION 'upgrade backup target changed'; END IF;
        END \$\$;" \
    -c ''' + shlex.quote(CATALOG_GATE_SQL) + r''' \
    -c 'SELECT pg_catalog.pg_export_snapshot()' -f -
}
exporter=$COPROC_PID
IFS= read -r snapshot <&"${COPROC[0]}"
[[ "$snapshot" =~ ^[0-9A-Fa-f]+-[0-9A-Fa-f]+-[0-9]+$ ]] || exit 1
pg_dump "${connection[@]}" --snapshot="$snapshot" --no-owner ''' + shlex.join(DUMP_EXCLUDE_OPTIONS) + r'''
printf 'ROLLBACK;\n\\q\n' >&"${COPROC[1]}"
wait "$exporter"
'''


def rollback_dump(command, path, **kwargs):
    with path.open("xb") as output:
        path.chmod(0o600)
        fcntl.flock(output, fcntl.LOCK_EX)
        with subprocess.Popen(command, stdout=subprocess.PIPE, **kwargs) as dump:
            if dump.stdout is None:  # stdout=PIPE always opens it
                raise ValueError("database dump has no output pipe")
            try:
                with gzip.GzipFile(fileobj=output, mode="wb") as compressed:
                    version = kwargs.get('env', {}).get('RELEASE_VERSION') or installed_backup_version(Path(__file__).resolve().parents[1])
                    compressed.write(backup_release_header(version))
                    shutil.copyfileobj(dump.stdout, compressed)
                require(dump.wait() == 0, "database dump failed")
            finally:
                dump.stdout.close()
                if dump.poll() is None:
                    dump.terminate()
            dump.wait()
        output.flush()
        os.fsync(output.fileno())
    validate_dump(path)
    return file_sha256(path)

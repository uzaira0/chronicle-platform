"""Install the command that forwards to the release recorded in deployment state."""

import os
from pathlib import Path
import shlex
from shutil import which
import stat
import subprocess
import sys

from . import ui
from .common import acquire_operation_lock, release_operation_lock, require
from .reconcile import check_mutations
from .release import OWNER_FILE, current_owner, owner_forwarder, releases_root, require_current_owner


PATH_COMMAND = Path("/usr/local/bin/chronicle")
HEADER = "# chronicle-path-command"
MAX_COMMAND_BYTES = 16_384

# link(2) publishes a new command without replacing a destination that appeared
# since the check, even if two installations have different operation locks.
PUBLISH = '''\
set -eu
PATH=/usr/bin:/bin
target=$1
stage=$(mktemp -d "${target%/*}/.chronicle-path.XXXXXXXX")
trap 'rm -f "${stage:?}/source" "${stage:?}/command"; rmdir "${stage:?}"' EXIT
cat > "$stage/source"
install -m 0755 "$stage/source" "$stage/command"
link "$stage/command" "$target"
'''


def conflict(launcher, other):
    return ui.OperatorError("launcher.setup.command-other", launcher=launcher, other=other)


def existing_command(target, launcher):
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None, None
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
            info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o7022):
        raise conflict(launcher, "an unsafe file, link or directory")
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not os.path.samestat(info, os.fstat(handle.fileno())):
            raise conflict(launcher, "the entry changed during installation")
        return handle.read(MAX_COMMAND_BYTES + 1), stat.S_IMODE(info.st_mode)


def forwarder_content(state, directory, marker, uid):
    header = f"{HEADER}\n# operator-uid: {uid}\n# owner-file: {shlex.quote(str(marker))}"
    gate = f'''\
if [[ "$EUID" != {uid} ]]; then
  printf '%s\\n' 'Run chronicle from the account that installed it.' >&2
  exit 1
fi'''
    return header, owner_forwarder(state, releases_root(directory), header, gate=gate).encode()


def is_launcher(program):
    return program.is_file() and not program.is_symlink() and os.access(program, os.X_OK)


def operator_launcher(state, directory):
    """The copyable invocation for this installation, given the operator's current PATH."""
    try:
        owner = current_owner(state)
    except (OSError, ValueError):
        owner = None
    if owner is not None and not is_launcher(owner / "chronicle"):
        owner = None
    launcher = shlex.quote(str((owner or directory) / "chronicle"))
    if owner is not None and which("chronicle") == str(PATH_COMMAND):
        try:
            _, expected = forwarder_content(state, owner, state / OWNER_FILE, os.geteuid())
            if existing_command(PATH_COMMAND, launcher) == (expected, 0o755):
                return "chronicle"
        except (OSError, ValueError):
            pass
    return launcher


def install_forwarder(state, directory, *, previous=None, project=None):
    target, uid = PATH_COMMAND, os.geteuid()
    program = directory / "chronicle"
    launcher = shlex.quote(str(program))
    marker = state / OWNER_FILE
    require(all(char not in str(path) for path in (marker, program) for char in "\n\r"),
            "the Chronicle state and launcher paths must each fit on one line")
    require(is_launcher(program), "the active release needs a regular executable chronicle launcher")
    require(not os.path.lexists(marker) or marker.is_file() and not marker.is_symlink(),
            "unsafe release ownership marker")
    header, content = forwarder_content(state, directory, marker, uid)

    parent = target.parent
    if Path(os.path.realpath(parent)) != parent:
        raise conflict(launcher, "a link in the command folder path")
    for folder in (parent, *parent.parents):
        info = folder.stat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, uid) or
                info.st_mode & 0o022 and (folder == parent or not info.st_mode & stat.S_ISVTX)):
            raise conflict(launcher, "a command folder that other accounts can change")

    installed, mode = existing_command(target, launcher)
    if installed is not None and (len(installed) > MAX_COMMAND_BYTES or
                                  not installed.startswith(f"#!/bin/bash\n{header}\n".encode())):
        raise conflict(launcher, "another Chronicle installation" if HEADER.encode() in installed[:64]
                       else "a command Chronicle does not manage")
    if previous is None:
        try:
            require_current_owner(directory, state, project)
        except subprocess.SubprocessError as error:
            raise ui.OperatorError("launcher.setup.command-owner-unknown") from error
    elif installed is None and (previous / "chronicle_ops/path_command.py").is_file():
        return 0  # This installation already had the opportunity to add the command.
    require(current_owner(state) == directory, "the current release does not own this deployment")
    if installed == content and mode == 0o755:
        if previous is None:
            ui.show("launcher.setup.command-installed")
        return 0
    if installed is not None:
        raise ui.OperatorError("launcher.setup.command-stale", launcher=launcher)

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if previous is not None and installed is None and interactive:
        ui.show("launcher.setup.install-command")
        try:
            answer = input(ui.one_line("launcher.setup.install-prompt")).strip().lower()
        except EOFError:
            answer = "n"
        if answer not in ("", "y", "yes"):
            ui.show("launcher.setup.command-missing", launcher=launcher)
            return 0

    writable = os.access(parent, os.W_OK)
    if not writable and not interactive:
        ui.tell("launcher.setup.command-missing", launcher=launcher)
        return 1
    command = ["/bin/sh", "-c", PUBLISH, "chronicle-install", str(target)]
    if not writable:
        command[:0] = ["/usr/bin/sudo", "--"]
    try:
        subprocess.run(command, input=content, check=True, timeout=120 if not writable else 15,
                       env={"PATH": "/usr/bin:/bin"})
    except (OSError, subprocess.SubprocessError):
        ui.tell("launcher.setup.command-missing", launcher=launcher)
        return 1
    if existing_command(target, launcher) != (content, 0o755):
        ui.tell("launcher.setup.command-missing", launcher=launcher)
        return 1
    ui.show("launcher.setup.command-installed")
    return 0


def install_command(state, directory, project):
    state, directory = Path(state).resolve(), Path(directory).resolve()
    descriptor = acquire_operation_lock(state)
    try:
        check_mutations(state, directory)
        return install_forwarder(state, directory, project=project)
    finally:
        release_operation_lock(descriptor)


def install_after_update(previous, directory, state):
    """Best effort, after committing the update under its existing lock."""
    try:
        install_forwarder(state, directory, previous=previous)
    except ui.OperatorError as error:
        ui.report_error(error)
    except (OSError, ValueError) as error:
        ui.tell("launcher.setup.command-missing", launcher=shlex.quote(str(directory / "chronicle")))
        ui.tell("general.warning", detail=str(error))

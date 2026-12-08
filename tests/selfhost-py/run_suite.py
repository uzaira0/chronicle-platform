"""Run the operator suite with its selected package and fail on skipped checks."""
import importlib
import os
import shlex
import sys
import tempfile
import unittest
import uuid
from pathlib import Path


def canonical_temporary_directory():
    """Point TMPDIR at its real path, for this process and every child.

    On macOS the default TMPDIR is under /var, a symlink to /private/var. The operator code
    resolves paths (Path.cwd(), Path.resolve()) when it records and compares release, state
    and recovery directories, so a fixture built under the unresolved name never equals what
    the code records, and the comparison fails for a reason no deployment has."""
    real = os.path.realpath(tempfile.gettempdir())
    os.environ.update(TMPDIR=real, TMP=real, TEMP=real)
    tempfile.tempdir = real


def isolate_host_actions(directory):
    commands = directory / "bin"
    commands.mkdir()
    home = directory / "home"
    home.mkdir(mode=0o700)
    attempts = directory / "host-actions"
    # Read-only clock/service probes get the same result as on an unconfigured test host.
    for command, probe in {
        "crontab": "",
        "launchctl": "",
        "logger": "",
        "systemctl": 'case "${1:-}" in is-active|is-enabled) exit 1 ;; esac\n',
        "timedatectl": '[ "${1:-}" != show ] || exit 1\n',
    }.items():
        stub = commands / command
        stub.write_text('#!/bin/sh\n' + probe +
                        f"printf '%s\\n' {shlex.quote(command)} >> {shlex.quote(str(attempts))}\n"
                        f"printf '%s\\n' 'operator test refused host {command}' >&2\nexit 97\n")
        stub.chmod(0o700)

    # Keep Docker discovery and the existing Gradle and uv tool caches across HOME isolation.
    previous_home = Path.home()
    previous_cache = Path(os.environ.get("XDG_CACHE_HOME") or previous_home / ".cache")
    os.environ.setdefault("DOCKER_CONFIG", str(previous_home / ".docker"))
    os.environ.setdefault("GRADLE_USER_HOME", str(previous_home / ".gradle"))
    os.environ.setdefault("UV_CACHE_DIR", str(previous_cache / "uv"))
    os.environ.update(
        PATH=str(commands) + os.pathsep + os.environ.get("PATH", ""),
        HOME=str(home),
        XDG_CACHE_HOME=str(home / ".cache"),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_DATA_HOME=str(home / ".local/share"),
        XDG_STATE_HOME=str(home / ".local/state"),
        CHRONICLE_RECONCILE_ENABLED="false",
    )
    return attempts


ROOT = Path(__file__).resolve().parents[2]
# Inputs the suite reads from submodules: migrations (forward update, restore schemas) and the API
# sources (topology). Without them dozens of tests failed on missing files (RD-N2).
REQUIRED_SUBMODULE_INPUTS = {
    "chronicle-server": ("src/main/resources/db/migration",),
    "chronicle-api": ("src/main/kotlin",),
}


def missing_inputs(root):
    """(submodule, path) for every required submodule input that is not checked out under root."""
    return [(name, relative) for name, inputs in REQUIRED_SUBMODULE_INPUTS.items() for relative in inputs
            if not (Path(root) / name / relative).is_dir()]


def preflight_message(missing):
    names = ", ".join(sorted({name for name, _ in missing}))
    return (f"The operator suite reads files from the {names} submodule(s), which are not checked out "
            f"here. Link their pinned commits with git worktree add, or initialize the checkout's submodules.")


if __name__ == "__main__":
    missing = missing_inputs(ROOT)
    if missing:
        print(preflight_message(missing), file=sys.stderr)
        sys.exit(2)
    canonical_temporary_directory()
    if os.environ.get("JAVA_HOME"):
        java_bin = Path(os.environ["JAVA_HOME"]) / "bin"
        os.environ["PATH"] = str(java_bin) + os.pathsep + os.environ.get("PATH", "")
    with tempfile.TemporaryDirectory(prefix="operator-host-guard-") as directory:
        attempts = isolate_host_actions(Path(directory))
        # Bundle checks select a package through PYTHONPATH before tests can alter sys.path.
        importlib.import_module("chronicle_ops")
        from selfhost_fixture import FIXTURE_RUN_ENV, remove_fixture_images
        from fixture_ownership import own_fixture_run

        run = uuid.uuid4().hex[:12]
        os.environ[FIXTURE_RUN_ENV] = run
        print(f"Self-host fixture run: {run}", flush=True)
        try:
            with own_fixture_run(ROOT / 'build/selfhost-fixture-ownership', run):
                result = unittest.main(module=None, exit=False).result
        finally:
            remove_fixture_images(run)
        denied = sorted(set(attempts.read_text().splitlines())) if attempts.exists() else []
        if denied:
            print("Unexpected host actions in operator tests were refused for " + ", ".join(denied), file=sys.stderr)
    if result.skipped:
        print("Required operator checks were skipped; install their declared tools.", file=sys.stderr)
    sys.exit(not result.wasSuccessful() or bool(result.skipped) or bool(denied))

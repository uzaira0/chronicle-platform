import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from chronicle_ops import doctor_view, path_command, release, ui, update
from chronicle_ops.__main__ import run_cli
from chronicle_ops.common import holds_operation_lock
from chronicle_ops.envfile import set_env_values


class PathCommandTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="chronicle-path-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.state = self.root / "state 'with spaces'"
        self.state.mkdir()
        self.old = self.launcher(self.root / "chronicle-selfhost-old/selfhost", "old")
        self.new = self.launcher(self.root / "chronicle-releases/new/chronicle-selfhost-new/selfhost", "new")
        self.command = self.root / "bin/chronicle"
        self.command.parent.mkdir()
        self.marker = self.state / release.OWNER_FILE
        for change in (patch.object(path_command, "PATH_COMMAND", self.command),
                       patch.dict(os.environ, CHRONICLE_OPS_STATE=str(self.state), CHRONICLE_OPS_PROJECT="fixture"),
                       patch.object(release, "compose_projects", side_effect=self.projects)):
            change.start()
            self.addCleanup(change.stop)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.old)

    def projects(self):
        self.assertTrue(holds_operation_lock(self.state))
        return []

    def launcher(self, folder, version):
        folder.mkdir(parents=True)
        program = folder / "chronicle"
        program.write_text(f'#!/bin/bash\nprintf "%s\\n" "{version}" "$PWD" "$#" "$@"\n')
        program.chmod(0o755)
        return folder

    def forwarded(self, *args):
        return subprocess.run([self.command, *args], cwd=self.root, capture_output=True, text=True, timeout=5)

    def install(self):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            status = run_cli(["install-command"])
        return status, out.getvalue() + err.getvalue()

    def test_install_records_owner_and_preserves_arguments_across_upgrade_and_rollback(self):
        status, output = self.install()
        self.assertEqual(0, status, output)
        self.assertEqual(self.old, release.current_owner(self.state))
        self.assertEqual(0o755, stat.S_IMODE(self.command.stat().st_mode))
        original = self.command.stat()
        self.assertEqual(0, self.install()[0])
        self.assertEqual(original.st_ino, self.command.stat().st_ino)
        for owner, name in ((self.old, "old"), (self.new, "new"), (self.old, "old")):
            release.transfer_deployment(owner, self.old, self.state)
            args = ["logs", "two words", "", "--literal"]
            result = self.forwarded(*args)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual([name, str(owner), str(len(args)), *args], result.stdout.splitlines())
        self.assertEqual(original.st_ino, self.command.stat().st_ino)

    def test_missing_relative_symlinked_and_stale_owner_must_not_run_another_release(self):
        self.assertEqual(0, self.install()[0])
        for value in (None, "chronicle-selfhost-old/selfhost", str(self.root / "missing"), str(self.command.parent)):
            with self.subTest(value=value):
                self.marker.unlink(missing_ok=True)
                if value is not None:
                    self.marker.write_text(value + "\n")
                result = self.forwarded("up")
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertEqual("", result.stdout)
                self.assertIn(f"{self.new}/chronicle update", result.stderr)
        self.marker.unlink()
        source = self.root / "symlinked-owner"
        source.write_text(str(self.old) + "\n")
        self.marker.symlink_to(source)
        self.assertEqual(1, self.forwarded("up").returncode)

    def test_existing_file_and_unsafe_entries_are_kept(self):
        self.command.write_text("another program\n")
        self.assertEqual(1, self.install()[0])
        self.assertEqual("another program\n", self.command.read_text())
        self.command.unlink()
        target = self.root / "missing"
        self.command.symlink_to(target)
        self.assertEqual(1, self.install()[0])
        self.assertEqual(target, self.command.readlink())
        self.assertFalse(target.exists())
        self.command.unlink()
        os.mkfifo(self.command)
        self.assertEqual(1, self.install()[0])
        self.assertTrue(stat.S_ISFIFO(self.command.lstat().st_mode))

    def test_doctor_only_offers_bare_commands_for_its_own_forwarder_on_path(self):
        row = doctor_view.Row("reconciliation\x1fwarn\x1fPaused\x1fnone\x1fdoctor.reconciliation.paused")
        with patch.dict(os.environ, PATH=f"{self.command.parent}:{os.environ['PATH']}"):
            self.command.write_text("#!/bin/sh\nexit 77\n")
            self.command.chmod(0o755)
            message, fields = doctor_view.item(row, doctor_view.common_fields())
            command = next(line.strip() for line in ui.render_plain(message, fields).splitlines()
                           if line.strip().endswith("chronicle up"))
            self.assertEqual([str(self.old / "chronicle"), "up"], shlex.split(command))
            self.command.unlink()
            self.assertEqual(0, self.install()[0])
            message, fields = doctor_view.item(row, doctor_view.common_fields())
            self.assertIn("\n       chronicle up\n", ui.render_plain(message, fields))
            release.set_current_owner(self.new, self.state)
            self.assertEqual("chronicle", path_command.operator_launcher(self.state, self.old))
            (self.new / "chronicle").chmod(0o644)
            self.assertEqual(shlex.quote(str(self.new / "chronicle")),
                             path_command.operator_launcher(self.state, self.new))
            (self.new / "chronicle").chmod(0o755)
            self.command.unlink()
            self.assertEqual(shlex.quote(str(self.new / "chronicle")),
                             path_command.operator_launcher(self.state, self.old))
            (self.new / "chronicle").chmod(0o644)
            self.assertEqual(shlex.quote(str(self.old / "chronicle")),
                             path_command.operator_launcher(self.state, self.old))
            (self.new / "chronicle").unlink()
            (self.new / "chronicle").symlink_to(self.old / "chronicle")
            self.assertEqual(shlex.quote(str(self.old / "chronicle")),
                             path_command.operator_launcher(self.state, self.old))

    def test_install_refuses_when_docker_cannot_confirm_ownership(self):
        with patch.object(release, "compose_projects", side_effect=subprocess.CalledProcessError(1, "docker")):
            status, output = self.install()
        self.assertEqual(1, status)
        self.assertIn("could not check which installation is running", output)
        self.assertFalse(self.command.exists())
        self.assertFalse(self.marker.exists())

    def test_another_deployment_and_superseded_release_cannot_install(self):
        self.assertEqual(0, self.install()[0])
        contents = self.command.read_bytes()
        other_state = self.root / "other-state"
        other_state.mkdir()
        with patch.dict(os.environ, CHRONICLE_OPS_STATE=str(other_state)):
            self.assertEqual(1, self.install()[0])
        release.set_current_owner(self.new, self.state)
        self.assertEqual(1, self.install()[0])
        self.assertEqual(contents, self.command.read_bytes())

    def test_a_stale_forwarder_for_this_deployment_is_kept(self):
        self.assertEqual(0, self.install()[0])
        stale = self.command.read_bytes() + b"\n# previous text\n"
        self.command.write_bytes(stale)
        with patch.object(path_command.subprocess, "run", side_effect=AssertionError("tried to overwrite the command")):
            status, output = self.install()
        self.assertEqual(1, status, output)
        self.assertIn(f"{self.old}/chronicle doctor", output)
        self.assertEqual(stale, self.command.read_bytes())

    def test_an_entry_that_appears_during_installation_is_never_replaced(self):
        run = subprocess.run

        def collide(command, **kwargs):
            self.command.symlink_to(self.old / "chronicle")
            return run(command, stderr=subprocess.PIPE, **kwargs)

        with patch.object(path_command.subprocess, "run", side_effect=collide):
            status, output = self.install()
        self.assertEqual(1, status, output)
        self.assertEqual(self.old / "chronicle", self.command.readlink())

    def test_a_file_created_during_installation_is_never_replaced(self):
        run = subprocess.run
        sentinel = b"another installation's command\n"

        def collide(command, **kwargs):
            self.command.write_bytes(sentinel)
            self.command.chmod(0o755)
            return run(command, stderr=subprocess.PIPE, **kwargs)

        with patch.object(path_command.subprocess, "run", side_effect=collide):
            status, _ = self.install()
        self.assertEqual(1, status)
        self.assertEqual(sentinel, self.command.read_bytes())

    def test_first_update_installs_when_writable_and_leaves_the_command_unchanged_afterward(self):
        release.transfer_deployment(self.new, self.old, self.state)
        (self.old / ".env").write_text(set_env_values("", {"CHRONICLE_STATE_DIR": str(self.state)},
                                                     require_existing=False))
        (self.state / update.HANDOFF_FILE).write_text(json.dumps({"previous": str(self.old), "owner": str(self.new)}))
        os.chdir(self.new)
        with patch.object(update, "__file__", str(self.new / "chronicle_ops/update.py")), \
                patch("chronicle_ops.upgrade.recover_update", return_value=self.new), \
                patch.object(release, "cleanup_releases"), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, update.apply_candidate(self.old))
        self.assertIn("is installed", out.getvalue())
        original = self.command.stat()
        path_command.install_after_update(self.old, self.new, self.state)
        self.assertEqual(original.st_ino, self.command.stat().st_ino)
        self.assertEqual("new", self.forwarded("up").stdout.splitlines()[0])

    def test_noninteractive_update_prints_retry_when_administrator_access_is_needed(self):
        release.transfer_deployment(self.new, self.old, self.state)
        real_access = os.access

        def read_only(path, mode):
            return False if path == self.command.parent else real_access(path, mode)

        with patch.object(path_command.os, "access", side_effect=read_only), \
                patch.object(path_command.subprocess, "run") as privileged, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            path_command.install_after_update(self.old, self.new, self.state)
        privileged.assert_not_called()
        self.assertIn(f"{self.new}/chronicle install-command", err.getvalue())
        self.assertFalse(self.command.exists())

    def test_interactive_upgrade_can_decline_or_install_with_administrator_access(self):
        release.transfer_deployment(self.new, self.old, self.state)
        real_access, real_run = os.access, subprocess.run

        def read_only(path, mode):
            return False if path == self.command.parent else real_access(path, mode)

        def publish(command, **kwargs):
            self.assertEqual(["/usr/bin/sudo", "--"], command[:2])
            self.assertEqual(120, kwargs["timeout"])
            return real_run(command[2:], **kwargs)

        terminal = io.StringIO()
        terminal.isatty = lambda: True
        with patch("sys.stdin", terminal), patch("sys.stdout", terminal), \
                patch.object(path_command.os, "access", side_effect=read_only), \
                patch.object(path_command.subprocess, "run", side_effect=publish) as privileged, \
                patch("builtins.input", side_effect=["n", ""]):
            path_command.install_after_update(self.old, self.new, self.state)
            privileged.assert_not_called()
            self.assertFalse(self.command.exists())
            path_command.install_after_update(self.old, self.new, self.state)
        privileged.assert_called_once()
        self.assertIn("is installed", terminal.getvalue())
        self.assertEqual("new", self.forwarded("up").stdout.splitlines()[0])

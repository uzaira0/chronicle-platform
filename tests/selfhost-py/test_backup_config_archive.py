"""docker/backup-chronicle.sh writes a config-secrets archive that docker/restore-chronicle.sh accepts,
and --verify refuses one that restore-chronicle.sh would refuse.

init-postgres-ssl.sh leaves the CA private key in docker/postgres-ssl/ca/ca.key. backup-chronicle.sh
archived the whole postgres-ssl directory, so on such a host every bundle held ca/ca.key; --verify
called the bundle good and restore-chronicle.sh stopped at "Config archive contains an unexpected
file: postgres-ssl/ca/ca.key" (found by the batch 2A-r restore drill)."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
ENV_NAME = ".env.production.local"


def restore_function(name):
    """The text of one function of docker/restore-chronicle.sh (the script runs on being sourced)."""
    source = (ROOT / "docker/restore-chronicle.sh").read_text()
    match = re.search(rf"(?ms)^{name}\(\) {{\n.*?^}}\n", source)
    assert match, name
    return match.group(0)


class BackupConfigArchiveTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.docker = self.root / "docker"
        ssl = self.docker / "postgres-ssl"
        for directory in ("server", "ca"):
            (ssl / directory).mkdir(parents=True)
        for relative in ("server/server.crt", "ca/ca.crt", "ca/ca.srl", "ca/ca.key", "pg_hba-ssl.conf"):
            (ssl / relative).write_text(f"synthetic {relative}\n")
        for name in (ENV_NAME, "rhizome-docker.yaml", "chronicle-auth.yaml"):
            (self.docker / name).write_text(f"synthetic {name}\n")
        for name in ("backup-chronicle.sh", "backup-format.sh", "restore-privileges.sh"):
            shutil.copy2(ROOT / "docker" / name, self.docker / name)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        # The server key is read through the postgres container; nothing else reaches docker here.
        docker = bin_dir / "docker"
        docker.write_text('#!/bin/sh\ncase "$*" in *server.key*) echo "synthetic server key";; *) exit 99;; esac\n')
        docker.chmod(0o755)
        # COPYFILE_DISABLE: macOS tar adds an AppleDouble "._" entry per file that carries extended
        # attributes; the deployment hosts' GNU tar writes none.
        self.env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", TMPDIR=str(self.root),
                        CHRONICLE_BACKUP_ENV_FILE=str(self.docker / ENV_NAME), COPYFILE_DISABLE="1")

    def bash(self, script, *args):
        result = subprocess.run(["bash", "-c", script, "config-archive", *args], env=self.env,
                                text=True, capture_output=True, timeout=60)
        return result

    def backup_configuration(self):
        bundle = self.root / "bundle"
        bundle.mkdir()
        result = self.bash('source "$1/backup-chronicle.sh"; BACKUP_DIR=$2; '
                           'encrypt_file() { cp "$1" "$2"; }; backup_configuration',
                           str(self.docker), str(bundle))
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        return bundle / "config-secrets.tar.gz.enc", result.stdout

    def test_the_archive_holds_what_restore_accepts_and_names_what_it_leaves_out(self):
        archive, output = self.backup_configuration()
        with tarfile.open(archive) as tar:
            names = sorted(name.removeprefix("./") for name in tar.getnames() if name not in (".", "./"))
            stage = self.root / "stage"
            tar.extractall(stage, filter="data")
        self.assertNotIn("postgres-ssl/ca/ca.key", names)
        self.assertIn("postgres-ssl/server/server.key", names)
        self.assertIn("postgres-ssl/ca/ca.srl", names)
        self.assertIn("postgres-ssl/ca/ca.key is not archived", output)
        result = self.bash('source "$1/backup-format.sh"; log_err() { echo "ERROR $*"; }; '
                           + restore_function("validate_config_stage") + 'validate_config_stage "$2" "$3"',
                           str(ROOT / "docker"), str(stage), ENV_NAME)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_verify_names_an_entry_restore_refuses(self):
        archive = self.root / "old-config-secrets.tar.gz"
        ssl = self.docker / "postgres-ssl"
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(self.docker / ENV_NAME, f"./{ENV_NAME}")
            tar.add(ssl, "./postgres-ssl")
        check = 'source "$1/backup-chronicle.sh"; config_archive_unexpected_entry "$2" "$3"'
        result = self.bash(check, str(self.docker), str(archive), ENV_NAME)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual("postgres-ssl/ca/ca.key\n", result.stdout)
        (ssl / "ca/ca.key").unlink()
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(self.docker / ENV_NAME, f"./{ENV_NAME}")
            tar.add(ssl, "./postgres-ssl")
        result = self.bash(check, str(self.docker), str(archive), ENV_NAME)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual("", result.stdout)


if __name__ == "__main__":
    unittest.main()

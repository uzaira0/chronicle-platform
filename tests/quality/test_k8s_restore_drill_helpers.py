"""The Kubernetes restore drill runs the restore privilege functions every other restore runs.

k8s/backup/local/scripts/restore-drill.sh sources restore-privileges.sh and drill-privileges.sh
from its ConfigMap (k8s/backup/local/kustomization.yaml), which kustomize can build only from files
under k8s/backup/local/. Those two files are generated copies of docker/restore-privileges.sh and
docker/drill-privileges.sh: scripts/generate-k8s-restore-helpers.py writes them, and its --check
fails here when one differs. After changing either source run
    python3 scripts/generate-k8s-restore-helpers.py
The drill's role inventory is the deployment's 10-init-db-roles.sql (the chronicle-postgres-init
ConfigMap mounted at /postgres-init), the same bytes as docker/init-db-roles.sql apart from its
generated header.
"""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "k8s/backup/local/scripts"
GENERATOR = ROOT / "scripts/generate-k8s-restore-helpers.py"
COMMAND = "python3 scripts/generate-k8s-restore-helpers.py"


def generator(root, *args):
    return subprocess.run([sys.executable, "-I", str(GENERATOR), "--root", str(root), *args],
                          text=True, capture_output=True, check=False)


class KubernetesRestoreDrillHelpersTest(unittest.TestCase):
    def test_helpers_are_the_generated_copies(self):
        check = generator(ROOT, "--check")
        self.assertEqual(0, check.returncode, f"{check.stderr}run: {COMMAND}")

    def test_the_generator_names_and_rewrites_a_stale_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("restore-privileges.sh", "drill-privileges.sh"):
                for folder in ("docker", "k8s/backup/local/scripts"):
                    (root / folder).mkdir(parents=True, exist_ok=True)
                    shutil.copy2(ROOT / "docker" / name, root / folder / name)
            stale = root / "k8s/backup/local/scripts/restore-privileges.sh"
            stale.write_text(stale.read_text() + "# drifted\n")
            check = generator(root, "--check")
            self.assertEqual(1, check.returncode)
            self.assertIn("k8s/backup/local/scripts/restore-privileges.sh", check.stderr)
            self.assertIn(COMMAND, check.stderr)
            self.assertNotIn("drill-privileges.sh", check.stderr)
            self.assertEqual(0, generator(root).returncode)
            self.assertEqual((root / "docker/restore-privileges.sh").read_bytes(), stale.read_bytes())
            self.assertEqual(0, generator(root, "--check").returncode)

    def test_helpers_are_in_the_drill_configmap(self):
        kustomization = (ROOT / "k8s/backup/local/kustomization.yaml").read_text()
        for name in ("restore-drill.sh", "restore-privileges.sh", "drill-privileges.sh"):
            with self.subTest(name=name):
                self.assertIn(f"- {name}=scripts/{name}", kustomization)
        drill = (SCRIPTS / "restore-drill.sh").read_text()
        for name in ("restore-privileges.sh", "drill-privileges.sh"):
            self.assertIn(f'source "$script_dir/{name}"', drill)

    def test_role_inventory_is_the_deployments(self):
        backup = (ROOT / "k8s/backup/local/backup.yaml").read_text()
        drill_job = backup[backup.index("name: chronicle-local-restore-drill\n"):]
        self.assertRegex(drill_job, r"- name: postgres-init\n\s+mountPath: /postgres-init\n\s+readOnly: true")
        self.assertRegex(drill_job, r"- name: postgres-init\n\s+configMap:\n\s+name: chronicle-postgres-init")
        self.assertIn("/postgres-init/10-init-db-roles.sql", (SCRIPTS / "restore-drill.sh").read_text())
        generated = (ROOT / "k8s/base/postgres-init/10-init-db-roles.sql").read_text()
        self.assertEqual((ROOT / "docker/init-db-roles.sql").read_text(),
                         re.sub(r"\A-- Generated from docker/init-db-roles.sql; do not edit.\n", "", generated))


if __name__ == "__main__":
    unittest.main()

"""Exercise the platform role's clock checks with a local Ansible inventory."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "deploy/ansible/roles/chronicle_platform_validate/tasks/main.yml"
ANSIBLE_PLAYBOOK = (
    ["ansible-playbook"] if shutil.which("ansible-playbook")
    else ["uvx", "--python", "3.12", "--from", "ansible-core==2.21.5", "ansible-playbook"]
)


class HostTimeValidationTests(unittest.TestCase):
    def validate(self, *, makestep="1.0 3", wait="enabled", drop_in=True):
        tasks = yaml.safe_load(ROLE.read_text())
        validation = next((task for task in tasks if task["name"] == "Validate host time setup"), None)
        self.assertIsNotNone(validation, "The platform role must validate host time setup")
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory)
            drop_in_path = fixture / "time-sync.conf"
            if drop_in:
                drop_in_path.write_text("[Unit]\nAfter=time-sync.target\nWants=time-sync.target\n")
            for task in validation["block"]:
                if "ansible.builtin.slurp" in task:
                    task["ansible.builtin.slurp"]["src"] = str(drop_in_path)
                if "ansible.builtin.command" in task:
                    command, *arguments = task["ansible.builtin.command"].split()
                    task["ansible.builtin.command"] = {"argv": [str(fixture / command), *arguments]}
            commands = {
                "chronyd": f"#!/bin/sh\n[ \"$*\" = '-p' ] || exit 2\nprintf '%s\\n' 'makestep {makestep}'\n",
                "systemctl": "#!/bin/sh\n[ \"$*\" = 'is-enabled chrony-wait.service' ] || exit 2\n"
                             f"printf '%s\\n' '{wait}'\n[ '{wait}' = enabled ]\n",
            }
            for name, script in commands.items():
                (fixture / name).write_text(script)
                (fixture / name).chmod(0o700)
            play = fixture / "validate.yml"
            play.write_text(yaml.safe_dump([{
                "hosts": "localhost",
                "gather_facts": False,
                "connection": "local",
                "vars": {"ansible_python_interpreter": "{{ ansible_playbook_python }}"},
                "tasks": [validation],
            }]))
            return subprocess.run(
                [*ANSIBLE_PLAYBOOK, "-i", "localhost,", str(play)],
                check=False, capture_output=True, text=True, timeout=60,
            )

    def test_distribution_default_passes(self):
        result = self.validate()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_unlimited_makestep_fails(self):
        self.assert_rejected("positive limit", makestep="1.0 -1")

    def test_disabled_chrony_wait_fails(self):
        self.assert_rejected("systemctl enable chrony-wait.service", wait="disabled")

    def test_missing_docker_drop_in_fails(self):
        self.assert_rejected("docker.service.d/time-sync.conf", drop_in=False)

    def assert_rejected(self, fix, **host):
        result = self.validate(**host)
        self.assertNotEqual(0, result.returncode, result.stdout)
        self.assertIn(fix, result.stdout)


if __name__ == "__main__":
    unittest.main()

import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[2]


class MachinePathTests(unittest.TestCase):
    def test_cached_machine_paths_fail_but_private_records_and_message_data_do_not(self):
        spec = importlib.util.spec_from_file_location("machine_paths", ROOT / "scripts/check-machine-paths.py")
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            home = "/".join(("", "home", "fixture", "checkout"))
            (root / ".publishignore").write_text("private/\n")
            (root / "private").mkdir()
            (root / "private/report.md").write_text(f"`{home}/file`\n")
            (root / "example.py").write_text(f'message = "Error at {home}/Main.java:42"\n')
            (root / "portable.sh").write_text('work="$CHRONICLE_PUBLISH_WORK"\n')
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            self.assertEqual([], checker.scan(root))
            (root / "bad.py").write_text(f'from pathlib import Path\np = Path("{home}/data")\n')
            (root / "bad.sh").write_text(f"work={home}/output\n")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            self.assertEqual(["bad.py", "bad.sh"], checker.scan(root))
            (root / "bad.py").write_text('p = os.environ["INPUT"]\n')
            self.assertEqual(["bad.py", "bad.sh"], checker.scan(root))
            (root / ".publishignore").write_text("private/*\n!private/keep.md\n")
            (root / "private/keep.md").write_text(f"`{home}/file`\n")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            self.assertEqual(["bad.sh", "private/keep.md"], checker.scan(root))

    def test_a_hook_git_dir_does_not_redirect_a_repository_scan(self):
        # Git exports GIT_DIR to hooks; a pre-push in a worktree then scanned the root again for each submodule.
        with tempfile.TemporaryDirectory() as directory:
            clean, other = Path(directory, "clean"), Path(directory, "other")
            for repository in (clean, other):
                subprocess.run(["git", "init", "-q", str(repository)], check=True)
            home = "/".join(("", "home", "fixture", "checkout"))
            (other / "bad.py").write_text(f'p = "{home}/data"\n')
            subprocess.run(["git", "-C", str(other), "add", "."], check=True)
            (clean / "ok.py").write_text("p = 1\n")
            subprocess.run(["git", "-C", str(clean), "add", "."], check=True)
            with unittest.mock.patch.dict("os.environ", {"GIT_DIR": str(other / ".git")}):
                spec = importlib.util.spec_from_file_location("machine_paths_hook", ROOT / "scripts/check-machine-paths.py")
                checker = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(checker)
                self.assertEqual([], checker.scan(clean))


if __name__ == "__main__":
    unittest.main()

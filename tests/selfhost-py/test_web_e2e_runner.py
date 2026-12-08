"""Exercise the shipped browser runner with isolated command failures."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class WebE2ERunnerTests(unittest.TestCase):
    def test_backend_and_browser_failures_propagate_and_completion_always_closes_the_backend(self):
        for backend_status, browser_status, visual_status, args in (
            (0, 0, 0, ()), (6, 0, 0, ()), (0, 17, 0, ()), (0, 0, 23, ()),
            (0, 0, 23, ("modern-shell.spec.ts",)),
        ):
            with (
                self.subTest(backend=backend_status, browser=browser_status, visual=visual_status, args=args),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                (root / "scripts").mkdir()
                (root / "chronicle-web").mkdir()
                (root / "chronicle-server").mkdir()
                commands = root / "commands"
                commands.mkdir()
                shutil.copyfile(ROOT / "scripts/run-web-e2e.sh", root / "scripts/run-web-e2e.sh")
                scripts = {
                    root / "chronicle-server/gradlew": '''#!/usr/bin/env bash
set -eu
[[ -d "$GRADLE_USER_HOME" ]] || exit 19
[[ "$*" == *"-PdevelopmentMode=true :test "* ]] || exit 20
[[ "$BACKEND_STATUS" == 0 ]] || exit "$BACKEND_STATUS"
for argument in "$@"; do
 case "$argument" in -Dchronicle.playwright.backend.doneFile=*) done_file="${argument#*=}";; esac
done
touch "$READY_PATH"
until [[ -f "$done_file" ]]; do sleep 0.25; done
touch "$FINISHED_PATH"
''',
                    commands / "curl": '#!/usr/bin/env bash\n[[ -f "$READY_PATH" ]]\n',
                    commands / "bunx": '''#!/usr/bin/env bash
printf '%s\n' "$*" >> "$BROWSER_CALLS"
if [[ "$*" == *"--project=desktop-firefox"* ]]; then exit "$VISUAL_STATUS"; fi
exit "$BROWSER_STATUS"
''',
                }
                for path, script in scripts.items():
                    path.write_text(script)
                    path.chmod(0o755)
                browser_calls = root / "browser-calls"
                result = subprocess.run(["bash", str(root / "scripts/run-web-e2e.sh"), *args],
                    env=dict({key: value for key, value in os.environ.items() if key != "GRADLE_USER_HOME"}, PATH=str(commands) + os.pathsep + os.environ["PATH"],
                             TMPDIR=str(root),
                             BACKEND_STATUS=str(backend_status), BROWSER_STATUS=str(browser_status),
                             VISUAL_STATUS=str(visual_status), BROWSER_CALLS=str(browser_calls),
                             READY_PATH=str(root / "ready"), FINISHED_PATH=str(root / "finished")),
                    text=True, capture_output=True, timeout=10, check=False)
                expected_status = backend_status or browser_status or (visual_status if not args else 0)
                self.assertEqual(expected_status, result.returncode, result.stdout + result.stderr)
                self.assertEqual(backend_status == 0, (root / "finished").exists())
                calls = browser_calls.read_text().splitlines() if browser_calls.exists() else []
                if backend_status:
                    self.assertEqual([], calls)
                    continue
                self.assertEqual(1 if args else 2, len(calls))
                self.assertIn("--project=desktop-chromium", calls[0].split())
                for arg in args:
                    self.assertIn(arg, calls[0].split())
                if len(calls) == 2:
                    self.assertIn("e2e/visual-regression.spec.ts", calls[1].split())
                    self.assertIn("--project=desktop-firefox", calls[1].split())
                    self.assertIn("--project=mobile-chrome", calls[1].split())


if __name__ == "__main__":
    unittest.main()

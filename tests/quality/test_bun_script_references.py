import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check-bun-script-references.py"
SCRIPT_GLOBALS = runpy.run_path(str(SCRIPT))


class BunScriptReferencesTest(unittest.TestCase):
    def test_ordinary_and_silent_references_name_the_script(self):
        command = """bun run build
        (cd chronicle-web && bun run --silent i18n:report es)
        bash -c 'cd chronicle-web && bun run --silent i18n:lint'
        """
        self.assertEqual(["build", "i18n:report", "i18n:lint"], SCRIPT_GLOBALS["script_references"](command))

    def test_silent_flag_precedes_the_script_name(self):
        scratch = SCRIPT.parents[1] / "build/operator-test-runs"
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            root = Path(directory)
            scripts = root / "scripts"
            scripts.mkdir()
            checker = scripts / SCRIPT.name
            shutil.copyfile(SCRIPT, checker)
            web = root / "chronicle-web"
            web.mkdir()
            (web / "package.json").write_text('{"scripts":{"i18n:lint":"true"}}', encoding="utf-8")
            source = scripts / "lint.sh"
            source.write_text("bun run --silent i18n:lint\n", encoding="utf-8")
            result = subprocess.run([sys.executable, checker], capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)

            source.write_text("bun run --silent i18n:missing\n", encoding="utf-8")
            result = subprocess.run([sys.executable, checker], capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 1)
            self.assertIn("scripts/lint.sh references missing bun script i18n:missing", result.stderr)


if __name__ == "__main__":
    unittest.main()

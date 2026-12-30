"""Exercise the local gate with stand-ins at the scanner and Gradle boundaries."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / "scripts/local-ci.sh"
RUNNER = ROOT / "tests/security/run-all-security.sh"


class LocalCiBatchingTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="gate-fixture-", dir=ROOT)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.bin = self.root / "tools"
        self.bin.mkdir()
        self.temp = self.root / "tool-temp"
        self.temp.mkdir()
        self.reports = self.root / "reports"

    def write(self, relative, body, executable=False):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        if executable:
            path.chmod(0o755)
        return path

    def shell(self, script, source=CI, *, ignore_interrupts=False):
        env = dict(os.environ, CHRONICLE_LOCAL_BIN_DIR=str(self.bin),
                   CHRONICLE_LOCAL_CI_REPORT_DIR=str(self.reports),
                   FIXTURE=str(self.root), PATH=f"{self.bin}:{os.environ['PATH']}", TMPDIR=str(self.temp))
        command = ["bash", "-eu", "-s", "--", str(source), str(self.root)]
        if ignore_interrupts:
            launcher = self.write("tools/ignore-interrupts", "#!/bin/bash\ntrap '' INT QUIT\nexec \"$@\"\n", executable=True)
            command.insert(0, str(launcher))
        return subprocess.run(
            command,
            input='source "$1"\nROOT_DIR="$2"\n' + script, cwd=ROOT, env=env,
            text=True, capture_output=True, timeout=30, check=False,
        )

    def test_play_replay_requires_a_pin_for_each_recorded_build(self):
        path = "chronicle/store/play/privacy.properties"
        command = """require_jdk21() { :; }
git() { echo candidate; }
python3() { echo "REPLAY $*"; }
job_android_play_builds
"""
        for build, pin in (("maximum_uploaded_version_code", "uploaded_platform_commit"),
                           ("study_track_version_code", "study_track_platform_commit")):
            with self.subTest(build=build):
                self.write(path, f"{build}=104\n{pin}=\n")
                result = self.shell(command)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("104", result.stderr)
                self.assertIn(pin, result.stderr)
                self.assertNotIn("REPLAY", result.stdout)
        self.write(path, "maximum_uploaded_version_code=104\nuploaded_platform_commit=" + "a" * 40 + "\n")
        result = self.shell(command)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("REPLAY"), 1)
        self.assertIn("--client-revision " + "a" * 40, result.stdout)
        self.assertIn("--server-revision candidate", result.stdout)
        self.assertIn("--play-build 104", result.stdout)
        self.write(path, "")
        result = self.shell(command)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no recorded Android build", result.stderr)

    def test_bun_install_hints_follow_the_manifest(self):
        yq = shutil.which("yq")
        if yq is None:
            self.skipTest("yq is required to read the toolchain manifest")
        self.write("toolchain-manifest.yaml", 'bun: "9.8.7"\n')
        for tool in ("docker", "uv", "rustup"):
            self.write(f"tools/{tool}", "#!/bin/bash\nexit 0\n", executable=True)
        (self.bin / "yq").symlink_to(yq)
        for job in ("web", "web_a11y", "dead_code", "android_replay", "parity", "bun_audit", "web_mutation"):
            with self.subTest(job=job):
                result = self.shell(f'PATH="$FIXTURE/tools"\nrequire_jdk21() {{ :; }}\njob_{job}\n')
                self.assertEqual(result.returncode, 127, result.stderr)
                self.assertIn("missing required command: bun (install Bun 9.8.7)", result.stderr)
        (self.bin / "yq").unlink()
        result = self.shell('PATH="$FIXTURE/tools"\njob_web\n')
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertIn("install Bun as pinned in toolchain-manifest.yaml", result.stderr)

    def test_iac_scan_starts_checkov_once_and_names_only_the_failing_file(self):
        self.write("selfhost/one/Dockerfile.test", "FROM scratch\n")
        bad = self.write("selfhost/two/Dockerfile.test", "FROM scratch\n")
        self.write("docker/Dockerfile.backend", "FROM scratch\n")
        self.write("tools/checkov", """#!/usr/bin/env python3
import json, os, pathlib, sys
with open(pathlib.Path(os.environ['FIXTURE']) / 'checkov.calls', 'a') as handle:
    handle.write('started\\n')
args = sys.argv[1:]
files = args[1:args.index('--framework')]
assert '--quiet' in args and '--skip-download' in args
failed = [{'file_path': p, 'check_id': 'CKV_DOCKER_2', 'check_name': 'Fixture check'}
          for p in files if '/two/' in p]
output = args[args.index('--output-file-path') + 1].removeprefix('console,')
pathlib.Path(output).write_text(json.dumps({'check_type': 'dockerfile',
    'results': {'failed_checks': failed},
    'summary': {'failed': len(failed), 'resource_count': len(files)}}))
raise SystemExit(bool(failed))
""", executable=True)
        self.write("tools/conftest", "#!/bin/bash\nexit 0\n", executable=True)
        result = self.shell("prepare_checkov_runtime() { :; }\njob_iac_scan\n")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual((self.root / "checkov.calls").read_text(), "started\n")
        summary = result.stderr.split("iac-scan: ", 1)[1]
        self.assertEqual(summary, f"1 target(s) failed:\n  {bad}\n")

    def test_fresh_pg19_runs_the_gradle_gate_and_propagates_failure(self):
        result = self.shell("""
require_jdk21() { :; }
gradle() { echo "$*"; return 42; }
run_job fresh-pg19
""")
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertIn(f"--no-parallel --init-script {self.root}/scripts/fresh-pg19.init.gradle "
                      ":chronicle-server:freshDownloads", result.stdout)

    def test_jvm_smoke_batches_tasks_and_does_not_start_pit_after_failure(self):
        script = """
require_jdk21() { :; }
gradle() { printf '%s\\n' "$*"; return "${GRADLE_STATUS:-0}"; }
job_pit() { echo PIT; }
job_jvm_smoke
"""
        expected = (f"projects --build-cache --no-parallel --init-script {self.root}/scripts/jvm-smoke.init.gradle "
                    ":chronicle-api:validateOpenApiSpec :chronicle-api:test "
                    ":chronicle-models:test :rhizome:test :rhizome-client:test :rhizome:javadocJar "
                    ":chronicle-server:test :chronicle-server:jacocoTestReport :chronicle-server:check "
                    ":rhizome:spotbugsMain")
        result = self.shell(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [line for line in result.stdout.splitlines() if line and not line.startswith("[local-ci]")],
            [expected, "PIT"],
        )
        failed = self.shell("GRADLE_STATUS=17\n" + script)
        self.assertEqual(failed.returncode, 17, failed.stderr)
        self.assertNotIn("PIT", failed.stdout)

    def test_iac_shellcheck_batches_files_and_names_each_warning(self):
        good = self.write("selfhost/good.sh", "#!/bin/bash\necho clean\n")
        bad = self.write("selfhost/bad.sh", "#!/bin/bash\necho $missing\n")
        shellcheck = shutil.which("shellcheck")
        if shellcheck is None:
            self.skipTest("ShellCheck is required for per-file diagnostics")
        self.write("tools/shellcheck", f'#!/bin/bash\necho start >>"$FIXTURE/shellcheck.calls"\n'
                   f'exec "{shellcheck}" "$@"\n', executable=True)
        self.write("tools/conftest", "#!/bin/bash\nexit 0\n", executable=True)
        result = self.shell(f"""
prepare_checkov_runtime() {{ :; }}
deployment_files() {{ printf '%s\\n' '{good}' '{bad}'; }}
job_iac_scan
""")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual((self.root / "shellcheck.calls").read_text(), "start\n")
        self.assertEqual(result.stderr, f"iac-scan: 1 target(s) failed:\n  {bad}\n")

    def test_iac_jobs_fail_when_target_discovery_fails(self):
        self.write("tools/conftest", "#!/bin/bash\nexit 0\n", executable=True)
        script = """
ensure_hadolint() { :; }
prepare_checkov_runtime() { :; }
deployment_files() { echo "$FIXTURE/partial-inventory"; return 42; }
"""
        for job in ("job_iac_scan", "job_dockerfile_lint"):
            with self.subTest(job=job):
                result = self.shell(script + job + "\n")
                self.assertEqual(result.returncode, 42, result.stdout + result.stderr)

    def test_license_check_and_report_share_one_gradle_run(self):
        for name in ("run-all-security.sh", "security-runner-lib.sh", "lib/selfhost-python.sh",
                     "lib/k6-fixture-trust.sh"):
            self.write(f"tests/security/{name}", (RUNNER.parent / name).read_text())
        self.write("gradlew", '#!/bin/bash\nprintf "%s\\n" "$*" >>"$FIXTURE/gradle.calls"\n'
                   'exit "${GRADLE_STATUS:-0}"\n', executable=True)
        self.write("tests/selfhost-py/test_license_allowlist.py", "")
        self.write("tests/quality/test_frontend_license_policy.py", "")
        self.write("scripts/check-frontend-licenses.sh", "")
        script = """
require_jdk21() { :; }
ensure_syft() { :; }
run_job() { :; }
job_license_compliance
"""
        result = self.shell(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.root / "gradle.calls").read_text().splitlines(),
                         ["--no-daemon --build-cache :chronicle-server:checkLicense :chronicle-server:generateLicenseReport"])
        self.assertTrue((self.reports / "license/license.json").is_file())
        failed = self.shell("export GRADLE_STATUS=17\n" + script)
        self.assertEqual(failed.returncode, 17, failed.stdout + failed.stderr)

    def test_release_inventory_rejects_an_unassigned_job(self):
        from importlib.machinery import SourceFileLoader
        from importlib.util import module_from_spec, spec_from_loader

        checker = ROOT / "tests/security/check-security-layer-coverage.py"
        spec = spec_from_loader("layer_coverage", SourceFileLoader("layer_coverage", str(checker)))
        inventory = module_from_spec(spec)
        spec.loader.exec_module(inventory)

        def unassigned(source):
            listing = self.shell('release_job_names\nprintf -- "---\\n"\nprintf "%s\\n" "${release_exclusions[@]}"\n')
            self.assertEqual(listing.returncode, 0, listing.stderr)
            scheduled, excluded = (lines.splitlines() for lines in listing.stdout.strip().split("\n---\n"))
            nodes = inventory.shell_nodes(source)
            functions = inventory.function_inventory(nodes)
            jobs = inventory.dispatched_jobs(nodes, functions)
            self.assertFalse(set(scheduled) - jobs.keys())
            self.assertEqual(len(scheduled), len(set(scheduled)))
            edges, _ = inventory.call_graph(nodes, jobs)
            entries = {function for job in scheduled for function in jobs[job]}
            reached = inventory.reachable_layers(edges, {name: {name} for name in edges}, entries)
            self.assertFalse(set(excluded) & set(scheduled))
            defined = {name for name in functions if name.startswith("job_") and name != "job_group_members"}
            return defined - reached - {"job_" + job.replace("-", "_") for job in excluded}

        self.assertEqual(unassigned(CI), set())
        omitted = self.write("omitted.sh", CI.read_text() + "\njob_omitted_fixture() { :; }\n")
        self.assertEqual(unassigned(omitted), {"job_omitted_fixture"})
        mismatched = self.write("mismatched.sh", CI.read_text().replace(
            "run_coverage_job web job_web", "run_coverage_job selfhost-python job_web"))
        with self.assertRaisesRegex(ValueError, "selfhost-python: invalid coverage producer job_web"):
            unassigned(mismatched)

    def test_release_prints_all_states_and_continues_after_a_failure(self):
        result = self.shell("""
release_stage0_jobs=()
release_jobs=(engineering web detekt)
job_engineering() { return 1; }
job_web() { return 127; }
job_detekt() { echo later-ran; }
export_docker_host_from_context() { :; }
local_ci_main release
""")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("later-ran", result.stdout)
        table = result.stdout.split("Job", 1)[1]
        self.assertRegex(table, r"engineering\s+failed\s+\d")
        self.assertRegex(table, r"web\s+did not run\s+\d")
        self.assertRegex(table, r"detekt\s+passed\s+\d")

    # Seven release runs on 7 Dec 2026 failed on checks of seconds (deps-freshness, a missing pmd, two
    # tests/quality tests, Semgrep) only after 4 to 22 minutes of heavy jobs. Stage 0 runs those first.
    STAGE0_FIXTURE = """
release_stage0_jobs=(preflight gitleaks unit-fast)
release_jobs=(preflight engineering pmd)
job_preflight() { echo ran-preflight; }
job_gitleaks() { echo ran-gitleaks; return "${GITLEAKS_STATUS:-0}"; }
job_unit_fast() { echo ran-unit-fast; }
job_engineering() { echo ran-engineering; }
job_pmd() { echo ran-pmd; }
export_docker_host_from_context() { :; }
local_ci_main release
"""

    def test_release_stage0_runs_first_once_and_its_failure_stops_the_heavy_jobs(self):
        passed = self.shell(self.STAGE0_FIXTURE)
        self.assertEqual(passed.returncode, 0, passed.stderr)
        ran = [line for line in passed.stdout.splitlines() if line.startswith("ran-")]
        self.assertEqual(ran, ["ran-preflight", "ran-gitleaks", "ran-unit-fast", "ran-engineering", "ran-pmd"])
        failed = self.shell("GITLEAKS_STATUS=1\n" + self.STAGE0_FIXTURE)
        self.assertEqual(failed.returncode, 1, failed.stderr)
        ran = [line for line in failed.stdout.splitlines() if line.startswith("ran-")]
        self.assertEqual(ran, ["ran-preflight", "ran-gitleaks", "ran-unit-fast"])
        self.assertIn("stage 0 failed", failed.stderr)
        table = failed.stdout.split("Job", 1)[1]
        self.assertRegex(table, r"gitleaks\s+failed\s+\d")
        self.assertRegex(table, r"unit-fast\s+passed\s+\d")
        self.assertRegex(table, r"engineering\s+did not run\s+0s")
        self.assertRegex(table, r"pmd\s+did not run\s+0s")

    def test_release_stage0_precedes_engineering_in_the_real_job_list(self):
        listing = self.shell('printf "%s\\n" "${release_stage0_jobs[@]}"\nprintf -- "---\\n"\nrelease_job_names\n')
        self.assertEqual(listing.returncode, 0, listing.stderr)
        stage0, scheduled = (part.splitlines() for part in listing.stdout.strip().split("\n---\n"))
        self.assertEqual(scheduled[:len(stage0)], stage0)
        self.assertGreaterEqual(scheduled.index("engineering"), len(stage0))
        self.assertEqual(len(scheduled), len(set(scheduled)))
        for job in ("preflight", "release-tools", "unit-fast", "deps-freshness", "dependency-age", "gitleaks",
                    "detekt", "bun-audit"):
            self.assertIn(job, stage0)

    def history_fixture(self):
        repo = self.root / "history"
        repo.mkdir()
        (self.root / "history-receipts").mkdir(mode=0o700)
        (self.root / "other-history-receipts").mkdir(mode=0o700)
        self.history_git(repo, "init", "-q")
        self.history_git(repo, "remote", "add", "origin", "https://example.invalid/history.git")
        self.write("history/example.txt", "ordinary fixture\n")
        self.history_git(repo, "add", "example.txt")
        self.history_git(repo, "commit", "-qm", "initial fixture")
        self.write("history/scripts/local-ci.sh", CI.read_text())
        helper = CI.with_name("gitleaks-history.py")
        if helper.exists():
            self.write("history/scripts/gitleaks-history.py", helper.read_text())
        self.write("tools/gitleaks", '#!/bin/bash\n'
                   'echo scanned >> "$FIXTURE/scanner.calls"\nsleep 0.15\n'
                   'if [[ "${PARTIAL_SCAN:-0}" != 1 ]]; then echo "no leaks found" >&2; fi\n'
                   'exit "${SCAN_STATUS:-0}"\n', executable=True)
        return repo

    def history_git(self, repo, *args):
        return subprocess.check_output(
            ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args], text=True).strip()

    def history_job(self, command="job_gitleaks", *, setup="", directory="history"):
        return self.shell(f'''
ROOT_DIR="$FIXTURE/{directory}"
export CHRONICLE_GITLEAKS_RECEIPT_DIR="$FIXTURE/history-receipts"
unset GITLEAKS_CONFIG GITLEAKS_CONFIG_TOML
{setup}
{command}
''')

    def test_stage_zero_retry_reuses_only_complete_history(self):
        self.history_fixture()
        fixture = '''
for job in preflight release_tools deps_freshness dependency_age detekt bun_audit; do
  eval "job_$job() { echo ran-$job; }"
done
job_unit_fast() { echo ran-unit_fast; return "${UNIT_STATUS:-0}"; }
export_docker_host_from_context() { :; }
export CHRONICLE_LOCAL_CI_KEEP_GOING=1
local_ci_main "${release_stage0_jobs[@]}"
'''
        original = self.history_job(fixture, setup="UNIT_STATUS=1")
        self.assertEqual(original.returncode, 1, original.stdout + original.stderr)
        self.assertIn("job failed: unit-fast", original.stderr)
        calls = self.root / "scanner.calls"
        self.assertEqual(calls.read_text().count("scanned"), 1)

        start = time.monotonic()
        cold = self.history_job(fixture, setup='export CHRONICLE_GITLEAKS_RECEIPT_DIR="$FIXTURE/other-history-receipts"')
        cold_elapsed = time.monotonic() - start
        cold_scans = calls.read_text().count("scanned") - 1
        start = time.monotonic()
        retry = self.history_job(fixture)
        retry_elapsed = time.monotonic() - start
        retry_scans = calls.read_text().count("scanned") - 1 - cold_scans
        for result in (cold, retry):
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.count("[local-ci] job: "), 8)
            self.assertEqual(sum(line.startswith("ran-") for line in result.stdout.splitlines()), 7)
        print(f"\nStage-zero fixture without prior receipt: {7+cold_scans} executed, {cold_elapsed:.3f}s. "
              f"Retry: {7+retry_scans} executed, {retry_elapsed:.3f}s.", flush=True)
        self.assertEqual((cold_scans, retry_scans), (1, 0), retry.stdout + retry.stderr)
        self.assertIn("reused successful history scan", retry.stdout)
        self.write("history/.gitleaks.toml", '[extend]\nuseDefault = true\n')
        changed = self.history_job(fixture)
        self.assertEqual(changed.returncode, 0, changed.stdout + changed.stderr)
        self.assertEqual(calls.read_text().count("scanned"), 3)
        self.assertNotIn("reused successful history scan", changed.stdout)

    def test_gitleaks_receipt_misses_when_repository_source_binary_policy_or_ignores_change(self):
        repo = self.history_fixture()

        def miss():
            result = self.history_job()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("reused successful history scan", result.stdout)

        miss()
        self.write("history/tests/security/gitleaks-ignore/chronicle-platform-root.gitleaksignore", "# review\n")
        miss()
        self.write("history/.gitleaksignore", "# local review\n")
        miss()
        self.write("history/.gitattributes", "example.txt diff\n")
        miss()
        self.write("history/.gitleaks.toml", '[extend]\npath = "common.toml"\n')
        config = self.write("history/common.toml", '[extend]\nuseDefault = true\n')
        miss()
        config.write_text(config.read_text() + "# changed extension\n")
        miss()
        for path in (self.root / "tools/gitleaks", repo / "scripts/local-ci.sh"):
            path.write_text(path.read_text() + "# changed bytes\n")
            miss()
        self.history_git(repo, "commit", "--allow-empty", "-qm", "another revision")
        miss()
        self.history_git(repo, "remote", "set-url", "origin", "https://example.invalid/another.git")
        miss()
        self.assertEqual((self.root / "scanner.calls").read_text().count("scanned"), 10)
        hit = self.history_job()
        self.assertEqual(hit.returncode, 0, hit.stdout + hit.stderr)
        self.assertIn("reused successful history scan", hit.stdout)

    def test_gitleaks_refuses_shallow_missing_and_inconclusive_history(self):
        repo = self.history_fixture()
        self.write("history/file.txt", "second fixture\n")
        self.history_git(repo, "add", "file.txt")
        self.history_git(repo, "commit", "-qm", "second fixture")
        partial = self.history_job(setup="export PARTIAL_SCAN=1")
        self.assertNotEqual(partial.returncode, 0, partial.stdout + partial.stderr)
        self.assertEqual(list((self.root / "history-receipts").iterdir()), [])
        failed = self.history_job(setup="export SCAN_STATUS=1")
        self.assertNotEqual(failed.returncode, 0, failed.stdout + failed.stderr)
        self.assertEqual(list((self.root / "history-receipts").iterdir()), [])
        complete = self.history_job()
        self.assertEqual(complete.returncode, 0, complete.stdout + complete.stderr)
        self.history_git(self.root, "clone", "-q", "--depth=1", repo.as_uri(), "shallow")
        for name in ("local-ci.sh", "gitleaks-history.py"):
            path = repo / "scripts" / name
            if path.exists():
                self.write(f"shallow/scripts/{name}", path.read_text())
        shallow = self.history_job(directory="shallow")
        self.assertNotEqual(shallow.returncode, 0, shallow.stdout + shallow.stderr)
        self.assertIn("shallow", shallow.stderr)
        blob = self.history_git(repo, "rev-parse", "HEAD:file.txt")
        (repo / ".git/objects" / blob[:2] / blob[2:]).unlink()
        missing = self.history_job()
        self.assertNotEqual(missing.returncode, 0, missing.stdout + missing.stderr)
        self.assertNotIn("reused successful history scan", missing.stdout)
        self.assertEqual((self.root / "scanner.calls").read_text().count("scanned"), 3)

    def test_gitleaks_without_repository_identity_scans_each_time(self):
        repo = self.history_fixture()
        self.history_git(repo, "remote", "remove", "origin")
        for _ in range(2):
            result = self.history_job()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("reused successful history scan", result.stdout)
        self.assertEqual((self.root / "scanner.calls").read_text().count("scanned"), 2)
        self.assertEqual(list((self.root / "history-receipts").iterdir()), [])

    def test_real_gitleaks_still_detects_a_deleted_synthetic_credential(self):
        scanner = shutil.which("gitleaks")
        if scanner is None:
            self.skipTest("Gitleaks is required for the real scanner control")
        repo = self.history_fixture()
        (self.bin / "gitleaks").unlink()
        (self.bin / "gitleaks").symlink_to(scanner)
        ordinary = self.history_job()
        self.assertEqual(ordinary.returncode, 0, ordinary.stdout + ordinary.stderr)
        self.assertIn("no leaks found", ordinary.stderr)
        hit = self.history_job()
        self.assertEqual(hit.returncode, 0, hit.stdout + hit.stderr)
        self.assertIn("reused successful history scan", hit.stdout)

        value = hashlib.sha256(b"synthetic-history-reuse-control").hexdigest()
        self.write("history/credential.conf", f'api_key = "{value}"\n')
        self.history_git(repo, "add", "credential.conf")
        self.history_git(repo, "commit", "-qm", "synthetic detector input")
        self.history_git(repo, "rm", "-q", "credential.conf")
        self.history_git(repo, "commit", "-qm", "delete synthetic detector input")
        result = self.history_job()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("leaks found", result.stderr)
        self.assertNotIn(value, result.stdout + result.stderr)
        self.assertNotIn("reused successful history scan", result.stdout)

    def test_release_tools_names_every_command_and_pinned_tool_the_release_reaches(self):
        import re
        from importlib.machinery import SourceFileLoader
        from importlib.util import module_from_spec, spec_from_loader

        checker = ROOT / "tests/security/check-security-layer-coverage.py"
        spec = spec_from_loader("layer_coverage", SourceFileLoader("layer_coverage", str(checker)))
        inventory = module_from_spec(spec)
        spec.loader.exec_module(inventory)
        listing = self.shell('release_job_names\nprintf -- "---\\n"\nprintf "%s\\n" "${release_commands[@]}"\n')
        self.assertEqual(listing.returncode, 0, listing.stderr)
        scheduled, declared = (part.splitlines() for part in listing.stdout.strip().split("\n---\n"))
        nodes = inventory.shell_nodes(CI)
        functions = inventory.function_inventory(nodes)
        jobs = inventory.dispatched_jobs(nodes, functions)
        edges, _ = inventory.call_graph(nodes, jobs)
        reached = set()
        pending = [function for job in scheduled for function in jobs[job]]
        while pending:
            name = pending.pop()
            if name not in reached:
                reached.add(name)
                pending.extend(edges.get(name, set()))
        commands, pinned = set(), set()
        for name in reached:
            body = functions[name]["text"]
            commands.update(re.findall(r"\brequire_cmd ([\w.-]+)", body))
            pinned.update(re.findall(r"\b(ensure_(?!dir\b)\w+)\b", body))
        self.assertEqual(set(declared), commands)
        provisioned = set()
        pending = list(jobs["release-tools"])
        while pending:
            name = pending.pop()
            if name not in provisioned:
                provisioned.add(name)
                pending.extend(edges.get(name, set()))
        self.assertFalse(pinned - provisioned, "release-tools must provision every pinned tool the release uses")

    def test_unit_fast_and_engineering_split_every_unit_test_module_once(self):
        listing = self.shell('ROOT_DIR="$PWD"\nfor part in quality security; do for speed in fast slow; do\n'
                             '  unit_test_modules "$part" "$speed" | sed "s|^|$part $speed |"\ndone; done\n'
                             'printf -- "---\\n"\nprintf "%s\\n" "${slow_unit_tests[@]}"\n')
        self.assertEqual(listing.returncode, 0, listing.stderr)
        rows, slow = (part.splitlines() for part in listing.stdout.strip().split("\n---\n"))
        split = [row.split() for row in rows]
        for part in ("quality", "security"):
            modules = sorted(path.stem for path in (ROOT / "tests" / part).glob("test_*.py"))
            self.assertEqual(modules, sorted(module for owner, _, module in split if owner == part))
        listed = sorted(f"{part}/{module}" for part, speed, module in split if speed == "slow")
        self.assertEqual(sorted(slow), listed, "every slow_unit_tests entry names an existing module")
        self.assertNotIn("quality/test_deps_freshness_github_cache", slow)
        self.assertNotIn("security/test_gate_evidence", slow)

    def test_release_tools_reports_every_missing_command_at_once(self):
        result = self.shell('release_commands=(sh no-such-tool-a no-such-tool-b)\n'
                            'release_pinned_tools() { :; }\njob_release_tools\n')
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertIn("missing release commands: no-such-tool-a no-such-tool-b", result.stderr)

    def test_scanner_errors_keep_the_original_status_after_parallel_runs(self):
        self.write("detekt-baseline.xml", "<Baseline/>")
        scanner = self.write("tools/scan", """#!/usr/bin/env python3
import os, pathlib, sys, time
args = sys.argv[1:]
root = pathlib.Path(os.environ['FIXTURE'])
if args[0] == '-jar':
    name = 'fresh' if '--create-baseline' in args else 'filtered' if '--baseline' in args else 'all'
    names = ('filtered', 'all', 'fresh')
else:
    name = 'unwaived' if '--ignore-file' in args else 'waived'
    names = ('unwaived', 'waived')
    # Bearer 2.0.2 uses the same cache filename for both scans on a clean commit.
    (pathlib.Path(os.environ['TMPDIR']) / 'bearer-cache.jsonl').touch(exist_ok=False)
(root / name).touch()
(pathlib.Path(os.environ['TMPDIR']) / (name + '.scanner-tmp')).touch()
print(name + ' start', flush=True)
deadline = time.monotonic() + 3
while not all((root / peer).exists() for peer in names):
    if time.monotonic() > deadline:
        raise SystemExit(90)
    time.sleep(.01)
print(name + ' end', flush=True)
if name == 'waived':
    pathlib.Path(os.environ['BEARER_OUTPUT']).write_text('{"runs":[{"results":null}]}')
raise SystemExit({'filtered': 2, 'all': 17, 'unwaived': 19}.get(name, 0))
""", executable=True)
        for name in ("java", "bearer"):
            (self.bin / name).symlink_to(scanner)
        detekt = self.shell("ensure_detekt() { :; }\nensure_ast_grep() { :; }\njob_detekt\n")
        self.assertEqual(detekt.returncode, 17, detekt.stdout + detekt.stderr)
        self.assertIn("filtered start\nfiltered end\nall start\nall end\n", detekt.stdout)
        bearer = self.shell("ensure_bearer() { :; }\nensure_bearer_rules() { :; }\n"
                            "bearer_rules_dir() { echo rules; }\njob_bearer\n")
        self.assertEqual(bearer.returncode, 19, bearer.stdout + bearer.stderr)
        self.assertIn("waived start\nwaived end\nunwaived start\nunwaived end\n", bearer.stdout)
        self.assertEqual(json.loads((self.reports / "bearer-results.sarif").read_text())["runs"][0]["results"], [])
        self.assertFalse(list((self.root / "build/tool-downloads").glob("work.*")))
        self.assertFalse(list(self.temp.iterdir()))

    def test_security_layer_failures_keep_their_status_and_contiguous_output(self):
        self.write("tests/security/run-all-security.sh", """#!/bin/bash
[[ "$TMPDIR" == "$FIXTURE/tool-temp/"* ]] || exit 92
python3 - <<'PY' || exit 93
import signal
assert signal.getsignal(signal.SIGINT) == signal.default_int_handler
assert signal.getsignal(signal.SIGQUIT) == signal.SIG_DFL
PY
echo "$1 start"
: >"$FIXTURE/$1"
if [[ "$1" == sast ]]; then
  for ((tries=0; tries<300; tries++)); do
    [[ ! -e "$FIXTURE/deploy" ]] || break
    sleep .01
  done
  [[ -e "$FIXTURE/deploy" ]] || exit 90
fi
echo "$1 end"
[[ "$1" != secrets ]] || exit 2
""")
        result = self.shell("ensure_ast_grep() { :; }\njob_security_layers\n", ignore_interrupts=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("security layers failed: secrets\n", result.stdout)
        for layer in ["sast", "secrets", "iac", "deploy", "auth", "injection", "crypto", "collection", "compliance"]:
            self.assertIn(f"{layer} start\n{layer} end\n", result.stdout)

    @unittest.skipUnless(shutil.which("ast-grep"), "ast-grep is required for scanner parity")
    def test_ast_grep_batch_writes_the_same_rule_reports_as_single_rule_scans(self):
        rule_a = "collection-source-id-no-raw-string"
        rule_b = "collection-worker-no-direct-sensor-instantiation"
        rules_dir = self.root / "tests/security/ast-grep"
        common = "chronicle/app/src/main/java/com/openlattice/chronicle"
        raw = 'val source = "android_usage_events"\n'
        self.write(f"{common}/collection/Found.kt", raw)
        self.write(f"{common}/collection/AndroidCollectionSource.kt", raw)
        self.write(f"{common}/outside/Outside.kt", raw)
        self.write(f"{common}/collection/Suppressed.kt", f"// ast-grep-ignore: {rule_a}\n{raw}")
        for module in ("chronicle-models", "chronicle-server"):
            (self.root / module).mkdir()
        for rule in (rule_a, rule_b, "android-collection-subclass"):
            self.write(f"tests/security/ast-grep/{rule}.yml",
                       (RUNNER.parent / f"ast-grep/{rule}.yml").read_text())
        scanner = shutil.which("ast-grep")
        self.write("tools/ast-grep", f'#!/bin/bash\nprintf "%s\\n" "$*" >>"$FIXTURE/ast-grep.calls"\n'
                   f'exec "{scanner}" "$@"\n', executable=True)

        self.reports.mkdir()
        result = self.shell(f"""
REPORT_DIR="$FIXTURE/reports"
security_runner_init fixture "$REPORT_DIR"
run_collection_ast_grep_group fixture Fixture {rule_a} {rule_b}
security_runner_finalize 0
exit "$SECURITY_RUNNER_EXIT_CODE"
""", source=RUNNER)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"[FINDING] fixture.ast-grep.{rule_a} (exit 1)", result.stdout)
        self.assertIn(f"[PASS] fixture.ast-grep.{rule_b} (exit 0)", result.stdout)
        self.assertIn(f"{rule_a}: 1 finding(s)", result.stdout)
        self.assertIn(f"{rule_b}: 0 finding(s)", result.stdout)
        self.assertEqual(len((self.root / "ast-grep.calls").read_text().splitlines()), 1)
        for rule in (rule_a, rule_b):
            single = subprocess.run(
                [scanner, "scan", "--rule", str(rules_dir / f"{rule}.yml"),
                 *(str(self.root / p) for p in ("chronicle", "chronicle-models", "chronicle-server")),
                 "--format", "sarif"], text=True, capture_output=True, check=False,
            )
            expected = json.loads(single.stdout)
            expected["version"] = "2.1.0"
            actual = json.loads((self.reports / f"collection-{rule}.sarif").read_text())
            self.assertEqual(actual, expected)
            stderr = (self.reports / f"collection-{rule}.stderr").read_text()
            self.assertEqual(stderr, single.stderr)

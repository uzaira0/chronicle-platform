import contextlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("diff_coverage", ROOT / "scripts/diff-coverage.py")
COVERAGE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COVERAGE)


class CoverageReportTests(unittest.TestCase):
    def test_android_snapshot_keeps_report_paths_and_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "chronicle"
            test = repo / "collection-example/src/test/ExampleTest.kt"
            test.parent.mkdir(parents=True)
            test.touch()
            paths = list(COVERAGE.android_reports(repo))
            self.assertEqual(5, len(paths))
            self.assertIn("collection-example/build/reports/coverage/test/debug/report.xml", paths)
            for path in paths:
                report = repo / path
                report.parent.mkdir(parents=True)
                report.write_text(f'<report name="{path}"/>')
                os.utime(report, (1, 1))
            with patch.object(COVERAGE, "root", root, create=True):
                COVERAGE.snapshot_android_reports()
            for path in paths:
                snapshot = root / "build/coverage/android-unit" / path
                self.assertEqual((repo / path).read_bytes(), snapshot.read_bytes())
                self.assertEqual((repo / path).stat().st_mtime_ns, snapshot.stat().st_mtime_ns)

    def test_server_gate_ignores_browser_report_and_names_the_missing_producer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            server = root / "chronicle-server"
            server.mkdir()
            for repo in (root, server):
                subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
                subprocess.run(["git", "-c", "user.name=QualityTest", "-c", "user.email=quality@example.invalid",
                                "commit", "--allow-empty", "-qm", "base"], cwd=repo, check=True)
            base = COVERAGE.git(server, "rev-parse", "HEAD")
            source = server / "src/main/kotlin/p/Worker.kt"
            source.parent.mkdir(parents=True)
            source.write_text("val count = 2\n")
            browser = server / "build/reports/jacoco/test/jacocoTestReport.xml"
            smoke = root / "build/coverage/jvm-smoke/chronicle-server.xml"
            for report, hits in ((smoke, 1), (browser, 0)):
                report.parent.mkdir(parents=True)
                report.write_text(f'<report name="fixture"><package name="p"><sourcefile name="Worker.kt">'
                                  f'<line nr="1" mi="{1 - hits}" ci="{hits}" mb="0" cb="0"/>'
                                  '</sourcefile></package></report>')
            stamp = smoke.with_name("source")
            real_run = subprocess.run

            def capture_diff_cover(command, **kwargs):
                if command[0] == "diff-cover":
                    kwargs["capture_output"] = True
                return real_run(command, **kwargs)

            with patch.object(COVERAGE, "root", root, create=True), \
                 patch.object(COVERAGE, "coverage_source", return_value="current root and component pins"), \
                 patch.object(subprocess, "run", side_effect=capture_diff_cover):
                # Before job ownership, the browser report is the only one the gate sees.
                self.assertTrue(COVERAGE.check(server, base, {"chronicle-server": {"jacoco"}}))
                stamp.write_text("current root and component pins\n")
                self.assertFalse(COVERAGE.check(server, base, {}, gate_reports=True))
                stamp.write_text("an earlier root\n")
                with self.assertRaisesRegex(ValueError, "stale coverage.*scripts/local-ci.sh jvm-smoke"):
                    COVERAGE.check(server, base, {}, gate_reports=True)
                stamp.write_text("current root and component pins\n")
                os.utime(smoke, (1, 1))
                with self.assertRaisesRegex(ValueError, "predates changed source.*scripts/local-ci.sh jvm-smoke"):
                    COVERAGE.check(server, base, {}, gate_reports=True)
                subprocess.run(["git", "add", str(source)], cwd=server, check=True)
                subprocess.run(["git", "-c", "user.name=QualityTest", "-c", "user.email=quality@example.invalid",
                                "commit", "-qm", "measured source"], cwd=server, check=True)
                source.touch()
                self.assertFalse(COVERAGE.check(server, base, {}, gate_reports=True))
                source.write_text("val count = 3\n")
                with self.assertRaisesRegex(ValueError, "predates changed source.*scripts/local-ci.sh jvm-smoke"):
                    COVERAGE.check(server, base, {}, gate_reports=True)
                smoke.unlink()
                with self.assertRaisesRegex(ValueError, "missing coverage report.*scripts/local-ci.sh jvm-smoke"):
                    COVERAGE.check(server, base, {}, gate_reports=True)

    def test_child_repository_reports_are_checked_in_the_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child = root / "child"
            (child / ".git").mkdir(parents=True)
            report = child / "build/reports/jacoco/test/report.xml"
            report.parent.mkdir(parents=True)
            report.write_text("<report/>")
            self.assertEqual([], COVERAGE.reports_and_roots(root)[0])
            self.assertEqual([str(report)], COVERAGE.reports_and_roots(child)[0])

    def test_agp_reports_and_distribution_source_sets_are_discovered(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = root / "app/build/reports/coverage/test/openDebug/report.xml"
            report.parent.mkdir(parents=True)
            report.write_text("<report/>")
            (root / "app/src/open/java/com/example").mkdir(parents=True)
            xml, _, sources = COVERAGE.reports_and_roots(root)
            self.assertEqual([str(report)], xml)
            self.assertIn("app/src/open/java", sources)
            self.assertNotIn("app/src/open/java/com", sources)
            self.assertNotIn("app/src/open/java/com/example", sources)
        for source_set in ("main", "open", "research", "amazon", "googleServices"):
            self.assertTrue(COVERAGE.production_jvm(f"app/src/{source_set}/java/Worker.kt"))
        for source_set in ("test", "testOpen", "androidTest", "androidTestOpen"):
            self.assertFalse(COVERAGE.production_jvm(f"app/src/{source_set}/java/Worker.kt"))

    def test_changed_selfhost_python_requires_its_own_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "selfhost/chronicle_ops/restore.py"
            source.parent.mkdir(parents=True)
            source.write_text("value = 1\n")
            with patch.object(COVERAGE, "root", root, create=True), \
                 patch.object(COVERAGE, "children", return_value=[]), \
                 patch.object(COVERAGE, "changed_files", return_value={"selfhost/chronicle_ops/restore.py"}), \
                 contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertTrue(COVERAGE.check(root, "base", {".": {"cobertura"}}))
                self.assertIn("changed selfhost Python sources require coverage.xml", errors.getvalue())

    def test_coverage_source_changes_only_with_what_the_job_measures(self):
        # 7 Dec 2026: the source stamp held the root HEAD for every job, so a root commit that touched none of a job's
        # inputs (a submodule pin, a config review date) marked every job's coverage stale and forced 50-minute reruns.
        def commit(repo, path, text):
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.name=QualityTest", "-c", "user.email=quality@example.invalid",
                            "commit", "-qm", path], cwd=repo, check=True)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "--quiet", str(root)], check=True)
            for path in ("selfhost/chronicle_ops/a.py", "tests/selfhost-py/test_a.py", "requirements-dev.txt",
                         "settings.gradle.kts", "config/dependency-overrides.json"):
                commit(root, path, "1\n")
            repos = {}
            for name in ("chronicle", "chronicle-web", *COVERAGE.JVM_PROJECTS, "chronicle-models", "rhizome"):
                repos[name] = root / name
                subprocess.run(["git", "init", "--quiet", str(repos[name])], check=True)
                commit(repos[name], "src/a", "1\n")
            jobs = ("selfhost-python", "web", "android-unit", "jvm-smoke")
            with patch.object(COVERAGE, "root", root, create=True):
                def sources():
                    return {job: COVERAGE.coverage_source(job) for job in jobs}

                start = sources()
                commit(root, "config/dependency-overrides.json", "2\n")
                self.assertEqual(start, sources(), "a root commit outside every job's inputs left coverage valid")
                expected = {
                    ("root", "selfhost/chronicle_ops/a.py"): {"selfhost-python"},
                    ("root", "tests/selfhost-py/test_a.py"): {"selfhost-python"},
                    ("root", "requirements-dev.txt"): {"selfhost-python"},
                    ("root", "settings.gradle.kts"): {"jvm-smoke"},
                    ("chronicle", "src/a"): {"android-unit"},
                    ("chronicle-web", "src/a"): {"web"},
                    ("chronicle-server", "src/a"): {"jvm-smoke"},
                    ("rhizome", "src/a"): {"jvm-smoke"},
                }
                for (repo, path), stale in expected.items():
                    before = sources()
                    commit(root if repo == "root" else repos[repo], path, f"{repo} {path} changed\n")
                    after = sources()
                    self.assertEqual(stale, {job for job in jobs if before[job] != after[job]}, f"{repo}:{path}")


if __name__ == "__main__":
    unittest.main()

"""Exercise the public query on a small disposable copy of the current source."""

import json
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from http.client import HTTPConnection
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GENERATOR = Path("scripts/generate-chronicle-contracts.py")


class StorageGraphTest(unittest.TestCase):
    def test_direct_store_owners_and_transitive_scope(self):
        graph = runpy.run_path(str(ROOT / GENERATOR))
        query = graph["explorer"].query
        edges = graph["local_storage_dependencies"].scan(ROOT)
        invitation = "sessionStorage:chronicle.enrollment.invitation"
        self.assertEqual({e["to"] for e in query(edges, invitation, "downstream", False)},
                         {"enrollment-preview.readKeptEnrollmentInvitation"})
        self.assertEqual({e["from"] for e in query(edges, invitation, "upstream", False)},
                         {"enrollment-preview.keepEnrollmentInvitation", "enrollment-preview.forgetEnrollmentInvitation"})
        marker = "file:$state/tls/.applied-certificates"
        self.assertEqual({(e["from"], e["to"]) for e in query(edges, marker, "both", False)},
                         {("release.record_applied_certificates", marker), (marker, "release.certificates_changed")})
        # Setup also reads the existing .env through read_env. A pure sibling writer must stay out.
        edges.append({"from": "unrelated.writer", "to": "file:.env", "kind": "write"})
        downstream = query(edges, "storage_move.switch", "downstream", True)
        self.assertIn("storage.setup", {e["to"] for e in downstream})
        self.assertIn("setup_env.write_setup_environment", {e["to"] for e in downstream})
        self.assertNotIn("unrelated.writer", {e["from"] for e in downstream})

    def test_source_changed_during_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "Probe.kt"
            probe.write_text("read()")
            fixture = """
from pathlib import Path
from storage_graph import serve
probe = Path("Probe.kt")
def scan():
    line = probe.read_text().splitlines().index("read()") + 1
    probe.write_text("// shifted\\nread()")
    return [{"file": probe.name, "line": line}]
serve(Path.cwd(), 0, scan)
"""
            command = [sys.executable, "-B", "-c", f"import sys; sys.path.insert(0, {str(ROOT / 'scripts')!r})\n" + fixture]
            with subprocess.Popen(command, cwd=tmp, stdout=subprocess.PIPE, text=True) as server:
                try:
                    assert server.stdout
                    conn = HTTPConnection(server.stdout.readline().strip().removeprefix("http://").rstrip("/"), timeout=5)
                    conn.request("GET", "/graph.json")
                    edge, = json.load(conn.getresponse())
                    self.assertEqual(edge["line"], 1)
                    conn.request("GET", "/source/Probe.kt?v=" + edge["sourceVersion"])
                    page = conn.getresponse().read()
                    self.assertIn(b"Source changed", page)
                    self.assertNotIn(b'id="L1"', page)
                    conn.close()
                finally:
                    server.terminate()

    def test_live_readers(self):
        work = ROOT / "build/operator-test-runs"
        work.mkdir(exist_ok=True, parents=True)
        with tempfile.TemporaryDirectory(dir=work) as directory:
            root = Path(directory)
            for path in (GENERATOR, Path(".gitmodules"), Path("chronicle-api/chronicle.yaml"),
                         Path("ontology/chronicle.linkml.yaml"), *ROOT.glob("scripts/*storage*.py")):
                path = path.relative_to(ROOT) if path.is_absolute() else path
                (root / path).parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(ROOT / path, root / path)
            server = Path("chronicle-server/src/main")
            ddl = root / server / "resources/db/storage/V1__probe.sql"
            ddl.parent.mkdir(parents=True)
            ddl.write_text("CREATE TABLE studies(id int);\nCREATE TABLE study_participants(id int);\n")
            source = next((ROOT / server / "kotlin").rglob("StudySnapshotRepository.kt"))
            repo = root / source.relative_to(ROOT)
            repo.parent.mkdir(parents=True)
            original = source.read_text()
            repo.write_text(original)
            code = runpy.run_path(str(root / GENERATOR))

            def readers(table):
                edges = code["explorer"].query(code["current_graph"](), table, "downstream", False)
                return {e["to"]: e["line"] for e in edges if e["kind"] == "read"}

            owner = "StudySnapshotRepository.settingsRevision"
            first, second = readers("studies"), readers("study_participants")
            self.assertIn(owner, first)
            self.assertNotIn(owner, second)
            probe = repo.with_name("Probe.kt")
            probe.write_text('class Probe { fun read() = "SELECT * FROM studies" }\n')
            self.assertEqual(readers("studies"), first | {"Probe.read": 1})
            probe.write_text('\nclass Probe { fun read() = "SELECT * FROM study_participants" }\n')
            self.assertEqual(readers("studies"), first)
            self.assertEqual(readers("study_participants"), second | {"Probe.read": 2})
            probe.unlink()
            self.assertEqual(readers("study_participants"), second)
            needle = "SELECT settings_revision FROM studies WHERE"
            self.assertEqual(original.count(needle), 1)
            repo.write_text(original.replace(needle, needle.replace("studies", "study_participants")))
            self.assertEqual(readers("studies"), {k: v for k, v in first.items() if k != owner})
            expected = second | {owner: first[owner]}
            self.assertEqual(readers("study_participants"), expected)
            command = [sys.executable, "-B", str(GENERATOR), "--graph", "study_participants", "--direction", "downstream"]
            clean = json.loads(subprocess.check_output(command, cwd=root))
            self.assertEqual({e["to"]: e["line"] for e in clean if e["kind"] == "read"}, expected)
            repo.write_text(original + '\n// unrelated SELECT id FROM study_participants\n')
            self.assertEqual(readers("studies"), first)
            self.assertEqual(readers("study_participants"), second)
            # Changing a declaration must also change the warm query without a contract export.
            linkml = root / "ontology/chronicle.linkml.yaml"
            schema = linkml.read_text()
            target = "table: {value: chronicle_usage_events}"
            self.assertIn(target, schema)
            linkml.write_text(schema.replace(target, "table: {value: test_destination}", 1))
            self.assertTrue(any(edge["to"] == "test_destination" for edge in code["current_graph"]()))
            linkml.write_text(schema)
            self.assertFalse(any(edge["to"] == "test_destination" for edge in code["current_graph"]()))
            ddl.unlink()
            with self.assertRaisesRegex(ValueError, "schema"):
                readers("studies")
            failed = subprocess.run(command, cwd=root, capture_output=True, check=False)
            self.assertNotEqual(failed.returncode, 0)
            self.assertEqual(failed.stdout, b"")


if __name__ == "__main__":
    unittest.main()

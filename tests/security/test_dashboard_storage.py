"""Dashboard dependency probes read code only, never browser state."""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from local_storage_dependencies import _browser


class DashboardStorageTest(unittest.TestCase):
    def setUp(self):
        work = ROOT / ".work"
        work.mkdir(exist_ok=True)
        directory = tempfile.TemporaryDirectory(dir=work)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.tree = self.root / "chronicle-web/src/modern"
        self.tree.mkdir(parents=True)

    def test_warm_aliased_key_family_changes(self):
        source = self.tree / "reader.tsx"
        code = """
const prefix = "seen.";
const storage = window.sessionStorage;
function read(id: string) { return storage.getItem(prefix + id) }
function write(id: string) { storage.setItem(`${prefix}${id}`, "ok") }
function unrelated(id: string) { return other.getItem(prefix + id) }
// localStorage.getItem("fake");
"""

        def pairs():
            return {(e["from"], e["to"]) for e in _browser(self.root)}

        source.write_text(code)
        writer = ("reader.write", "sessionStorage:seen.{id}")
        self.assertEqual(pairs(), {writer, ("sessionStorage:seen.{id}", "reader.read")})
        source.write_text(code.replace("prefix + id", "'other.' + id"))
        self.assertEqual(pairs(), {writer, ("sessionStorage:other.{id}", "reader.read")})
        source.write_text(code.replace("return storage.getItem(prefix + id)", "return id"))
        self.assertEqual(pairs(), {writer})

    def test_local_calls_and_runtime_keys(self):
        (self.tree / "keys.ts").write_text("""
function make(site: string) { return `wait:${site}` }
function read(key: string) { return localStorage.getItem(key); }
function use(site: string, op: string, flag: boolean) {
  const base = make(site);
  const key = flag ? base : `${base}:${op}`;
  localStorage.setItem(key, "ok");
  return read(key);
}
function unknown(key: string) { return localStorage.getItem(key) }
""")
        edges = list(_browser(self.root))
        keys = {"localStorage:wait:{site}", "localStorage:wait:{site}:{op}"}
        self.assertEqual({e["from"] for e in edges if e["to"].startswith("keys.read [")}, keys)
        self.assertEqual({e["to"] for e in edges if e["from"] == "keys.use" and e["kind"] == "write"}, keys)
        self.assertEqual({e["to"] for e in edges if e["kind"] == "unresolved"}, {"keys.unknown"})
        self.assertTrue(any(e["from"].startswith("keys.read [") and e["to"] == "keys.use" for e in edges))
        self.assertTrue(all("symbolic" in e["effect"] for e in edges if e["kind"] in ("read", "write")))

    def test_current_submission_and_retry_helpers(self):
        lib = ROOT / "chronicle-web/src/modern/lib"
        for name in ("use-submission-key.ts", "retry-after.ts"):
            (self.tree / name).write_text((lib / name).read_text())
        edges = list(_browser(self.root))
        self.assertEqual([e["to"] for e in edges if e["when"] == "key"],
                         ["use-submission-key.pendingSubmissionDays"])
        self.assertFalse([e for e in edges if e["kind"] == "unresolved"])
        self.assertEqual({e["from"] for e in edges if e["to"].startswith("retry-after.activeWait [") and e["kind"] == "read"},
                         {"localStorage:chronicle.retry-after:{origin}", "localStorage:chronicle.retry-after:{origin}:{operation}"})
        consumers = {e["from"] for e in edges if e["to"] == "retry-after.serverIsWaiting"}
        self.assertEqual(consumers, {"retry-after.activeWait [localStorage:chronicle.retry-after:{origin}]"})
        submission = {e["from"] for e in edges if e["when"] == "getItem" and "sessionStorage:" in e["from"]}
        self.assertEqual(len(submission), 1)
        self.assertEqual(submission, {e["to"] for e in edges if e["when"] == "removeItem" and "sessionStorage:" in e["to"]})

    def test_real_sidebar_read_can_move_without_moving_write(self):
        source = ROOT / "chronicle-web/src/modern/app/app-shell.tsx"
        copy = self.tree / source.name
        original = source.read_text()
        copy.write_text(original)
        before = list(_browser(self.root))
        copy.write_text(original.replace("getItem(SIDEBAR_COLLAPSED_KEY)", "getItem('chronicle.language')"))
        changed = list(_browser(self.root))
        self.assertEqual([e["from"] for e in changed if e["kind"] == "read"], ["localStorage:chronicle.language"])
        self.assertEqual([e["to"] for e in changed if e["kind"] == "write"], ["localStorage:chronicle.sidebar-collapsed"])
        copy.write_text(original)
        self.assertNotEqual(before, changed)
        self.assertEqual(list(_browser(self.root)), before)

    def test_runtime_and_shadowed_names_are_not_guessed(self):
        (self.tree / "uncertain.ts").write_text("""
const key = "other";
function inspect(key: string) { localStorage.getItem(key) }
function remove(item: Intent) { localStorage.removeItem(item.storageKey) }
function ignore(localStorage: Store) { localStorage.getItem(key) }
function change() { let name = "first"; name = dynamic(); localStorage.getItem(name) }
""")
        edges = list(_browser(self.root))
        self.assertEqual([e["kind"] for e in edges], ["unresolved"] * 3)
        self.assertTrue(all("localStorage" in e["effect"] for e in edges))

    def test_intent_cleanup_tracks_its_producer_and_enumeration_guard(self):
        source = ROOT / "chronicle-web/src/modern/lib/use-researcher-create-intent.ts"
        copy = self.tree / source.name
        original = source.read_text()
        prefix = "localStorage:chronicle-create-intent:"
        digest = prefix + "{digest}"
        enumerated = prefix + "*"

        def targets(edges, owner):
            return {e["to"] for e in edges if e["from"].endswith("." + owner) and e["when"] == "removeItem"}

        copy.write_text(original)
        before = list(_browser(self.root))
        self.assertFalse([e for e in before if e["kind"] == "unresolved"])
        self.assertEqual(targets(before, "clear"), {digest})
        self.assertEqual(targets(before, "prune"), {digest, enumerated})
        self.assertEqual({e["from"] for e in before if e["when"] == "getItem"}, {digest, enumerated})
        copy.write_text(original.replace("startsWith(STORAGE_PREFIX)", "startsWith('other:')"))
        shifted = list(_browser(self.root))
        self.assertEqual(targets(shifted, "prune"), {digest, "localStorage:other:*"})
        self.assertEqual(targets(shifted, "clear"), {digest})
        copy.write_text(original.replace("return { storageKey,", "return { storageKey: 'different',"))
        self.assertEqual(targets(list(_browser(self.root)), "clear"), {"localStorage:different"})
        copy.write_text(original.replace("if (key?.startsWith(STORAGE_PREFIX)) ", "")
                        .replace("return { storageKey,", "return { storageKey: unknown(),"))
        opaque = list(_browser(self.root))
        self.assertIn("Unresolved localStorage key", targets(opaque, "prune"))
        self.assertEqual(targets(opaque, "clear"), {"Unresolved localStorage key"})
        copy.write_text(original.replace("new Map<string, StoredIntent>()", "loadMap()")
                        + "\nfunction other(): Intent { return { storageKey: 'other', key: 'other' } }\n")
        ambiguous = list(_browser(self.root))
        self.assertIn("Unresolved localStorage key", targets(ambiguous, "prune"))
        self.assertEqual(targets(ambiguous, "clear"), {"Unresolved localStorage key"})


if __name__ == "__main__":
    unittest.main()

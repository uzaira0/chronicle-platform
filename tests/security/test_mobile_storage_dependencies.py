"""Working-tree probes for the mobile storage inventory."""

import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from mobile_storage_dependencies import scan
from storage_graph import query


class MobileStorageTest(unittest.TestCase):
    def setUp(self):
        work = ROOT / ".work"
        work.mkdir(exist_ok=True)
        scratch = TemporaryDirectory(dir=work)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / ".gitmodules").write_text("path = chronicle\npath = chronicle-ios\n")
        self.swift = self.root / "chronicle-ios/chronicle"
        self.android = self.root / "chronicle/app/src/main/java"
        for folder in (self.swift, self.android):
            folder.mkdir(parents=True)

    def test_warm_query_follows_modified_new_and_removed_readers(self):
        source = self.swift / "Store.swift"
        source.write_text('''struct Store {
    static let key = "upload.retry"
    func save() { UserDefaults.standard.set(true, forKey: Store.key) }
    func seed() { db.run("CREATE TABLE IF NOT EXISTS queue(id INTEGER)") }
    func write() { db.run("INSERT OR IGNORE INTO queue VALUES (1)") }
    func read() { db.query("SELECT * FROM queue") }
    // func phantom() { db.query("SELECT * FROM queue") }
}''')

        def consumers(key):
            return {e["to"] for e in scan(self.root) if e["from"] == key and e["kind"] == "read"}

        rows = scan(self.root)
        self.assertEqual(consumers("iOS.queue"), {"iOS/chronicle/Store.read"})
        self.assertEqual([e["line"] for e in rows if e["kind"] == "write"], [3, 5])
        key = "iOS.UserDefaults.upload.retry"
        self.assertEqual(consumers(key), set())
        reader = self.swift / "Added.swift"
        reader.write_text("struct View { func status() { _ = UserDefaults.standard.bool(forKey: Store.key) } }")
        self.assertEqual(consumers(key), {"iOS/chronicle/View.status"})
        reader.write_text(reader.read_text().replace("Store.key", '"unrelated"'))
        self.assertEqual(consumers(key), set())
        self.assertEqual(consumers("iOS.UserDefaults.unrelated"), {"iOS/chronicle/View.status"})
        reader.unlink()
        self.assertEqual(consumers("iOS.UserDefaults.unrelated"), set())
        with (
            patch.dict(os.environ, CHRONICLE_AST_GREP="nonexistent-parser-for-graph-test"),
            self.assertRaises((ValueError, OSError)),
        ):
            scan(self.root)

    def test_missing_source_is_an_unresolved_scope(self):
        (self.root / ".gitmodules").unlink()
        edges = scan(self.root)
        self.assertEqual({row["section"] for row in edges}, {"Android", "iOS"})
        for edge in edges:
            self.assertEqual(edge["kind"], "unresolved")
            self.assertIsNone(edge["line"])
            self.assertIn("sources", edge["effect"])

    def test_swift_nested_defaults_and_temporary_tables(self):
        source = self.swift / "History.swift"
        source.write_text("""struct History {
    static let key = "hours"
    func cache() {
        let defaults = UserDefaults.standard
        defaults.set(defaults.integer(forKey: Self.key), forKey: "copy")
        db.run("CREATE TEMP TABLE snapshot(id INTEGER)")
        db.run("REPLACE INTO snapshot VALUES (4)")
        db.query("SELECT * FROM snapshot")
        print("Update your settings to join again.")
    }
}""")
        edges = [row for row in scan(self.root) if row["section"] == "iOS"]
        self.assertEqual({(e["from"], e["line"]) for e in edges if e["kind"] == "read"},
                         {("iOS.UserDefaults.hours", 5), ("iOS.snapshot", 8)})
        self.assertEqual({(e["to"], e["line"]) for e in edges if e["kind"] == "write"},
                         {("iOS.UserDefaults.copy", 5), ("iOS.snapshot", 7)})
        self.assertEqual(len(edges), 4)
        source.write_text("// unrelated change\n" + source.read_text())
        moved = [row for row in scan(self.root) if row["section"] == "iOS"]
        self.assertEqual(moved, [dict(e, line=e["line"] + 1) for e in edges])

    def test_view_and_trigger_bodies_are_the_consumers(self):
        (self.swift / "Database.swift").write_text('''struct Database {
    func bootstrap() {
        db.run("""
            CREATE TABLE log(id INTEGER);
            CREATE TEMP VIEW recent AS SELECT * FROM log;
            CREATE TRIGGER totals AFTER INSERT ON log BEGIN
                DELETE FROM log WHERE id < 1;
                INSERT INTO log VALUES (2);
            END;
            """)
    }
    func display() { db.query("SELECT * FROM recent") }
}''')
        edges = [row for row in scan(self.root) if row["section"] == "iOS"]
        self.assertEqual([(e["line"], e["from"], e["to"]) for e in edges], [
            (5, "iOS.log", "iOS.recent"),
            (7, "iOS.trigger.totals", "iOS.log"),
            (8, "iOS.trigger.totals", "iOS.log"),
            (12, "iOS.recent", "iOS/chronicle/Database.display"),
        ])

    def _copy_mobile_source(self, name):
        path = ROOT / name
        if not path.is_file():
            self.skipTest(f"Mobile source unavailable in this checkout: {name}")
        copy = self.root / name
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(path.read_bytes())
        return copy

    def test_real_shared_preferences_reader_redirect_and_revert(self):
        base = "chronicle/app/src/main/java/com/openlattice/chronicle/"
        source = self._copy_mobile_source(base + "preferences/StudyModuleAuthorization.kt")
        migration = self._copy_mobile_source(base + "collection/state/LocalSourceIdMigration.kt")
        original = source.read_text()
        module = "Android/app/AppliedOperationalModules."
        store = "Android.SharedPreferences.applied_operational_modules"

        def observed():
            return [r for r in scan(self.root) if r["file"].endswith(source.name)]

        baseline = observed()
        self.assertEqual({(r["when"], r["to"]) for r in baseline if r["from"] == store},
                         {("getSharedPreferences", module + "prefs"), ("getStringSet", module + "load")})
        self.assertEqual({r["when"] for r in baseline if r["to"] == store}, {"clear", "putStringSet"})
        self.assertEqual({r["when"] for r in baseline if "unresolved dynamic key" in r["effect"]},
                         {"getStringSet", "putStringSet"})
        self.assertEqual({r["when"] for r in baseline if r["kind"] == "unresolved"}, {"getStringSet", "putStringSet"})
        for row in baseline:
            self.assertIn(row["when"], original.splitlines()[row["line"] - 1])
        source.write_text(original.replace("prefs(context).getStringSet", 'context.getSharedPreferences("alternate", 0).getStringSet'))
        self.assertEqual({r["from"] for r in observed() if r["when"] == "getStringSet" and r["kind"] == "read"},
                         {"Android.SharedPreferences.alternate"})
        source.write_text(original.replace("prefs(context).getStringSet", "other(context).getStringSet"))
        self.assertFalse(any(r["when"] == "getStringSet" for r in observed()))
        source.write_text(original)
        self.assertEqual(observed(), baseline)
        migration.write_text(migration.read_text().replace('"applied_operational_modules"', '"renamed_store"'))
        self.assertEqual({r["from"] for r in observed() if r["kind"] == "read"},
                         {"Android.SharedPreferences.renamed_store"})

    def test_reminder_selectors_connect_private_reader_writer_and_clear(self):
        base = "chronicle/app/src/main/java/com/openlattice/chronicle/services/notifications/"
        worker = self._copy_mobile_source(base + "NotificationsWorker.kt")
        model = self._copy_mobile_source(base + "NotificationDetails.kt")
        enum = self._copy_mobile_source("chronicle/app/src/main/kotlin/com/openlattice/chronicle/constants/NotificationType.kt")
        original, builder = worker.read_text(), model.read_text()
        alarm = "Android.SharedPreferences.reminder_alarm_schedule.{NotificationDetails.requestCode()}"

        def linked(rows, family):
            return {(row["kind"], row["when"]) for row in rows
                    if row.get("runtime") and family in (row["from"], row["to"])}

        baseline = scan(self.root)
        self.assertEqual(sum(bool(row.get("runtime")) for row in baseline), 16)
        self.assertTrue(all("NotificationType (AWARENESS, QUESTIONNAIRE)" in row["runtime"]
                            for row in baseline if row.get("runtime")))
        options = enum.read_text()
        enum.write_text(options.replace("QUESTIONNAIRE", "OTHER"))
        current = scan(self.root)
        self.assertEqual(sum("NotificationType (AWARENESS, OTHER)" in row.get("runtime", "") for row in current), 16)
        self.assertEqual(linked(current, alarm), linked(baseline, alarm))
        enum.write_text(options)
        for suffix, value in [("", "Long"), (".posted", "Long"), (".rule", "String"), (".zone", "String")]:
            self.assertEqual(linked(baseline, alarm + suffix),
                             {("read", "get" + value), ("write", "put" + value), ("write", "remove")})
        start = original.index("private fun selectReminderOccurrence(")
        end = original.index("internal fun reminderAlarmIntent", start)
        worker.write_text(original[:start] + original[start:end].replace("key", "localName") + original[end:])
        self.assertEqual(linked(scan(self.root), alarm + ".rule"), linked(baseline, alarm + ".rule"))
        worker.write_text(original.replace("prefs.getString(ruleKey(key), null)", "null"))
        removed = scan(self.root)
        self.assertEqual(linked(removed, alarm + ".rule"), {("write", "putString"), ("write", "remove")})
        self.assertEqual(linked(removed, alarm + ".zone"), linked(baseline, alarm + ".zone"))
        worker.write_text(original.replace('"$key.rule"', '"$key.changed"'))
        redirected = scan(self.root)
        self.assertFalse(linked(redirected, alarm + ".rule"))
        self.assertEqual(linked(redirected, alarm + ".changed"), linked(baseline, alarm + ".rule"))
        worker.write_text(original)
        model.write_text(builder.replace(".hashCode()", ".unknown()"))
        unsupported = scan(self.root)
        self.assertEqual(sum(row["kind"] == "unresolved" and ".reminder_" in row["effect"] for row in unsupported), 16)
        self.assertFalse(any(row.get("runtime") for row in unsupported))
        model.write_text(builder)
        self.assertEqual(scan(self.root), baseline)

    def test_reminder_calls_require_package_or_import(self):
        app = "chronicle/app/src/main/java/com/openlattice/chronicle/"
        ctx = app + "services/notifications/"
        for name in ("NotificationDetails.kt", "NotificationsWorker.kt", "SurveyErasure.kt"):
            self._copy_mobile_source(ctx + name)
        receiver = self._copy_mobile_source(app + "receivers/lifecycle/SurveyNotificationsReceiver.kt")
        original = receiver.read_text()

        def sites():
            return [(r["file"].split("/")[-1], r["when"]) for r in scan(self.root)
                    if r["kind"] == "call" and r["file"].endswith(("SurveyErasure.kt", "SurveyNotificationsReceiver.kt"))]

        baseline = sites()
        self.assertIn(("SurveyErasure.kt", "write via NotificationsWorker.clearReminderAlarmState"), baseline)
        via = ("SurveyNotificationsReceiver.kt", "read via NotificationsWorker.claimReminderOccurrence")
        self.assertIn(via, baseline)
        self.assertIn(("SurveyNotificationsReceiver.kt", "write via NotificationsWorker.recordReminderUndelivered"), baseline)
        receiver.write_text(original.replace("services.notifications.claimReminderOccurrence", "other.claimReminderOccurrence"))
        self.assertNotIn(via, sites())
        receiver.write_text(original.replace(".claimReminderOccurrence", ".claimReminderOccurrence as reserve")
                           .replace("!claimReminderOccurrence(", "!reserve("))
        self.assertIn(via, sites())
        receiver.write_text(original + "\nfun claimReminderOccurrence(x: Any, y: Any) = false\n")
        self.assertNotIn(via, sites())
        receiver.write_text(original)
        self.assertEqual(sites(), baseline)

    def test_encrypted_reminder_codes_follow_store_and_key(self):
        base = "chronicle/{}/src/main/java/com/openlattice/chronicle/"
        helper = self._copy_mobile_source(base.format("collection-contracts") + "preferences/EncryptedPrefsHelper.kt")
        settings = self._copy_mobile_source(base.format("app") + "preferences/EnrollmentSettings.kt")
        erasure = self._copy_mobile_source(base.format("app") + "services/notifications/SurveyErasure.kt")
        code, keys, remove = helper.read_text(), settings.read_text(), erasure.read_text()

        def links(store="chronicle_encrypted_prefs", key="mobileReminderRequestCodes"):
            target = f"Android.SharedPreferences.{store}.{key}"
            return {(e["when"], e["to" if e["kind"] == "read" else "from"].rsplit(".", 1)[-1])
                    for e in scan(self.root) if target in (e["from"], e["to"])}

        expected = {("remove", "removeEnrollmentIdentity"), ("getStringSet", "getMobileReminderRequestCodes"), ("putStringSet", "setMobileReminderRequestCodes"),
                    ("getStringSet", "eraseSurveyArtifacts"), ("remove", "eraseSurveyArtifacts")}
        self.assertEqual(expected, links())
        self.assertIn(("putBoolean", "turnOnUserIdentificationSwitch"), links(key="identify_user"))
        settings.write_text(keys.replace(": EnrollmentPreferences(context)", ": Unrelated(context)"))
        self.assertNotIn(("putBoolean", "turnOnUserIdentificationSwitch"), links(key="identify_user"))
        settings.write_text(keys)
        helper.write_text(code.replace("chronicle_encrypted_prefs", "renamed"))
        self.assertFalse(links())
        self.assertTrue(expected <= links(store="renamed"))
        helper.write_text(code.replace("openEncryptedPrefs(context, ENCRYPTED_PREFS_FILE)", "unknown(context)"))
        self.assertFalse(links())
        helper.write_text(code.replace("context, ENCRYPTED_PREFS_FILE)", "context, chosenFile)"))
        self.assertFalse(links())
        self.assertTrue(any(e["kind"] == "unresolved" and e["to"].endswith(".getMobileReminderRequestCodes")
                            for e in scan(self.root)))
        helper.write_text(code)
        settings.write_text(keys.replace('"mobileReminderRequestCodes"', '"changed"'))
        self.assertFalse(links())
        self.assertTrue(expected <= links(key="changed"))
        settings.write_text(keys)
        erasure.write_text(remove.replace("import com.openlattice.chronicle.preferences.EncryptedPrefsHelper",
                                          "import unrelated.EncryptedPrefsHelper"))
        self.assertFalse(any(owner == "eraseSurveyArtifacts" for _, owner in links()))
        erasure.write_text(remove)
        self.assertEqual(expected, links())

    def test_encrypted_keys_follow_resources_constants_and_sensor_enum(self):
        base = "chronicle/collection-contracts/src/main/java/com/openlattice/chronicle/"
        app = "chronicle/app/src/main/java/com/openlattice/chronicle/"
        for name in ("preferences/EncryptedPrefsHelper.kt", "preferences/SensorSettings.kt", "constants/CollectionConstants.kt"):
            self._copy_mobile_source(base + name)
        for name in ("preferences/EnrollmentSettings.kt", "utils/UploadTimes.kt", "services/upload/UploadWorker.kt",
                     "collection/state/StorageAdmission.kt"):
            self._copy_mobile_source(app + name)
        xml = self._copy_mobile_source("chronicle/app/src/main/res/values/strings.xml")
        model = self._copy_mobile_source("chronicle-models/src/main/kotlin/com/openlattice/chronicle/android/AndroidSensorType.kt")
        prefix = "Android.SharedPreferences.chronicle_encrypted_prefs."

        def states():
            return {(r["when"], v.removeprefix(prefix)) for r in scan(self.root)
                    for v in (r["from"], r["to"]) if v.startswith(prefix)}

        baseline = states()
        for item in (("getString", "studyId"), ("getBoolean", "disable_oem_guidance_dialog"),
                     ("getStringSet", "sensor_enabled_types"), ("putStringSet", "sensor_enabled_types"),
                     ("getString", "com.openlattice.chronicle.upload.LastUpdated"),
                     ("putString", "com.openlattice.chronicle.upload.LatestTimestampUploaded")):
            self.assertIn(item, baseline)

        def actions(rows, suffix):
            return {verb for verb, key in rows if key == "sensor_rate_hz_" + suffix}

        self.assertEqual(actions(baseline, "accelerometer"), {"getInt", "putInt", "remove"})
        config, code = xml.read_text(), model.read_text()
        xml.write_text(config.replace(">disable_oem_guidance_dialog<", ">other_dialog<"))
        model.write_text(code.replace("accelerometer,", "newSensor,"))
        changed = states()
        self.assertNotIn(("getBoolean", "disable_oem_guidance_dialog"), changed)
        self.assertIn(("getBoolean", "other_dialog"), changed)
        self.assertFalse(actions(changed, "accelerometer"))
        self.assertEqual(actions(changed, "newSensor"), actions(baseline, "accelerometer"))
        model.write_text(code)
        xml.write_text(config)
        self.assertEqual(states(), baseline)

    def test_legacy_store_deletions_follow_file_and_device_context(self):
        app = "chronicle/app/src/main/java/com/openlattice/chronicle/"
        server = self._copy_mobile_source(app + "services/upload/ServerRelease.kt")
        ca = self._copy_mobile_source(app + "security/InvitedServerCa.kt")
        self._copy_mobile_source("chronicle/collection-contracts/src/main/java/com/openlattice/chronicle/preferences/EncryptedPrefsHelper.kt")
        original = server.read_text()
        current = ca.read_text()

        def deletions():
            return [e["to"] for e in scan(self.root) if e["when"] == "deleteSharedPreferences"]

        baseline = deletions()
        release = "Android.SharedPreferences.chronicle_server_release"
        protected = "Android.SharedPreferences.device.invited_server_ca"
        self.assertEqual(baseline.count(protected), 2)
        self.assertEqual(baseline.count(release), 2)
        self.assertIn("Android.SharedPreferences.chronicle_encrypted_prefs", baseline)
        ca.write_text(current.replace("val device = context.createDeviceProtectedStorageContext()", "val device = context"))
        self.assertEqual(deletions().count(protected), 1)
        self.assertIn("Android.SharedPreferences.invited_server_ca", deletions())
        ca.write_text(current)
        server.write_text(original.replace("deleteSharedPreferences(PREFS)", "deleteSharedPreferences(unknown)", 1))
        candidate = [e for e in scan(self.root) if e["when"] == "deleteSharedPreferences"]
        self.assertEqual(sum(e["to"] == release for e in candidate), 1)
        self.assertEqual(sum(e["kind"] == "unresolved" for e in candidate), 1)
        server.write_text(original)
        self.assertEqual(deletions(), baseline)

    def test_model_selectors_require_all_fields_and_key_builder(self):
        base = "chronicle/{}/src/main/java/com/openlattice/chronicle/"
        for name in ("preferences/StudyModuleAuthorization.kt", "collection/state/LocalSourceIdMigration.kt",
                     "services/upload/ServerRelease.kt", "services/upload/ProcessExitDiagnostics.kt",
                     "collection/state/ResearchPersistenceGate.kt"):
            self._copy_mobile_source(base.format("app") + name)
        fence = self._copy_mobile_source(base.format("app") + "collection/state/ResearchErasureFence.kt")
        model = self._copy_mobile_source(base.format("collection-base") + "storage/UploadServerEntity.kt")
        self._copy_mobile_source(base.format("collection-core") + "collection/core/ObservationScope.kt")
        self._copy_mobile_source(base.format("collection-lifecycle") + "collection/lifecycle/LifecycleDedupeStore.kt")
        self._copy_mobile_source(base.format("collection-contracts") + "models/ExtractedUsageEvent.kt")
        baseline = scan(self.root)
        links = [row for row in baseline if row.get("runtime")]
        self.assertEqual(len(links), 12)
        self.assertEqual(sum(".all.filterValues" in e["runtime"] for e in links), 2)
        self.assertEqual({e["to"].split("research_erasure_fence.")[-1] for e in links if "Historical IDs" in e["runtime"]},
                         {"stopped_at:{collecting}", "stopped_elapsed:{collecting}", "stopped_at:{collecting}:frame"})
        for selector in ("{ResearchErasureFence.enrollmentKey(…)}", "{UploadServerEntity.id}:{UploadServerEntity.createdAt}",
                         "{ObservationScope.key}", "{ExtractedUsageEvent.interactionType}:{ExtractedUsageEvent.activityClass}"):
            self.assertTrue(any(selector in row["from"] for row in links), selector)
        process = self.root / (base.format("app") + "services/upload/ProcessExitDiagnostics.kt")
        capture = process.read_text()
        stream = "snapshot.ownerKey:snapshot.generations[AndroidCollectionSource.UPLOAD_DIAGNOSTICS]"
        self.assertEqual(sum(stream in e["runtime"] for e in links), 2)
        process.write_text(capture.replace("AndroidCollectionSource.UPLOAD_DIAGNOSTICS", "AndroidCollectionSource.OTHER"))
        changed = scan(self.root)
        self.assertFalse(any(stream in r.get("runtime", "") for r in changed))
        self.assertEqual(sum("generations[AndroidCollectionSource.OTHER]" in r.get("runtime", "") for r in changed), 2)
        process.write_text(capture)
        original = fence.read_text()
        self.assertEqual(sum("participantId" in r["runtime"] for r in links), 2)
        fence.write_text(original.replace("${owner.participantId}", "${owner.unknownField}"))
        self.assertEqual(sum(r["kind"] == "unresolved" and "enrollmentKey" in r["effect"] for r in scan(self.root)), 2)
        fence.write_text(original.replace(".digest(", ".unknown("))
        self.assertEqual(sum(r["kind"] == "unresolved" and "enrollmentKey" in r["effect"] for r in scan(self.root)), 2)
        fence.write_text(original)
        fields = model.read_text()
        model.write_text(fields.replace("val createdAt:", "val changedAt:"))
        missing = [r for r in scan(self.root) if r["kind"] == "unresolved" and
                   ("enrollmentKey" in r["effect"] or "createdAt" in r["effect"])]
        self.assertEqual(len(missing), 3)
        model.write_text(fields)
        self.assertEqual(scan(self.root), baseline)

    def test_real_keychain_operations_and_revert(self):
        source = self._copy_mobile_source("chronicle-ios/chronicle/Models/Enrollment.swift")
        original = source.read_text()
        store = "iOS.Keychain.UploadServerCredentialStore.service"

        def observed():
            return [r for r in scan(self.root) if r["when"].startswith("SecItem")]

        baseline = observed()
        self.assertEqual([(r["kind"], r["when"]) for r in baseline if store in (r["from"], r["to"])],
                         [("read", "SecItemCopyMatching"), ("write", "SecItemUpdate"),
                          ("write", "SecItemAdd"), ("write", "SecItemDelete")])
        family = store + ".{baseQuery.account}"
        self.assertEqual([(r["kind"], r["when"]) for r in baseline if r.get("runtime") and family in (r["from"], r["to"])],
                         [(r["kind"], r["when"]) for r in baseline if store in (r["from"], r["to"])])
        self.assertFalse(any(r["kind"] == "unresolved" for r in baseline))
        source.write_text(original.replace("targetId", "alternateId"))
        self.assertEqual(observed(), baseline)
        source.write_text(original.replace("kSecAttrAccount as String: targetId", "kSecAttrAccount as String: computed(targetId)"))
        self.assertEqual(sum(r["kind"] == "unresolved" for r in observed()), 4)
        self.assertFalse(any(r.get("runtime") for r in observed()))
        for row in baseline:
            self.assertIn(row["when"], original.splitlines()[row["line"] - 1])
        source.write_text(original.replace("SecItemCopyMatching(", "lookup("))
        self.assertFalse(any(r["when"] == "SecItemCopyMatching" for r in observed()))
        source.write_text(original.replace("kSecAttrService as String: service", "kSecAttrService as String: alternate"))
        self.assertEqual({r["from"] for r in observed() if r["kind"] == "read"},
                         {"iOS.Keychain.UploadServerCredentialStore.alternate"})
        source.write_text(original.replace("newItem = query", "newItem = anotherQuery"))
        self.assertEqual([r["kind"] for r in observed() if r["when"] == "SecItemAdd"], ["unresolved"])
        source.write_text(original)
        self.assertEqual(observed(), baseline)

    def test_default_keychain_callback_follows_invocation_and_assignment(self):
        self._copy_mobile_source("chronicle-ios/chronicle/Models/UserSettingsKeys.swift")
        self._copy_mobile_source("chronicle-ios/chronicle/Models/Enrollment.swift")
        view = self._copy_mobile_source("chronicle-ios/chronicle/ViewModels/EnrollmentViewModel.swift")
        original = view.read_text()

        def callers():
            return [r for r in scan(self.root) if r["kind"] == "call"
                    and r["from"].endswith("EnrollmentViewModel.complete")
                    and r["to"].endswith("UploadServerCredentialStore.save")]

        baseline = callers()
        self.assertEqual(len(baseline), 1)
        self.assertIn("saveCredential(result.apiKey, target.id)", original.splitlines()[baseline[0]["line"] - 1])
        self.assertIn("default", baseline[0]["effect"])
        self.assertIn("UploadServerStore.existingTargetId", baseline[0]["effect"])
        view.write_text(original.replace("target.id) else", "other.id) else"))
        self.assertNotIn("UploadServerStore.existingTargetId", callers()[0]["effect"])
        for old, new in (("self.saveCredential = saveCredential", "self.saveCredential = custom"),
                         ("UploadServerCredentialStore.save(", "AnotherStore.save("),
                         ("guard saveCredential(", "guard alternate("),
                         ("guard saveCredential(", "let saveCredential = custom\n        guard saveCredential(")):
            view.write_text(original.replace(old, new))
            self.assertFalse(callers())
        view.write_text(original)
        self.assertEqual(callers(), baseline)

    def test_keychain_account_follows_saved_id_lookup_and_fallback(self):
        self._copy_mobile_source("chronicle-ios/chronicle/Models/UserSettingsKeys.swift")
        store = self._copy_mobile_source("chronicle-ios/chronicle/Models/Enrollment.swift")
        view = self._copy_mobile_source("chronicle-ios/chronicle/ViewModels/EnrollmentViewModel.swift")
        code, data = view.read_text(), store.read_text()
        account = "iOS.Keychain.UploadServerCredentialStore.service.{baseQuery.account}"

        def inputs():
            links = query(scan(self.root), account, "upstream", True)
            return {e["from"]: e for e in links if e["to"].endswith(".complete")
                    and e["from"].startswith("iOS/chronicle/UploadServerStore.")}, {
                        e["from"] for e in links if e["kind"] == "read" and e["from"].startswith("iOS.UserDefaults.")}

        lookup = "iOS/chronicle/UploadServerStore.existingTargetId"
        links, keys = inputs()
        self.assertEqual(set(links), {lookup})
        self.assertIn("UUID().uuidString", links[lookup]["effect"])
        self.assertIn("existingTargetId(", code.splitlines()[links[lookup]["line"] - 1])
        self.assertTrue({"iOS.UserDefaults.uploadServers", "iOS.UserDefaults.studyId"} <= keys)
        view.write_text(code.replace("existingTargetId(", "reuseId("))
        self.assertFalse(inputs()[0])
        store.write_text(data.replace("existingTargetId(", "reuseId("))
        self.assertEqual(set(inputs()[0]), {"iOS/chronicle/UploadServerStore.reuseId"})
        store.write_text(data)
        for old, new in (("all(defaults: defaults).first {", "unknown(defaults: defaults).first {"),
                         ("self.id = id", "self.id = other")):
            store.write_text(data.replace(old, new))
            view.write_text(code)
            self.assertFalse(inputs()[0])
        store.write_text(data)
        for old, new in (("target.id)", "target.other)"), ("?? UUID().uuidString,", "?? unknown(),"),
                         ("guard saveCredential(", "let target = alternate()\n        guard saveCredential(")):
            view.write_text(code.replace(old, new))
            self.assertFalse(inputs()[0])
        view.write_text(code)
        self.assertEqual(inputs(), (links, keys))

    def test_keychain_default_references_resolve_at_calls_and_follow_alternates(self):
        service = self._copy_mobile_source("chronicle-ios/chronicle/Models/Enrollment.swift")
        view = self._copy_mobile_source("chronicle-ios/chronicle/ViewModels/EnrollmentViewModel.swift")
        usage = self._copy_mobile_source("chronicle-ios/chronicle/ScreenTime/ScreenTimeUsageStore.swift")
        code = view.read_text()
        base = usage.read_text()

        def invocations():
            return [e for e in scan(self.root) if e["kind"] == "call" and "account selector" in e["effect"]]

        baseline = invocations()
        self.assertEqual(sum("account selector target.id" in e["effect"] for e in baseline), 4)
        self.assertEqual(sum("account selector targetId" in e["effect"] for e in baseline), 1)
        self.assertEqual(sum("account selector id" in e["effect"] for e in baseline), 1)
        self.assertEqual([e["file"] for e in baseline if "account selector targetId" in e["effect"]],
                         [service.relative_to(self.root).as_posix()])
        view.write_text(code.replace("credential(target.id)", "credential(target.other)"))
        self.assertEqual(sum("account selector target.other" in e["effect"] for e in invocations()), 2)
        view.write_text(code.replace("= UploadServerCredentialStore.apiKey(for:)", "= alternate"))
        self.assertFalse(any("Withdrawal.withdraw" in e["effect"] for e in invocations()))
        usage.write_text(base.replace("guard eraseCredential(target.id)", "let eraseCredential = other\n            guard eraseCredential(target.id)"))
        self.assertFalse(any("stopDestination" in e["effect"] for e in invocations()))
        view.write_text(code)
        usage.write_text(base)
        self.assertEqual(invocations(), baseline)

    def test_app_keychain_service_tracks_app_configurations_and_nil_fallback(self):
        source = self._copy_mobile_source("chronicle-ios/chronicle/Models/Enrollment.swift")
        project = self._copy_mobile_source("chronicle-ios/chronicle.xcodeproj/project.pbxproj")
        original, settings = source.read_text(), project.read_text()

        def services():
            return [(r["from"] if r["kind"] == "read" else r["to"], r["when"]) for r in scan(self.root)
                    if "possible service for" in r["effect"]]

        baseline = services()
        fallback = "iOS.Keychain.com.test.chronicle.upload-api-key"
        self.assertEqual({name for name, _ in baseline}, {fallback})
        self.assertEqual({action for _, action in baseline},
                         {"SecItemCopyMatching", "SecItemUpdate", "SecItemAdd", "SecItemDelete"})
        project.write_text(settings.replace("PRODUCT_BUNDLE_IDENTIFIER = com.test.chronicle;",
                                            "PRODUCT_BUNDLE_IDENTIFIER = qa.new;", 1))
        self.assertEqual(set(services()), set(baseline) | {("iOS.Keychain.qa.new.upload-api-key", a) for _, a in baseline})
        self.assertEqual(sum("qa.new.upload-api-key" in e.get("runtime", "") for e in scan(self.root)), 4)
        source.write_text(original.replace(").upload-api-key", ").changed"))
        self.assertEqual({name for name, _ in services()}, {"iOS.Keychain.qa.new.changed", "iOS.Keychain.com.test.chronicle.changed"})
        source.write_text(original)
        project.write_text(settings.replace("com.test.chronicle.screentimemonitor", "qa.unrelated"))
        self.assertEqual(services(), baseline)
        project.write_text(settings)
        self.assertEqual(services(), baseline)

    def test_independent_preferences_and_keychain_names(self):
        (self.android / "History.kt").write_text('''class History {
    fun read() = context.getSharedPreferences("history", 0).getString("stamp", null)
    fun other() = context.getSharedPreferences("other", 0).getString("stamp", null)
    fun dynamic(name: String) = context.getSharedPreferences(name, 0).edit().clear()
    // fun old() = context.getSharedPreferences("removed", 0).getString("stamp", null)
}''')
        (self.swift / "History.swift").write_text('''struct History {
    func forget() {
        let query = [kSecAttrService as String: service, kSecAttrAccount as String: "stamp"]
        SecItemDelete(query as CFDictionary)
        SecItemUpdate(unknown as CFDictionary, credentials as CFDictionary)
        // SecItemAdd(query as CFDictionary, nil)
    }
}''')
        rows = scan(self.root)
        self.assertEqual({r["to"] for r in rows if r["from"] == "Android.SharedPreferences.history.stamp"},
                         {"Android/app/History.read"})
        self.assertEqual({r["to"] for r in rows if r["from"] == "Android.SharedPreferences.other.stamp"},
                         {"Android/app/History.other"})
        self.assertEqual({r["to"] for r in rows if r["kind"] == "write"},
                         {"iOS.Keychain.History.service", "iOS.Keychain.History.service.stamp"})
        self.assertEqual({r["when"] for r in rows if r["kind"] == "unresolved"},
                         {"clear", "getSharedPreferences", "SecItemUpdate"})
        self.assertNotIn("credentials", str(rows))
        self.assertNotIn("removed", str(rows))

    def test_preferences_distinguish_device_protected_storage(self):
        (self.android / "State.kt").write_text('''private const val NAME = "state"
class Flags {
    private val device = context.createDeviceProtectedStorageContext().getSharedPreferences(NAME, 0)
    private val user = context.getSharedPreferences(NAME, 0)
    fun allowed() = device.getBoolean("allowed", false)
    fun enabled() = user.getBoolean("allowed", false)
}''')
        rows = [r for r in scan(self.root) if r["when"] == "getBoolean"]
        self.assertEqual({r["to"] for r in rows if r["from"] == "Android.SharedPreferences.device.state.allowed"},
                         {"Android/app/Flags.allowed"})
        self.assertEqual({r["to"] for r in rows if r["from"] == "Android.SharedPreferences.state.allowed"},
                         {"Android/app/Flags.enabled"})

    def test_real_readers_follow_qualified_calls_and_key_recipes(self):
        base = "chronicle/app/src/main/java/com/openlattice/chronicle/"
        self._copy_mobile_source(base + "preferences/StudyModuleAuthorization.kt")
        self._copy_mobile_source(base + "collection/state/LocalSourceIdMigration.kt")
        gate = self._copy_mobile_source(base + "collection/state/ResearchPersistenceGate.kt")
        enrollment = self._copy_mobile_source("chronicle-ios/chronicle/Models/Enrollment.swift")
        self._copy_mobile_source("chronicle-ios/chronicle/Research/ResearchCollection.swift")
        uploader = self._copy_mobile_source("chronicle-ios/chronicle/Research/ResearchUploader.swift")
        baseline = scan(self.root)

        def consumers(rows, adapter):
            return {row["to"] for row in rows if row["kind"] == "call" and row["from"] == adapter}

        android = "Android/app/AppliedOperationalModules.load"
        ios = "iOS/chronicle/UploadServerCredentialStore.apiKey"
        self.assertEqual(consumers(baseline, android), {"Android/app/ResearchPersistenceGate.captureStudyEnabledObservation"})
        self.assertIn("iOS/chronicle/UploadServerTarget.apiKey", consumers(baseline, ios))
        family = "Unresolved: iOS.UserDefaults.research.{source.rawValue}.lastUploadAt"
        self.assertTrue(any(e["from"] == family for e in baseline))
        originals = {path: path.read_text() for path in (gate, enrollment, uploader)}
        gate.write_text(originals[gate].replace("AppliedOperationalModules.load(", "AnotherStore.load("))
        enrollment.write_text(originals[enrollment].replace("UploadServerCredentialStore.apiKey(", "Alternate.apiKey("))
        uploader.write_text(originals[uploader].replace(".lastUploadAt\"", ".newTime\""))
        changed = scan(self.root)
        self.assertEqual(consumers(changed, android), set())
        self.assertEqual(consumers(changed, ios), set())
        self.assertFalse(any(family in (e["from"], e["to"]) for e in changed))
        self.assertTrue(any(e["from"] == family.replace("lastUploadAt", "newTime") for e in changed))
        for path, text in originals.items():
            path.write_text(text)
        self.assertEqual(scan(self.root), baseline)

    def test_real_bounded_sql_and_defaults_resolve_after_edit(self):
        journal = self._copy_mobile_source("chronicle-ios/chronicle/ScreenTime/QueueJournal.swift")
        self._copy_mobile_source("chronicle-ios/chronicle/Collection/ChronicleDiagnostics.swift")
        baseline = scan(self.root)
        writer = "iOS/chronicle/QueueJournal.forgetDestination"

        def deletions(rows):
            return {r["to"] for r in rows if r["from"] == writer and r["when"] == "DELETE FROM"}

        self.assertIn("iOS.peers", deletions(baseline))
        self.assertIn("iOS.retired", deletions(baseline))
        self.assertEqual(len({r["from"] for r in baseline if r["to"].endswith("ChronicleDiagnostics.version")
                              and r["kind"] == "read"}), 2)
        original = journal.read_text()
        journal.write_text(original.replace('["peers", "retired",', '["retired",'))
        self.assertEqual(deletions(scan(self.root)), deletions(baseline) - {"iOS.peers"})
        journal.write_text(original)
        self.assertEqual(scan(self.root), baseline)

    def test_real_android_imports_keep_only_visible_preferences(self):
        base = "chronicle/app/src/main/java/com/openlattice/chronicle/collection/"
        self._copy_mobile_source(base + "UnlinkedActivityHealth.kt")
        self._copy_mobile_source(base + "device/HealthConnectScopeStore.kt")
        contract = self._copy_mobile_source(base + "activity/ActivityRegistrationContract.kt")
        baseline = scan(self.root)
        state = "Android.SharedPreferences.activity_registration_scopes"
        self.assertTrue(any(e["to"] == state and e["when"] == "remove" for e in baseline))
        original = contract.read_text()
        contract.write_text(original.replace("activity_registration_scopes", "replacement_store"))
        changed = scan(self.root)
        self.assertFalse(any(e["to"] == state for e in changed))
        self.assertTrue(any(e["to"] == "Android.SharedPreferences.replacement_store" for e in changed))
        contract.write_text(original)
        self.assertEqual(scan(self.root), baseline)

    def test_real_sql_trigger_membership_follows_enum_edits(self):
        base = "chronicle/collection-base/src/main/java/com/openlattice/chronicle/storage/"
        tables = self._copy_mobile_source(base + "UploadQueueTable.kt")
        self._copy_mobile_source(base + "UploadQueueEvidence.kt")

        def writers():
            return {r["from"] for r in scan(self.root) if r["to"] == "Android.upload_queue_evidence"
                    and r["when"] == "INSERT INTO" and r["from"].startswith("Android.trigger.capture_")}

        baseline = writers()
        self.assertIn("Android.trigger.capture_dataQueue_version", baseline)
        self.assertNotIn("Android.trigger.capture_upload_diagnostics_version", baseline)
        original = tables.read_text()
        tables.write_text(original.replace('USAGE("dataQueue", listOf("data"))',
                                           'USAGE("dataQueue", listOf("data"), uploaded = false)'))
        self.assertEqual(writers(), baseline - {"Android.trigger.capture_dataQueue_version"})
        tables.write_text(original)
        self.assertEqual(writers(), baseline)

    def test_real_android_queue_guards_and_branches(self):
        storage = "chronicle/collection-base/src/main/java/com/openlattice/chronicle/storage/"
        app = "chronicle/app/src/main/java/com/openlattice/chronicle/"
        tables = self._copy_mobile_source(storage + "UploadQueueTable.kt")
        hard_stop = self._copy_mobile_source(app + "collection/state/CollectionHardStop.kt")
        self._copy_mobile_source(app + "collection/state/StopCounts.kt")
        self._copy_mobile_source(app + "collection/state/CaptureWindowQueue.kt")
        self._copy_mobile_source(app + "collection/state/CollectionLoopCoordinator.kt")
        self._copy_mobile_source(app + "services/upload/PolicyErasureDiagnostics.kt")
        self._copy_mobile_source(app + "services/upload/QueueUpload.kt")
        self._copy_mobile_source(app + "collection/battery/BatteryUploadWorker.kt")
        for path in (ROOT / storage).glob("*.kt"):
            if "@Entity" in path.read_text():
                self._copy_mobile_source(str(path.relative_to(ROOT)))

        def targets(rows, suffix):
            return {e["to"] if e["kind"] == "write" else e["from"] for e in rows
                    if "Kotlin queue bindings" in e["effect"] and (e["from"].endswith(suffix) or e["to"].endswith(suffix))}

        baseline = scan(self.root)
        battery = "Android.battery_samples"
        self.assertIn(battery, targets(baseline, ".heldSampleIds"))
        for method in (".dropSamplesInside", ".settleSample", ".recordPolicyErasureInTransaction"):
            self.assertIn(battery, targets(baseline, method))
            self.assertNotIn("Android.dataQueue", targets(baseline, method))
        self.assertIn("Android.dataQueue", targets(baseline, ".clearResumableCopies"))
        self.assertNotIn("Android.dataQueue", targets(baseline, ".countTable"))
        self.assertNotIn("Android.sensor_samples", targets(baseline, ".countTable"))
        self.assertNotIn("Android.backup_payload", targets(baseline, ".clearQueues"))
        self.assertIn("Android.backup_copy", targets(baseline, ".clearQueues"))
        self.assertNotIn(battery, targets(baseline, ".clearStopped"))

        original = tables.read_text()
        enabled = 'USAGE("dataQueue", listOf("data"))'
        tables.write_text(original.replace(enabled, enabled[:-1] + ", uploaded = false)"))
        changed = scan(self.root)
        self.assertNotIn("Android.dataQueue", targets(changed, ".clearResumableCopies"))
        self.assertIn("Android.dataQueue", targets(changed, ".clearStopped"))
        self.assertEqual(targets(baseline, ".dropSamplesInside"), targets(changed, ".dropSamplesInside"))
        tables.write_text(original)
        branch = hard_stop.read_text()
        hard_stop.write_text(branch.replace('"backup_payload" -> Unit', '"backup_payload", "userQueue" -> Unit'))
        self.assertNotIn("Android.userQueue", targets(scan(self.root), ".clearQueues"))
        hard_stop.write_text(branch)
        self.assertEqual(scan(self.root), baseline)

    def test_swift_literal_calls_and_case_loops_track_current_enum(self):
        path = "chronicle-ios/chronicle/"
        schema = self._copy_mobile_source(path + "Generated/ChronicleDomainContracts.swift")
        self._copy_mobile_source(path + "Research/ResearchCollection.swift")
        self._copy_mobile_source(path + "Research/ResearchUploader.swift")
        collector = self._copy_mobile_source(path + "Research/ScreenStateCollector.swift")
        source, declarations = collector.read_text(), schema.read_text()

        def keys(rows):
            return {(e["kind"], e["from"] if e["kind"] == "read" else e["to"])
                    for e in rows if e["file"].endswith(collector.name) and e["kind"] in ("read", "write")
                    and " via ResearchSourceActivity.recorded" in e["when"]}

        baseline = scan(self.root)
        old = "iOS.UserDefaults.research.ios_screen_state.lastRecordedAt"
        new = old.replace("screen_state", "battery")
        self.assertEqual(keys(baseline), {("read", old), ("write", old)})
        self.assertTrue(any(e["to"] == new and e["when"] == "removeObject" and schema.name in e["effect"] for e in baseline))
        self.assertTrue(any("{IosSource.rawValue}" in e["from"] and e["kind"] == "unresolved" for e in baseline))
        collector.write_text(source.replace("recorded(.screenState,", "recorded(.battery,"))
        self.assertEqual(keys(scan(self.root)), {("read", new), ("write", new)})
        schema.write_text(declarations.replace('"ios_battery"', '"test_case"'))
        self.assertEqual(keys(scan(self.root)), {(kind, new.replace("ios_battery", "test_case")) for kind in ("read", "write")})
        collector.write_text(source.replace("ResearchSourceActivity.recorded(", "Unrelated.recorded("))
        self.assertEqual(keys(scan(self.root)), set())
        schema.write_text(declarations)
        collector.write_text(source)
        self.assertEqual(scan(self.root), baseline)

    def test_swift_status_ternary_and_open_callers(self):
        root = "chronicle-ios/chronicle/"
        self._copy_mobile_source(root + "Generated/ChronicleDomainContracts.swift")
        self._copy_mobile_source(root + "Research/ResearchCollection.swift")
        self._copy_mobile_source(root + "Research/ResearchUploader.swift")
        view = self._copy_mobile_source(root + "Views/ResearchViews.swift")
        collector = self._copy_mobile_source(root + "Research/ScreenStateCollector.swift")
        baseline = scan(self.root)
        original, call = view.read_text(), collector.read_text()

        def reads(rows):
            return {e["from"] for e in rows if e["to"] in {"iOS/chronicle/ResearchSourceActivity.lastRecordedAt",
                                                           "iOS/chronicle/ResearchUploader.lastUploadAt"} and e["kind"] == "read"}

        def exact_writes(rows):
            return {e["to"] for e in rows if e["from"] == "iOS/chronicle/ResearchSourceActivity.recorded" and e["kind"] == "write"}

        for suffix in ("lastRecordedAt", "lastUploadAt"):
            self.assertNotIn(f"iOS.UserDefaults.research.ios_screen_time.{suffix}", reads(baseline))
            self.assertIn(f"iOS.UserDefaults.research.ios_battery.{suffix}", reads(baseline))
        self.assertIn("iOS.UserDefaults.research.ios_screen_state.lastRecordedAt", exact_writes(baseline))
        view.write_text(original.replace("let screenTime = source == .screenTime", "let screenTime = source == .battery"))
        changed = reads(scan(self.root))
        self.assertIn("iOS.UserDefaults.research.ios_screen_time.lastUploadAt", changed)
        self.assertNotIn("iOS.UserDefaults.research.ios_battery.lastUploadAt", changed)
        view.write_text(original)
        collector.write_text(call.replace("recorded(.screenState,", "recorded(runtime,"))
        unknown = scan(self.root)
        self.assertFalse(exact_writes(unknown))
        self.assertTrue(any("{IosSource.rawValue}.lastRecordedAt" in e["to"] and e["kind"] == "unresolved" for e in unknown))
        collector.write_text(call)
        self.assertEqual(scan(self.root), baseline)

    def test_swift_generic_queue_defaults_retain_unproven_inputs(self):
        root = "chronicle-ios/chronicle/"
        self._copy_mobile_source(root + "Generated/ChronicleDomainContracts.swift")
        self._copy_mobile_source(root + "Research/ResearchUploader.swift")
        self._copy_mobile_source(root + "Research/ResearchRowQueue.swift")
        rows = self._copy_mobile_source(root + "Research/ResearchRows.swift")
        caller = self._copy_mobile_source(root + "ScreenTime/ScreenTimeCaptureAndUpload.swift")
        model, call = rows.read_text(), caller.read_text()

        def writes(edges):
            return {e["to"] for e in edges if e["from"].endswith("/ResearchUploader.uploadAll")
                    and ".lastUploadAt" in e["to"] and e["kind"] == "write"}

        baseline = scan(self.root)
        expected = "iOS.UserDefaults.research.ios_battery.lastUploadAt"
        self.assertIn(expected, writes(baseline))
        self.assertEqual(len(writes(baseline)), 7)
        rows.write_text(model.replace("static let source = IosSource.battery", "static let source = IosSource.screenTime"))
        self.assertEqual(writes(scan(self.root)), (writes(baseline) - {expected}) | {expected.replace("battery", "screen_time")})
        rows.write_text(model.replace("typealias BatteryRow =", "typealias OtherRow ="))
        self.assertFalse(writes(scan(self.root)))
        rows.write_text(model)
        caller.write_text(call.replace("ResearchUploader.uploadAll()", "ResearchUploader.uploadAll(queues: supplied)"))
        edges = scan(self.root)
        self.assertFalse(writes(edges))
        self.assertEqual(sum("{IosSource.rawValue}.lastUploadAt" in e["to"] and e["kind"] == "unresolved" for e in edges), 2)
        caller.write_text(call)
        self.assertEqual(scan(self.root), baseline)

    def test_android_private_loop_arguments_and_unknown_forwarding(self):
        base = "chronicle/app/src/{}/java/com/openlattice/chronicle/collection/"
        self._copy_mobile_source("chronicle-models/src/main/kotlin/com/openlattice/chronicle/collection/AndroidCollectionSource.kt")
        self._copy_mobile_source(base.format("main") + "state/LocalSourceIdMigration.kt")
        self._copy_mobile_source(base.format("main") + "state/CaptureRegistrationStatus.kt")
        self._copy_mobile_source(base.format("main") + "activity/ActivityRegistrationContract.kt")
        activity = self._copy_mobile_source(base.format("research") + "activity/SleepActivityCaptureController.kt")
        original = activity.read_text()

        def writes(rows):
            return {e["to"] for e in rows if e["from"].endswith(".registrationIntent") and e["kind"] == "write"
                    and e["to"].startswith("Android.SharedPreferences.activity_registration_scopes.")}

        baseline = scan(self.root)
        old = "Android.SharedPreferences.activity_registration_scopes.android_sleep_segments"
        new = "Android.SharedPreferences.activity_registration_scopes.android_battery"
        self.assertIn(old, writes(baseline))
        self.assertNotIn(new, writes(baseline))
        activity.write_text(original.replace("AndroidCollectionSource.SLEEP_SEGMENTS)) {", "AndroidCollectionSource.BATTERY)) {"))
        changed = writes(scan(self.root))
        self.assertIn(new, changed)
        self.assertNotIn(old, changed)
        activity.write_text(original.replace("register(appContext, module, request)", "register(appContext, runtimeModule, request)"))
        open_rows = scan(self.root)
        self.assertFalse(writes(open_rows))
        self.assertTrue(any(e["from"].endswith(".registrationIntent") and e["kind"] == "unresolved" for e in open_rows))
        activity.write_text(original)
        self.assertEqual(scan(self.root), baseline)

    def test_android_id_migration_follows_list_map_and_enum(self):
        app = "chronicle/app/src/main/java/com/openlattice/chronicle/collection/state/"
        ids = self._copy_mobile_source(app + "LocalSourceIdMigration.kt")
        mapping = self._copy_mobile_source("chronicle/collection-base/src/main/java/com/openlattice/chronicle/storage/SourceIdMigration.kt")
        model = self._copy_mobile_source("chronicle-models/src/main/kotlin/com/openlattice/chronicle/collection/AndroidCollectionSource.kt")
        self._copy_mobile_source(app + "CaptureRegistrationStatus.kt")
        original, translations = ids.read_text(), mapping.read_text()

        def episodes(rows):
            prefix = "Android.SharedPreferences.capture_registration_episode_"
            return {e["from"].removeprefix(prefix) for e in rows if e["when"] == "all" and e["from"].startswith(prefix)}

        def copied(rows):
            return {e["to"].split("capture_registration_episode_")[-1].split(".")[0] for e in rows
                    if e["kind"] == "write" and "capture_registration_episode_" in e["to"] and e["when"] == "putLong"}

        baseline = scan(self.root)
        self.assertEqual(episodes(baseline), {"activity_recognition", "sleep", "android_activity_recognition", "android_sleep_segments"})
        self.assertEqual(copied(baseline), {"android_activity_recognition", "android_sleep_segments"})
        migrated = [e for e in baseline if e["to"].endswith(".{entries.key}")]
        self.assertEqual(len(migrated), 14)
        self.assertTrue(all("old.all" in e["runtime"] and "migrateEpisodeFile" in e["effect"] for e in migrated))
        self.assertTrue(any(model.name in e["effect"] and mapping.name in e["effect"] for e in baseline))
        self.assertEqual({e["when"] for e in baseline if "capture_registration_status.{AndroidCollectionSource.id}" in e["to"]},
                         {"putString", "remove"})
        ids.write_text(original.replace('listOf("sleep", "activity_recognition")', 'listOf("sleep")'))
        narrowed = scan(self.root)
        self.assertEqual(episodes(narrowed), {"sleep", "android_sleep_segments"})
        self.assertEqual(copied(narrowed), {"android_sleep_segments"})
        mapping.write_text(translations.replace('"sleep" to AndroidCollectionSource.SLEEP_SEGMENTS',
                                                '"sleep" to AndroidCollectionSource.ACTIVITY_RECOGNITION'))
        redirected = scan(self.root)
        self.assertEqual(episodes(redirected), {"sleep", "android_activity_recognition"})
        self.assertEqual(copied(redirected), {"android_activity_recognition"})
        ids.write_text(original.replace('listOf("sleep", "activity_recognition")', 'listOf(dynamicId)'))
        unknown = scan(self.root)
        self.assertFalse(episodes(unknown))
        self.assertFalse(copied(unknown))
        self.assertTrue(any("{oldId}" in e["from"] and e["kind"] == "unresolved" for e in unknown))
        self.assertTrue(any("{current.id}" in e["to"] and e["kind"] == "unresolved" for e in unknown))
        ids.write_text(original)
        mapping.write_text(translations)
        self.assertEqual(scan(self.root), baseline)

    def test_private_preferences_collections_keep_store_and_selector_together(self):
        base = "chronicle/app/src/main/java/com/openlattice/chronicle/collection/state/"
        migration = self._copy_mobile_source(base + "LocalSourceIdMigration.kt")
        self._copy_mobile_source(base + "ResearchErasureFence.kt")
        self._copy_mobile_source("chronicle/collection-base/src/main/java/com/openlattice/chronicle/storage/SourceIdMigration.kt")
        self._copy_mobile_source("chronicle-models/src/main/kotlin/com/openlattice/chronicle/collection/AndroidCollectionSource.kt")
        original = migration.read_text()

        def links():
            return {(e["when"], e["kind"], e["to"].removeprefix("Android.SharedPreferences.")) for e in scan(self.root)
                    if e["file"].endswith(migration.name)}

        baseline = links()
        for expected in ("research_erasure_fence.floor:android_battery", "expansion_pull_schedule.interval_android_battery",
                         "capture_registration_status.android_battery"):
            self.assertIn(("putLong", "write", expected), baseline)
            self.assertIn(("putStringSet", "write", expected + ":frame"), baseline)
        self.assertNotIn(("putLong", "write", "research_erasure_fence.interval_android_battery"), baseline)
        self.assertIn(("remove", "write", "research_erasure_fence.floor:battery_telemetry:frame"), baseline)
        self.assertIn(("remove", "write", "expansion_pull_schedule.claim_time_use_diary"), baseline)
        self.assertNotIn(("putLong", "write", "expansion_pull_schedule.claim_time_use_diary"), baseline)
        self.assertIn(("putStringSet", "write", "research_erasure_fence.collecting"), baseline)
        self.assertNotIn(("putStringSet", "write", "applied_operational_modules.collecting"), baseline)
        applied = [e for e in scan(self.root) if "applied_operational_modules.{" in e["to"] + e["from"]]
        self.assertEqual({(e["when"], e["kind"]) for e in applied}, {("getStringSet", "read"), ("putStringSet", "write")})
        self.assertTrue(all(".all.filterValues" in e["runtime"] for e in applied))
        migration.write_text(original.replace('"floor:"', '"edited:"').replace('FENCE_ID_SETS)', 'listOf("other"))'))
        changed = links()
        self.assertIn(("putLong", "write", "research_erasure_fence.edited:android_battery"), changed)
        self.assertNotIn(("putLong", "write", "research_erasure_fence.floor:android_battery"), changed)
        self.assertIn(("putStringSet", "write", "research_erasure_fence.other"), changed)
        migration.write_text(original.replace("fence, FENCE_KEY_PREFIXES", "fence, configured()"))
        unsupported = links()
        self.assertNotIn(("putLong", "write", "research_erasure_fence.floor:android_battery"), unsupported)
        self.assertTrue(any(verb == "putLong" and kind == "unresolved" and "research_erasure_fence" in dest
                            for verb, kind, dest in unsupported))
        migration.write_text(original.replace("migrateKeySuffixes(fence,", "val FENCE_KEY_PREFIXES = configured()\n        migrateKeySuffixes(fence,"))
        self.assertNotIn(("putLong", "write", "research_erasure_fence.floor:android_battery"), links())
        migration.write_text(original.replace("RetiredModuleIds.current(storedId)", "anotherMapper(storedId)"))
        unmapped = links()
        self.assertNotIn(("putLong", "write", "research_erasure_fence.floor:android_battery"), unmapped)
        self.assertTrue(any(verb == "putLong" and kind == "unresolved" for verb, kind, _ in unmapped))
        migration.write_text(original)
        self.assertEqual(links(), baseline)

    def test_android_entry_loop_and_open_parameters_are_distinct(self):
        source = self._copy_mobile_source("chronicle-models/src/main/kotlin/com/openlattice/chronicle/collection/HealthConnectRecordType.kt")
        app = "chronicle/app/src/{}/java/com/openlattice/chronicle/collection/device/"
        self._copy_mobile_source(app.format("main") + "HealthConnectScopeStore.kt")
        health = self._copy_mobile_source(app.format("research") + "AndroidHealthMetricSource.kt")
        original = source.read_text()
        old = "Android.SharedPreferences.chronicle_health_connect.boot:steps"
        baseline = scan(self.root)
        self.assertTrue(any(e["from"] == old and source.name in e["effect"] for e in baseline))
        computed = "Android.SharedPreferences.chronicle_health_connect.seen_records:steps"
        self.assertTrue(any(e["from"] == computed and "HealthConnectScopeStore.kt:" in e["effect"] for e in baseline))
        adapter = health.read_text()
        health.write_text(adapter.replace("HealthConnectScopeStore.of(appContext).read()", "readUnknown()"))
        unknown = scan(self.root)
        self.assertFalse(any(e["from"] == computed for e in unknown))
        self.assertTrue(any(e["kind"] == "unresolved" and "{HealthConnectRecordType.id}" in e["from"] for e in unknown))
        health.write_text(adapter)
        source.write_text(original.replace('STEPS("steps")', 'STEPS("changed")'))
        changed = scan(self.root)
        self.assertFalse(any(old in (e["from"], e["to"]) for e in changed))
        self.assertTrue(any(e["from"] == old.replace("steps", "changed") for e in changed))
        source.write_text(original)
        code = health.read_text()
        health.write_text(code.replace('"boot:${type.id}"', '"boot:${type.id}:$runtime"'))
        partial = [e for e in scan(self.root) if ".boot:" in e["from"]]
        self.assertTrue(partial)
        self.assertTrue(all(e["kind"] == "unresolved" and "{runtime}" in e["from"] for e in partial))
        health.write_text(code)
        self.assertEqual(scan(self.root), baseline)

    def test_request_path_scopes_follow_generated_route_and_forwarded_url(self):
        client = self._copy_mobile_source("chronicle-ios/chronicle/Utilities/ApiClient.swift")
        utils = self._copy_mobile_source("chronicle-ios/chronicle/Utilities/ApiUtils.swift")
        routes = self._copy_mobile_source("chronicle-ios/chronicle/Generated/ChronicleRoutes.swift")
        self._copy_mobile_source("chronicle-ios/chronicle/Research/ResearchUploader.swift")
        code, helpers, paths = client.read_text(), utils.read_text(), routes.read_text()

        def calls():
            return [r for r in scan(self.root) if r["kind"] == "call"
                    and r["when"] in ("read via ApiClient.perform", "read via ApiClient.uploadDeferred")]

        baseline = calls()
        self.assertEqual(sum("request scope" in r["effect"] for r in baseline), 12)
        self.assertEqual(sum("ResearchUploader.liveTransport" in r["effect"] for r in baseline), 2)
        self.assertEqual(sum("last segment screen-time " in r["effect"] for r in baseline), 2)
        routes.write_text(paths.replace('"screen-time",', '"redirected",'))
        self.assertEqual(sum("last segment redirected " in r["effect"] for r in calls()), 2)
        utils.write_text(helpers.replace("path: ChronicleRoutes.iosScreenTimeUpload(", "path: Other.unknown("))
        self.assertFalse(any("last segment redirected " in r["effect"] for r in calls()))
        routes.write_text(paths)
        utils.write_text(helpers)
        client.write_text(code.replace("!uploadDeferred(url)", "!unrelated(url)"))
        self.assertEqual(sum("last segment screen-time " in r["effect"] for r in calls()), 1)
        client.write_text(code.replace("let url = request.url else", "let url = alternate.url else"))
        self.assertFalse(any(r["when"].endswith(".perform") for r in calls()))
        client.write_text(code)
        self.assertEqual(calls(), baseline)

    def test_retry_keys_keep_the_runtime_scope_and_follow_the_prefix(self):
        file = self._copy_mobile_source("chronicle-ios/chronicle/Utilities/ApiClient.swift")
        original = file.read_text()
        prefix = "iOS.UserDefaults.uploadWait"

        def sites(rows, name):
            return {r["when"] for r in rows if name in (r["from"], r["to"])}

        baseline = scan(self.root)
        self.assertEqual(sites(baseline, prefix), {"object", "removeObject", "set"})
        self.assertEqual(sites([r for r in baseline if r.get("runtime")], f"{prefix}.{{ApiClient.key(…)}}"), sites(baseline, prefix))
        origin = prefix + ".{ApiClient.key(origin)}"
        route = prefix + '.{ApiClient.key(origin + "/" + url.lastPathComponent)}'
        legacy = prefix + ".{ApiClient.key(url.absoluteString)}"
        self.assertEqual(sites(baseline, origin), {"object", "removeObject", "set"})
        self.assertEqual(sites(baseline, route), sites(baseline, origin))
        self.assertEqual(sites(baseline, legacy), {"object", "removeObject"})
        file.write_text(original.replace("scope = server", "scope = route"))
        narrowed = scan(self.root)
        self.assertEqual(sites(narrowed, origin), {"object", "removeObject"})
        self.assertEqual(sites(narrowed, route), sites(baseline, route))
        file.write_text(original.replace(", key(url.absoluteString)", ""))
        self.assertFalse(sites(scan(self.root), legacy))
        file.write_text(original.replace("key(url.absoluteString)", "key(url.path)"))
        redirected = scan(self.root)
        self.assertFalse(sites(redirected, legacy))
        self.assertEqual(sites(redirected, prefix + ".{ApiClient.key(url.path)}"), sites(baseline, legacy))
        file.write_text(original.replace("key(url.absoluteString)", "unknown()"))
        missing = scan(self.root)
        self.assertFalse(sites(missing, legacy))
        self.assertEqual(sites(missing, "Unresolved: iOS.UserDefaults.mapped key"), {"object", "removeObject"})
        self.assertEqual(sites(missing, origin), sites(baseline, origin))
        file.write_text(original.replace(".compactMap(deadline)", ".compactMap(other)"))
        self.assertFalse(sites(scan(self.root), legacy))
        file.write_text(original.replace("SHA256.hash(data: Data(scope.utf8))", "unknown()"))
        unsupported = scan(self.root)
        self.assertEqual(sites(unsupported, f"Unresolved: {prefix}.{{ApiClient.key(…)}}"), sites(baseline, prefix))
        self.assertFalse(any(r.get("runtime") for r in unsupported))
        file.write_text(original.replace('"uploadWait."', '"other."'))
        changed = scan(self.root)
        self.assertFalse(sites(changed, prefix))
        self.assertEqual(sites(changed, "iOS.UserDefaults.other"), sites(baseline, prefix))
        file.write_text(original.replace("scope = server", "scope = unknown"))
        self.assertFalse(sites(scan(self.root), prefix))
        file.write_text(original)
        self.assertEqual(scan(self.root), baseline)

    def test_android_scheduling_calls_and_model_flags(self):
        base = "chronicle/app/src/{}/java/com/openlattice/chronicle/collection/"
        model = self._copy_mobile_source("chronicle-models/src/main/kotlin/com/openlattice/chronicle/collection/AndroidCollectionSource.kt")
        for path in ("device/ExpansionPullSchedule.kt", "device/ExpansionCollectionWorker.kt",
                     "state/CollectionLoopCoordinator.kt", "state/LocalSourceIdMigration.kt"):
            self._copy_mobile_source(base.format("main") + path)
        battery = self._copy_mobile_source(base.format("main") + "battery/BatteryCollectionWorker.kt")
        self._copy_mobile_source(base.format("googleServices") + "DistributionCollectionContributions.kt")
        self._copy_mobile_source(base.format("research") + "ActivityHealthCollectors.kt")
        original, schema = battery.read_text(), model.read_text()
        prefix = "Android.SharedPreferences.expansion_pull_schedule."

        def writes(rows, op):
            return {r["to"].removeprefix(prefix) for r in rows if r["kind"] == "write" and r["to"].startswith(prefix)
                    and r["from"].endswith("." + op)}

        baseline = scan(self.root)
        self.assertEqual(writes(baseline, "claimIfDue"), {"claim_android_battery"})
        self.assertTrue(any(e["kind"] == "call" and e["to"].endswith("ExpansionPullSchedule.completeClaim")
                            and e["file"].endswith("BatteryCollectionWorker.kt") for e in baseline))
        self.assertEqual(len(writes(baseline, "markRan")), 4)
        self.assertEqual(len(writes(baseline, "setIntervalSeconds")), 5)
        model.write_text(schema.replace("intervalGated = true", "intervalGated = false", 1))
        self.assertEqual(len(writes(scan(self.root), "setIntervalSeconds")), 4)
        model.write_text(schema)
        battery.write_text(original.replace("claimIfDue(AndroidCollectionSource.BATTERY)", "claimIfDue(AndroidCollectionSource.CONNECTIVITY)"))
        changed = scan(self.root)
        self.assertEqual(writes(changed, "claimIfDue"), {"claim_android_connectivity"})
        self.assertEqual(writes(changed, "markRan"), writes(baseline, "markRan"))
        battery.write_text(original.replace("claimIfDue(AndroidCollectionSource.BATTERY)", "claimIfDue(dynamic)"))
        unknown = scan(self.root)
        self.assertFalse(writes(unknown, "claimIfDue"))
        self.assertTrue(any(e["from"].endswith(".claimIfDue") and e["kind"] == "unresolved" for e in unknown))
        battery.write_text(original)
        self.assertEqual(scan(self.root), baseline)

    def test_editor_arguments_follow_distinct_suspension_and_module_stops(self):
        state = "chronicle/{}/src/main/java/com/openlattice/chronicle/collection/state/"
        source = self._copy_mobile_source(state.format("app") + "ResearchErasureFence.kt")
        self._copy_mobile_source(state.format("app") + "LocalSourceIdMigration.kt")
        self._copy_mobile_source(state.format("collection-core") + "CollectionStateMachine.kt")
        self._copy_mobile_source("chronicle-models/src/main/kotlin/com/openlattice/chronicle/collection/AndroidCollectionSource.kt")
        original = source.read_text()
        base = "Android.SharedPreferences.research_erasure_fence."

        def edges():
            return {(e["when"], v.removeprefix(base)) for e in scan(self.root)
                    for v in (e["from"], e["to"]) if v.startswith(base)}

        baseline = edges()
        for key in ("suspended_at", "suspended_elapsed", "stopped_at:android_battery", "stopped_elapsed:android_battery"):
            self.assertIn(("getLong", key), baseline)
            self.assertIn(("remove", key), baseline)
        self.assertIn(("putLong", "suspended_elapsed"), baseline)
        self.assertIn(("putString", "suspended_at:frame"), baseline)
        self.assertIn(("remove", "stopped_at:android_battery:frame"), baseline)
        self.assertIn(("putStringSet", "stops:android_battery"), baseline)
        self.assertIn(("putString", "stopped_at:{collecting}:frame"), baseline)
        self.assertNotIn(("putString", "stopped_at:android_battery:frame"), baseline)
        source.write_text(original.replace('"stopped_at:"', '"paused:"').replace('":frame"', '":renamed"'))
        changed = edges()
        self.assertIn(("remove", "paused:android_battery:renamed"), changed)
        self.assertNotIn(("remove", "stopped_at:android_battery:frame"), changed)
        source.write_text(original.replace("STOPS + it", "unknown()"))
        self.assertNotIn(("putStringSet", "stops:android_battery"), edges())
        self.assertTrue(any(e["kind"] == "unresolved" and e["to"].endswith("research_erasure_fence.{unknown(…)}")
                            for e in scan(self.root)))
        source.write_text(original.replace("CollectionStateMachine.ACK_GATED_MODULES", "anotherSet"))
        self.assertNotIn(("remove", "stopped_at:android_battery:frame"), edges())
        self.assertTrue(any(e["kind"] == "unresolved" and e["to"].endswith("stopped_at:{it}:frame")
                            for e in scan(self.root)))
        source.write_text(original)
        self.assertEqual(edges(), baseline)

    def test_android_filtered_erasure_and_runtime_permission_registry(self):
        base = "chronicle/app/src/main/java/com/openlattice/chronicle/"
        model = self._copy_mobile_source("chronicle-models/src/main/kotlin/com/openlattice/chronicle/collection/AndroidCollectionSource.kt")
        fence = self._copy_mobile_source(base + "collection/state/ResearchErasureFence.kt")
        self._copy_mobile_source(base + "collection/state/LocalSourceIdMigration.kt")
        self._copy_mobile_source(base + "collection/capability/PermissionStatus.kt")
        self._copy_mobile_source(base + "ui/DataSharingAccessRequests.kt")
        registry = self._copy_mobile_source("chronicle/collection-core/src/main/java/com/openlattice/chronicle/collection/permissions/ModulePermissions.kt")
        permission, source, schema = registry.read_text(), fence.read_text(), model.read_text()
        baseline = scan(self.root)
        prefix = "Android.SharedPreferences.research_erasure_fence.pending_state:"
        old = "Android.SharedPreferences.runtime_permission_requests.android.permission.ACTIVITY_RECOGNITION"
        self.assertEqual({e["when"] for e in baseline if old in (e["from"], e["to"])}, {"putBoolean", "getBoolean"})
        self.assertTrue(any(e["to"] == prefix + "android_battery" and "runtime selection" in e["effect"] for e in baseline))
        registry.write_text(permission.replace('"android.permission.ACTIVITY_RECOGNITION"', '"android.permission.OTHER"'))
        changed = scan(self.root)
        self.assertFalse(any(old in (e["from"], e["to"]) for e in changed))
        self.assertTrue(any(old.replace("ACTIVITY_RECOGNITION", "OTHER") == e["from"] for e in changed))
        registry.write_text(permission)
        model.write_text(schema.replace('"android_battery"', '"changed_battery"'))
        self.assertTrue(any(e["to"] == prefix + "changed_battery" for e in scan(self.root)))
        model.write_text(schema)
        fence.write_text(source.replace("it.moduleId in modules", "check(it)"))
        self.assertTrue(any(e["kind"] == "unresolved" and "{it.moduleId.id}" in e["to"] for e in scan(self.root)))
        fence.write_text(source)
        self.assertEqual(scan(self.root), baseline)

    def test_distribution_routes_preserve_branched_and_retired_inputs(self):
        base = "chronicle/app/src/{}/java/com/openlattice/chronicle/collection/"
        self._copy_mobile_source("chronicle-models/src/main/kotlin/com/openlattice/chronicle/collection/AndroidCollectionSource.kt")
        mapping = self._copy_mobile_source("chronicle/collection-base/src/main/java/com/openlattice/chronicle/storage/SourceIdMigration.kt")
        migration = self._copy_mobile_source(base.format("main") + "state/LocalSourceIdMigration.kt")
        erasure = self._copy_mobile_source(base.format("main") + "state/ResearchModuleErasure.kt")
        self._copy_mobile_source(base.format("main") + "activity/ActivityRegistrationContract.kt")
        self._copy_mobile_source(base.format("main") + "UnlinkedActivityHealth.kt")
        for flavor in ("research", "open"):
            self._copy_mobile_source(base.format(flavor) + "ActivityHealthCollectors.kt")
        self._copy_mobile_source(base.format("research") + "activity/SleepActivityCaptureController.kt")
        self._copy_mobile_source(base.format("googleServices") + "ActivityHealthCollection.kt")
        for flavor in ("googleServices", "amazon"):
            self._copy_mobile_source(base.format(flavor) + "DistributionRestrictedRuntime.kt")
        original, registry, source = migration.read_text(), mapping.read_text(), erasure.read_text()
        prefix = "Android.SharedPreferences.activity_registration_scopes."

        def keys(rows, operation):
            return {e["to"].removeprefix(prefix) for e in rows if e["from"].endswith(operation) and e["to"].startswith(prefix)}

        baseline = scan(self.root)
        current = "UnlinkedActivityHealth.eraseActivityRegistration"
        retired = "SleepActivityCaptureController.retireStoredRegistration"
        self.assertEqual(keys(baseline, current), {"android_sleep_segments", "android_activity_recognition"})
        self.assertIn("sleep", keys(baseline, retired))
        self.assertNotIn("android_sleep_segments", keys(baseline, retired))
        erasure.write_text(source.replace("SLEEP_SEGMENTS, AndroidCollectionSource.ACTIVITY_RECOGNITION ->",
                                          "BATTERY, AndroidCollectionSource.ACTIVITY_RECOGNITION ->"))
        changed = scan(self.root)
        self.assertEqual(keys(changed, current), {"android_battery", "android_activity_recognition"})
        self.assertIn("android_sleep_segments", keys(changed, "SleepActivityCaptureController.eraseRegistration"))
        erasure.write_text(source)
        mapping.write_text(registry.replace('"sleep" to AndroidCollectionSource.', '"old_sleep" to AndroidCollectionSource.'))
        self.assertEqual(keys(scan(self.root), retired), (keys(baseline, retired) - {"sleep"}) | {"old_sleep"})
        mapping.write_text(registry)
        migration.write_text(original.replace("RetiredModuleIds.SOURCES.containsKey(it)", "external(it)"))
        open_rows = scan(self.root)
        self.assertFalse(keys(open_rows, retired))
        self.assertTrue(any(e["from"].endswith(retired) and e["kind"] == "unresolved" for e in open_rows))
        migration.write_text(original)
        self.assertEqual(scan(self.root), baseline)

    def test_cast_assignment_recovery_preserves_failures_and_source_locations(self):
        for name in ("SettingsHomeFragment", "StudyKit"):
            self._copy_mobile_source("chronicle/app/src/main/java/com/openlattice/chronicle/ui/" + name + ".kt")
        baseline = scan(self.root)
        self.assertFalse(any(e["to"] == "Unresolved: Android.syntax" for e in baseline))
        source = next(self.root.rglob("SettingsHomeFragment.kt"))
        original = source.read_bytes()
        broken = original.replace(b"isChecked = granted", b"isChecked = = granted")
        source.write_bytes(broken)
        warnings = [e for e in scan(self.root) if e["to"] == "Unresolved: Android.syntax"]
        self.assertTrue(warnings)
        self.assertTrue(all(e["file"].endswith(source.name) for e in warnings))
        source.write_bytes(original)
        self.assertEqual(scan(self.root), baseline)
        self.assertEqual(source.read_bytes(), original)

    def test_room_schemas_and_dynamic_target(self):
        (self.android / "Entity.kt").write_text('@Entity(tableName = "samples") data class Sample(val id: Int)')
        reader = self.android / "Queries.kt"
        reader.write_text('''@Dao interface Queries {
    @Query("SELECT * FROM samples WHERE id = :id")
    fun item(id: Int): Sample
    @Insert fun save(rows: List<Sample>)
    fun purge(db: Database, target: String) { db.execSQL("DELETE FROM $target") }
}''')
        rows = scan(self.root)
        self.assertEqual([(r["kind"], r["from"], r["to"]) for r in rows if r["kind"] != "unresolved"], [
            ("read", "Android.samples", "Android/app/Queries.item"),
            ("write", "Android/app/Queries.save", "Android.samples"),
        ])
        self.assertTrue(any(e["kind"] == "unresolved" and e["line"] == 5 for e in rows))
        self.assertTrue(any(e["kind"] == "unresolved" and e["file"] == ".gitmodules" for e in rows))
        reader.write_bytes(b"\xff")
        with self.assertRaises(UnicodeDecodeError):
            scan(self.root)


if __name__ == "__main__":
    unittest.main()

"""Warm probes for PostgreSQL dependencies using the working source and actual Chronicle layouts."""

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from storage_dependencies import scan
from storage_graph import query


class ServerStorageTest(unittest.TestCase):
    def setUp(self):
        work = ROOT / ".work"
        work.mkdir(exist_ok=True)
        scratch = TemporaryDirectory(dir=work)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        server = Path("chronicle-server/src/main")
        self.source = self.root / server / "kotlin"
        self.schema = self.root / server / "resources/db/storage/V1__test.sql"
        self.schema.parent.mkdir(parents=True)
        self.source.mkdir(parents=True)
        self.schema.write_text("CREATE TABLE alpha(id int);\nCREATE TABLE beta(id int);\n")

    def consumers(self, table):
        edges = query(scan(self.root), table, "downstream", False)
        return {e["to"] for e in edges if e["kind"] == "read"}

    def test_real_session_routing_tracks_helper_edits(self):
        path = next((ROOT / "chronicle-server/src/main/kotlin").rglob("JwtBlocklist.kt"))
        original = path.read_text()
        target = self.source / path.name
        target.write_text(original)
        self.schema.write_text("CREATE TABLE public.jwt_session_states(id int);\n"
                               "CREATE TABLE jwt_session_state(id int);\nCREATE TABLE beta(id int);\n")
        readers = {"JwtBlocklist.readState", "JwtBlocklist.writeState"}
        self.assertEqual(self.consumers("jwt_session_states"), readers)
        self.assertEqual(self.consumers("jwt_session_state"), readers)
        writes = {e["to"] for e in scan(self.root) if e["kind"] == "write"}
        self.assertEqual(writes, {"jwt_session_state", "jwt_session_states"})
        target.write_text(original.replace('"public.jwt_session_states"', '"public.beta"'))
        self.assertEqual(self.consumers("jwt_session_states"), set())
        self.assertEqual(self.consumers("beta"), readers)
        target.write_text(original + '\n// if (test) "beta" else "jwt_session_state"\n')
        self.assertEqual(self.consumers("beta"), set())
        self.assertEqual(self.consumers("jwt_session_states"), readers)

    def test_restore_tables_and_scope(self):
        target = self.root / "selfhost/restore-checkpoint-capture.sql.template"
        target.parent.mkdir()
        target.write_text("CREATE TABLE recover.saved AS SELECT * FROM alpha;\n")
        (self.source / "Read.kt").write_text('''class Reader {
    fun read() = "SELECT * FROM recover.saved"
    fun computed(table: String) = "SELECT * FROM public.$table"
    fun unknown() = "SELECT * FROM no_such_store"
}''')
        self.assertEqual(self.consumers("recover.saved"), {"Reader.read"})
        self.assertIn("recover.saved", self.consumers("alpha"))
        unresolved = {e["to"] for e in scan(self.root) if e["kind"] == "unresolved"}
        self.assertEqual(unresolved, {"Reader.computed", "Reader.unknown"})
        target.write_text("CREATE TABLE recover.saved AS SELECT * FROM beta;\n")
        self.assertEqual(self.consumers("alpha"), set())
        self.assertEqual(self.consumers("beta"), {"recover.saved"})
        target.unlink()
        self.assertEqual(self.consumers("recover.saved"), set())

    def test_migration_views_follow_current_family_mapping(self):
        source = ROOT / "chronicle-server/src/main/resources/db/storage-transition/records.sql"
        target = self.schema.with_name(source.name)
        (self.source / "Probe.kt").write_text("class Probe\n")
        original = source.read_text()
        self.schema.write_text("CREATE TABLE android_battery_readings(id int);\nCREATE TABLE beta(id int);")
        target.write_text(original)
        view = "chronicle_v17.export_battery_telemetry"
        self.assertIn(view, self.consumers("android_battery_readings"))
        self.assertNotIn(view, self.consumers("beta"))
        target.write_text(original.replace("'android_battery_readings'", "'beta'"))
        self.assertNotIn(view, self.consumers("android_battery_readings"))
        self.assertIn(view, self.consumers("beta"))

    def test_simple_argument_paths_do_not_hide_runtime_inputs(self):
        probe = self.source / "Query.kt"
        code = '''class Query {
    fun read(table: String) = "SELECT id FROM public.$table"
    fun pick() = read("beta")
    fun unrelated() = 42
}'''
        probe.write_text(code)
        self.assertEqual(self.consumers("beta"), {"Query.pick"})
        self.assertTrue(any(e["kind"] == "unresolved" and e["to"] == "Query.read" for e in scan(self.root)))
        probe.write_text(code.replace('read("beta")', 'read("alpha")'))
        self.assertEqual(self.consumers("beta"), set())
        self.assertEqual(self.consumers("alpha"), {"Query.pick"})
        probe.write_text(code.replace('read("beta")', '42 // read("beta")'))
        self.assertEqual(self.consumers("beta"), set())

    def test_private_helper_is_closed_only_if_every_reference_is_bound(self):
        path = self.source / "Reader.kt"
        code = '''class Reader {
    private fun read(table: String) = "SELECT * FROM public.$table"
    fun first() = read("alpha")
    fun second() = read("beta")
}'''

        def unresolved():
            return {e["to"] for e in scan(self.root) if e["kind"] == "unresolved"}

        path.write_text(code)
        self.assertEqual(self.consumers("alpha"), {"Reader.first"})
        self.assertEqual(self.consumers("beta"), {"Reader.second"})
        self.assertFalse(unresolved())
        path.write_text(code + "\n// No other read needed\n")
        self.assertFalse(unresolved())
        path.write_text(code.replace('second() = read("beta")', 'second(table: String) = read(table)'))
        self.assertEqual(self.consumers("beta"), set())
        self.assertEqual(unresolved(), {"Reader.read"})
        path.write_text(code.replace('read("beta")', '::read'))
        self.assertEqual(unresolved(), {"Reader.read"})
        path.write_text(code.replace("private fun", "public fun"))
        self.assertEqual(unresolved(), {"Reader.read"})

    def test_checkpoint_map_tracks_keys_and_does_not_close_over_dynamic_additions(self):
        checkpoint = self.copy_source("RestoreCheckpointRepository")
        original = checkpoint.read_text()
        prefix = "chronicle_restore_continuity."
        names = ("withdrawal_requests", "revoked_api_keys", "beta")
        self.schema.write_text("".join(f"CREATE TABLE {prefix}{name}(id int);\n" for name in names))

        def selected():
            return {e["from"] for e in scan(self.root) if e["to"] == "RestoreCheckpointRepository.readValidated"
                    and e["kind"] == "read" and e["from"].startswith(prefix)}

        self.assertEqual(selected(), {prefix + name for name in names[:2]})
        checkpoint.write_text(original.replace('"revoked_api_keys" to', '"beta" to'))
        self.assertEqual(selected(), {prefix + "withdrawal_requests", prefix + "beta"})
        checkpoint.write_text(original.replace('"revoked_api_keys" to', 'dynamicKey to'))
        self.assertEqual(selected(), {prefix + "withdrawal_requests"})
        self.assertTrue(any(e["kind"] == "unresolved" and e["to"].endswith(".countRecoveryRows")
                            for e in scan(self.root)))

    def test_map_loop_handles_partial_key_knowledge_for_direct_and_helper_reads(self):
        path = self.source / "Reader.kt"
        code = '''class Reader {
    val tables = mapOf("alpha" to study, "beta" to study,)
    fun list() = tables.keys.joinToString(",") { table ->
        "SELECT * FROM $table JOIN ${pick(table)}"
    }
    private fun pick(table: String) = "(SELECT * FROM $table)"
}'''
        path.write_text(code)
        self.assertFalse(any(e["kind"] == "unresolved" for e in scan(self.root)))
        path.write_text(code.replace('"beta" to', 'input to'))
        self.assertEqual(self.consumers("alpha"), {"Reader.list"})
        self.assertEqual(self.consumers("beta"), set())
        self.assertEqual({e["to"] for e in scan(self.root) if e["kind"] == "unresolved"},
                         {"Reader.list", "Reader.pick"})

    def test_trigger_alias_points_only_at_its_attached_relation(self):
        (self.source / "Probe.kt").write_text("class Probe\n")
        source = self.schema.read_text() + """
CREATE FUNCTION public.summarize() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM count(*) FROM changed;
    RETURN NULL;
END $$;
CREATE TRIGGER refresh AFTER INSERT ON public.alpha
REFERENCING NEW TABLE AS changed FOR EACH STATEMENT EXECUTE FUNCTION public.summarize();
"""
        self.schema.write_text(source)
        self.assertEqual(self.consumers("alpha"), {"summarize()"})
        self.schema.write_text(source.replace("ON public.alpha", "ON public.beta"))
        self.assertEqual(self.consumers("alpha"), set())
        self.assertEqual(self.consumers("beta"), {"summarize()"})
        self.schema.write_text(source.partition("CREATE TRIGGER")[0])
        self.assertEqual(self.consumers("beta"), set())
        self.assertTrue(any(e["kind"] == "unresolved" for e in scan(self.root)))

    def test_external_table_is_known_only_while_declared(self):
        code = 'class Probe { fun read() = "SELECT * FROM public.history" }'
        (self.source / "Probe.kt").write_text(code)
        ddl = self.schema.read_text()
        self.schema.write_text(ddl + "REVOKE ALL ON TABLE public.history FROM PUBLIC;\n")
        self.assertEqual(self.consumers("history"), {"Probe.read"})
        self.schema.write_text(ddl + "-- REVOKE ALL ON TABLE public.history FROM PUBLIC;\n")
        self.assertEqual(self.consumers("history"), set())
        self.assertTrue(any(e["kind"] == "unresolved" for e in scan(self.root)))

    def test_cte_dependency_comes_from_calling_query(self):
        path = self.source / "Export.kt"
        source = '''class Export {
    val PREFIX = "WITH params AS MATERIALIZED (SELECT * FROM alpha)"
    fun filtered() = "filtered AS (SELECT * FROM params)"
    fun read() = "$PREFIX, ${filtered()} SELECT * FROM filtered"
}'''
        path.write_text(source)
        self.assertFalse(any(e["kind"] == "unresolved" for e in scan(self.root)))
        path.write_text(source.replace("$PREFIX, ", "WITH "))
        self.assertTrue(any(e["from"] == "Unresolved: params" for e in scan(self.root)))

    def test_kotlin_parse_gap_is_visible(self):
        path = self.source / "Store.kt"
        path.write_text('class Store { fun read() = @@@ 42 }')
        self.assertTrue(any(e["when"] == "Syntax" and e["kind"] == "unresolved" for e in scan(self.root)))
        path.write_text('class Store { fun read() = 42 }')
        self.assertEqual(scan(self.root), [])

    def test_local_function_boundary_reparse_keeps_locations_and_real_errors(self):
        path = self.copy_source("AppUsageDays")
        code = path.read_text()
        self.assertFalse(any(e["when"] == "Syntax" for e in scan(self.root)))
        changed = code.replace("val start = maxOf(from, span.start)", 'println("SELECT id FROM alpha")')
        path.write_text(changed)
        reads = [e for e in scan(self.root) if e["from"] == "alpha"]
        self.assertEqual(len(reads), 1)
        self.assertEqual(reads[0]["to"], "AppUsageDays.close")
        self.assertIn("SELECT id FROM alpha", changed.splitlines()[reads[0]["line"] - 1])
        path.write_text(code + "\nfun broken() = @@@ 42\n")
        self.assertTrue(any(e["when"] == "Syntax" for e in scan(self.root)))

    def test_registry_scope_edit_changes_only_its_readers(self):
        path = self.source / "Registry.kt"
        code = '''object Assets {
    val entries = listOf(
        ParticipantDataAsset("one", "alpha", ParticipantScope.ARRAY),
        ParticipantDataAsset("two", "beta", ParticipantScope.SINGLE)
    )
    fun erase() {
        assetsFor(mode).filter { it.participantScope == ParticipantScope.ARRAY }.forEach { asset ->
            execute("DELETE FROM ${asset.tableName}")
        }
    }
}'''

        def targets():
            edges = scan(self.root)
            self.assertTrue(any(e["kind"] == "unresolved" and e["from"] == "Assets.erase" for e in edges))
            return {e["to"] for e in edges if e["kind"] == "write"}

        path.write_text(code)
        self.assertEqual(targets(), {"alpha"})
        path.write_text(code.replace("== ParticipantScope.ARRAY", "== ParticipantScope.SINGLE"))
        self.assertEqual(targets(), {"beta"})
        path.write_text(code.replace("== ParticipantScope.ARRAY", "== ParticipantScope.OTHER"))
        self.assertEqual(targets(), set())

    def test_conditional_export_follows_the_helper_branch(self):
        source = next((ROOT / "chronicle-server/src/main/kotlin").rglob("DataDownloadService.kt"))
        target = self.source / source.name
        code = source.read_text()
        target.write_text(code)
        (self.source / "Tables.kt").write_text(
            'val APP_USAGE_SURVEY = PostgresTableDefinition("app_usage_survey")')
        self.schema.write_text("CREATE TABLE app_usage_survey_answers(id int);\nCREATE TABLE beta(id int);")
        reader = "DataDownloadService.appUsageSurveySql"
        self.assertIn(reader, self.consumers("app_usage_survey"))
        self.assertIn(reader, self.consumers("app_usage_survey_answers"))
        target.write_text(code.replace("FROM public.app_usage_survey_answers", "FROM public.beta"))
        self.assertIn(reader, self.consumers("app_usage_survey"))
        self.assertNotIn(reader, self.consumers("app_usage_survey_answers"))
        self.assertIn(reader, self.consumers("beta"))

    def test_explicit_table_in_public_probe_has_two_layouts_and_keeps_other_inputs_open(self):
        service = self.copy_source("DataDownloadService")
        self.copy_source("StoredDataRepository")
        path = self.source / "Probe.kt"
        code = '''class Probe(val data: StoredDataRepository) {
    fun selected(studyId: UUID) = data.hasRows(studyId, PostgresTableDefinition("alpha"))
}'''
        path.write_text(code)

        def probes():
            edges = scan(self.root)
            reasons = [e["effect"] for e in edges if e["to"] == "StoredDataRepository.hasRows"
                       and e["kind"] == "unresolved"]
            self.assertEqual(len(reasons), 2)
            self.assertTrue(all("external PostgresTableDefinition" in reason for reason in reasons))
            self.assertTrue(any("V17 legacy" in reason and "PG19_ONLY_TABLES" in reason for reason in reasons))
            self.assertTrue(any("PG19 modern exportSource" in reason for reason in reasons))
            return {(e["from"], e["when"]) for e in edges if e["to"] == "Probe.selected" and e["kind"] == "read"}

        self.assertEqual(probes(), {("alpha", "PG19"), ("alpha", "V17")})
        path.write_text(code.replace('"alpha"', '"beta"'))
        self.assertEqual(probes(), {("beta", "PG19"), ("beta", "V17")})
        service.write_text(service.read_text().replace('else table.name', 'else "public.alpha"'))
        self.assertEqual(probes(), {("alpha", "PG19"), ("beta", "V17")})
        path.write_text(code.replace('PostgresTableDefinition("alpha")', 'otherTable()'))
        self.assertFalse(probes())

    def test_probe_local_table_does_not_bind_public_templates_or_another_function(self):
        self.copy_source("StoredDataRepository")
        self.copy_source("DataDownloadService")
        path = self.source / "Probe.kt"
        code = '''class Probe(val data: StoredDataRepository) {
    fun bound(studyId: UUID): Boolean {
        val table = PostgresTableDefinition("alpha")
        return data.hasRows(studyId, table = table)
    }
    fun direct(studyId: UUID) = data.hasRows(studyId, table = PostgresTableDefinition("beta"))
    fun unknown(studyId: UUID, table: PostgresTableDefinition) = data.hasRows(studyId, table)
}'''

        def read():
            edges = scan(self.root)
            public = [e for e in edges if e["to"] == "StoredDataRepository.hasRows" and e["kind"] == "unresolved"]
            self.assertEqual(len(public), 2)
            self.assertTrue(any(e["kind"] == "call" and e["from"] == "StoredDataRepository.hasRows"
                                and e["to"] == "Probe.unknown" for e in edges))
            return {(e["from"], e["to"], e["when"]) for e in edges
                    if e["kind"] == "read" and (e["to"].startswith("Probe.") or e["to"] == "StoredDataRepository.hasRows")}

        path.write_text(code)
        expected = {(table, caller, layout) for table, caller in (("alpha", "Probe.bound"), ("beta", "Probe.direct"))
                    for layout in ("PG19", "V17")}
        self.assertEqual(read(), expected)
        path.write_text(code.replace('"alpha"', '"beta"'))
        self.assertEqual(read(), {("beta", caller, layout) for _, caller, layout in expected})
        path.write_text(code.replace('val table = PostgresTableDefinition("alpha")', 'val table = choose()'))
        self.assertEqual(read(), {edge for edge in expected if edge[1] == "Probe.direct"})
        path.write_text(code)
        self.assertEqual(read(), expected)
        path.write_text(code + '\nclass Other { val table = PostgresTableDefinition("alpha") }\n')
        self.assertEqual(read(), expected)

    def copy_source(self, name):
        source = next((ROOT / "chronicle-server/src/main/kotlin").rglob(name + ".kt"))
        target = self.source / source.name
        target.write_text(source.read_text())
        return target

    def test_availability_selects_layout_and_obeys_both_exclusion_lists(self):
        self.copy_source("StoredDataRepository")
        offered = self.copy_source("StoredExportTypes")
        service = self.copy_source("DataDownloadService")
        for name in ("ChroniclePostgresTables", "PostgresEventTables", "UploadDiagnosticsUploadService"):
            self.copy_source(name)
        names = ("app_usage_survey_answers", "android_sensor_bursts", "streams", "export_battery_telemetry",
                 "android_system_events", "export_android_system_events", "server_availability",
                 "participant_history", "study_team_notes", "devices", "beta")
        self.schema.write_text("".join(f"CREATE TABLE {name}(id int);\n" for name in names))

        def readers():
            return {(e["from"], e["when"]) for e in scan(self.root)
                    if e["kind"] == "read" and e["to"] == "StoredExportTypes.availability"}

        before = readers()
        def selector_calls():
            links = set()
            for edge in scan(self.root):
                if edge["kind"] == "call" and edge["from"] in ("DataDownloadService.exportRows", "StoredExportTypes.rowsFor"):
                    line = (self.root / edge["file"]).read_text().splitlines()[edge["line"] - 1]
                    self.assertIn(edge["from"].split(".")[1] + "(", line)
                    links.add((edge["from"], edge["to"]))
            return links

        links = {("DataDownloadService.exportRows", "StoredExportTypes.rowsFor"),
                 ("StoredExportTypes.rowsFor", "StoredExportTypes.availability")}
        self.assertEqual(selector_calls(), links)
        survey = [e["effect"] for e in scan(self.root) if e["from"] == "app_usage_survey_answers"
                  and e["to"] == "StoredExportTypes.availability"]
        self.assertEqual(len(survey), 1)
        self.assertIn("AppUsageSurvey", survey[0])
        self.assertIn("DataDownloadService.exportSource(app_usage_survey)", survey[0])

        def families():
            return {(e["from"], e["when"]) for e in scan(self.root)
                    if e["to"] == "StoredDataRepository.hasRows" and e.get("runtime")}

        self.assertEqual(families(), {("StoredExportTypes.rowsFor(type) via exportSource", "PG19"),
                                      ("StoredExportTypes.rowsFor(type) except PG19_ONLY_TABLES", "V17")})
        calls = {e["when"] for e in scan(self.root) if e["kind"] == "call" and
                 e["from"] == "StoredDataRepository.hasRows" and e["to"] == "StoredExportTypes.availability"}
        self.assertEqual(calls, {"StudyFeature.CHRONICLE_DATA_COLLECTION absent, type outside ALWAYS_LISTED",
                                 "StudyFeature.TIME_USE_DIARY absent"})
        self.assertIn(("app_usage_survey", "V17"), before)
        self.assertIn(("app_usage_survey_answers", "PG19"), before)
        self.assertNotIn(("app_usage_survey", "PG19"), before)
        self.assertIn(("android_sensor_bursts", "PG19"), before)
        self.assertIn(("streams", "PG19"), before)
        self.assertIn(("battery_telemetry", "V17"), before)
        self.assertIn(("export_battery_telemetry", "PG19"), before)
        self.assertIn(("export_android_system_events", "PG19"), before)
        self.assertNotIn(("android_system_events", "V17"), before)
        self.assertNotIn(("server_availability", "PG19"), before)
        self.assertIn(("time_use_diary_submissions", "PG19"), before)
        self.assertIn(("time_use_diary_submissions", "V17"), before)
        self.assertEqual({mode for _, mode in before}, {"V17", "PG19"})
        picker = offered.read_text()
        offered.write_text(picker.replace("ChroniclePostgresTables.TIME_USE_DIARY_SUBMISSIONS",
                                          'PostgresTableDefinition("beta")'))
        self.assertEqual(readers(), {(("beta" if name == "time_use_diary_submissions" else name), layout)
                                     for name, layout in before})
        offered.write_text(picker)
        service.write_text(service.read_text().replace("FROM public.app_usage_survey_answers", "FROM public.beta"))
        redirected = readers()
        self.assertEqual(before - redirected, {("app_usage_survey_answers", "PG19")})
        self.assertEqual(redirected - before, {("beta", "PG19")})
        offered.write_text(offered.read_text().replace(", ParticipantDataType.ServerAvailability", ""))
        self.assertIn(("server_availability", "PG19"), readers())
        service.write_text(service.read_text().replace('"android_system_events", "android_in_app_sections"',
                                                       '"android_in_app_sections"'))
        self.assertIn(("android_system_events", "V17"), readers())
        offered.write_text(offered.read_text().replace("storedData.hasRows(studyId, rows.table", "ignore(studyId, rows.table"))
        self.assertEqual(readers(), {("time_use_diary_submissions", "V17"), ("time_use_diary_submissions", "PG19")})
        self.assertFalse(families())
        self.assertFalse(selector_calls())
        offered.write_text(picker.replace("DataDownloadService.exportRows(type)", "choose(type)"))
        self.assertFalse(selector_calls())
        self.assertTrue(any(e["kind"] == "call" and e["from"] == "StoredDataRepository.hasRows"
                            and "unresolved table" in e["effect"] for e in scan(self.root)))
        self.assertEqual(readers(), {("time_use_diary_submissions", "V17"), ("time_use_diary_submissions", "PG19")})
        offered.write_text(picker)
        self.assertEqual(selector_calls(), links)

    def test_subject_lookup_includes_controls_and_only_selected_asset_remaps(self):
        registry = self.copy_source("ChronicleDataAssetRegistry")
        restore = self.copy_source("RestoreContinuityReconciler")
        self.copy_source("ChroniclePostgresTables")
        names = ("streams", "api_keys", "study_participants", "app_usage_survey_answers",
                 "android_device_capabilities", "beta")
        self.schema.write_text("".join(f"CREATE TABLE {name}(id int);\n" for name in names))

        def selected():
            return {e["from"] for e in scan(self.root) if e["kind"] == "read" and e["from"] in names
                    and e["to"] == "RestoreContinuityReconciler.subjectQueries"}

        self.assertEqual(selected(), set(names[:-1]))
        registry.write_text(registry.read_text().replace('tableName = "android_device_capabilities"', 'tableName = "beta"'))
        self.assertEqual(selected(), set(names) - {"android_device_capabilities"})
        restore.write_text(restore.read_text().replace(', "streams"', ''))
        self.assertEqual(selected(), set(names) - {"streams", "android_device_capabilities"})

    def test_collection_projection_and_actual_rows_call_follow_edits(self):
        service = self.copy_source("DataDownloadService")
        self.copy_source("ChroniclePostgresTables")
        self.schema.write_text("CREATE TABLE android_device_capabilities(id int);\nCREATE TABLE beta(id int);")
        reader = "CollectionExportDefinition.rows"

        def callers():
            return {e["to"] for e in scan(self.root) if e["from"] == reader and e["kind"] == "call"}

        self.assertIn(reader, self.consumers("android_device_capabilities"))
        self.assertEqual(callers(), {"DataDownloadService.collectionDataSql"})
        service.write_text(service.read_text().replace('"public.android_device_capabilities"', '"public.beta"'))
        self.assertNotIn(reader, self.consumers("android_device_capabilities"))
        self.assertIn(reader, self.consumers("beta"))
        service.write_text(service.read_text().replace("definition.rows(", "definition.other("))
        self.assertFalse(callers())

    def test_selected_projection_traces_the_override_and_factory(self):
        service = self.copy_source("DataDownloadService")
        self.copy_source("ScreenTimeUsageCaptures")
        self.copy_source("ChroniclePostgresTables")

        def projections():
            return {e["from"] for e in scan(self.root) if e["to"] == "DataDownloadService.collectionDataSql"
                    and e["kind"] == "call"}

        default = "CollectionExportDefinition.rows"
        factory = "DataDownloadService.pg19OnlyExport"
        custom = "ScreenTimeUsageCaptures.newestCapturesSql"
        self.assertEqual(projections(), {default, factory, custom})
        service.write_text(service.read_text().replace(", ScreenTimeUsageCaptures::newestCapturesSql,", ""))
        self.assertEqual(projections(), {default, factory})
        service.write_text(service.read_text().replace("type to pg19OnlyExport(type, table)", "type to other(type, table)"))
        self.assertEqual(projections(), {default})
        service.write_text(service.read_text().replace("definition.rows(", "definition.other("))
        self.assertFalse(projections())

    def test_ios_registry_and_service_constructors_have_independent_consumers(self):
        for name in ("ChronicleDataAssetRegistry", "RestoreContinuityReconciler", "DataDownloadService",
                     "StoredExportTypes", "StoredDataRepository"):
            self.copy_source(name)
        tables = self.copy_source("IosSourceTables")
        services = self.copy_source("IosSourceUploadService")
        model = Path("chronicle-models/src/main/kotlin")
        source = next((ROOT / model).rglob("IosCollectionSource.kt"))
        (self.root / model).mkdir(parents=True)
        (self.root / model / source.name).write_text(source.read_text())
        self.schema.write_text("CREATE TABLE ios_battery(id int);\nCREATE TABLE ios_pedometer(id int);")
        consumers = {"RestoreContinuityReconciler.subjectQueries", "CollectionExportDefinition.rows",
                     "StoredExportTypes.availability"}
        upload = "IosBatteryUploadService.unconfirmedRows"

        def readers():
            return self.consumers("ios_battery") & (consumers | {upload})

        self.assertEqual(readers(), consumers | {upload})
        original = services.read_text()
        services.write_text(original.replace("IosSourceTables.BATTERY)", "IosSourceTables.PEDOMETER)"))
        self.assertEqual(readers(), consumers)
        self.assertIn(upload, self.consumers("ios_pedometer"))
        services.write_text(original)
        tables.write_text(tables.read_text().replace("PEDOMETER, BATTERY, NETWORK_PATH", "PEDOMETER, NETWORK_PATH"))
        self.assertEqual(readers(), {upload})

    def test_guarded_replay_routes_to_its_helper_only_for_the_matched_table(self):
        ingest = self.copy_source("StorageIngest")
        self.copy_source("StorageScreenTime")
        self.schema.write_text("CREATE TABLE ios_screen_time_captures(id int);\nCREATE TABLE beta(id int);")

        def replay():
            rows = [e for e in scan(self.root) if e["to"] == "StorageIngest.screenTime"]
            return {e["from"] for e in rows if e["kind"] == "call" or "checkReplays" in e["effect"]}

        self.assertEqual(replay(), {"StorageIngest.matchScreenTime"})
        ingest.write_text(ingest.read_text().replace('if (table == "ios_screen_time_captures")', 'if (table == "beta")'))
        self.assertEqual(replay(), {"ios_screen_time_captures"})
        reasons = [e["effect"] for e in scan(self.root) if e["kind"] == "unresolved" and "public.$table" in e["effect"]]
        self.assertEqual(len(reasons), 3)
        self.assertTrue(all("StorageIngest.write" in text for text in reasons))

    def test_internal_projector_requires_complete_bindings_and_schema(self):
        entry = self.copy_source("StorageIngest")
        self.copy_source("StorageScreenTime")
        usage = self.copy_source("StorageUsage")
        ddl = "".join(f"CREATE TABLE {name}(id int);\n" for name in
                      ("ios_screen_time_captures", "android_usage_events", "release_spans", "beta"))
        self.schema.write_text(ddl)

        def runtime():
            return {(e["from"], e["to"]): e["runtime"] for e in scan(self.root) if e.get("runtime")}

        name = "public.{StorageIngest.write(table)}"
        rows = runtime()
        self.assertEqual(set(rows), {("StorageIngest.prepare", name), (name, "StorageIngest.assignIds"),
                                     (name, "StorageIngest.checkReplays")})
        self.assertIn("ios_screen_time_captures", rows[name, "StorageIngest.checkReplays"])
        self.assertIn("StorageIngest.usageEvents", self.consumers("android_usage_events"))
        code = usage.read_text()
        usage.write_text(code.replace('"android_usage_events", events.map', 'table = "beta", rows = events.map'))
        self.assertIn("StorageIngest.usageEvents", self.consumers("beta"))
        self.assertNotIn("StorageIngest.usageEvents", self.consumers("android_usage_events"))
        self.assertEqual({e["when"] for e in scan(self.root) if {e["from"], e["to"]} ==
                          {"beta", "StorageIngest.usageEvents"}}, {"INSERT INTO", "FROM", "JOIN"})
        self.assertEqual(runtime(), rows)
        usage.write_text(code.replace('"android_usage_events", events.map', 'choose(), events.map'))
        self.assertFalse(runtime())
        self.assertEqual(sum(e["kind"] == "unresolved" and "public.$table" in e["effect"]
                             for e in scan(self.root)), 3)
        usage.write_text(code + '\nval indirect = StorageIngest::write\n')
        self.assertFalse(runtime())
        usage.write_text(code)
        self.assertIn("StorageIngest.usageEvents", self.consumers("android_usage_events"))
        self.assertNotIn("StorageIngest.usageEvents", self.consumers("beta"))
        self.schema.write_text(ddl.replace("release_spans", "other"))
        self.assertFalse(runtime())
        self.schema.write_text(ddl)
        entry.write_text(entry.read_text().replace("internal class StorageIngest", "class StorageIngest"))
        self.assertFalse(runtime())

    def test_optional_upload_rows_belong_only_to_the_caller_passing_them(self):
        ingest = self.copy_source("StorageIngest")
        diagnostics = self.copy_source("IosDiagnostics")
        self.copy_source("StorageUsage")
        self.copy_source("UploadDiagnosticsUploadService")
        self.schema.write_text("".join(f"CREATE TABLE {name}(id int);\n" for name in
                                       ("android_usage_events", "upload_diagnostics", "release_spans", "beta")))
        writer = "StorageIngest.persistDiagnostics"
        entry = "StorageIngest.write"
        android = "UploadDiagnosticsUploadService.uploadModern"
        verbs = {"FROM", "JOIN", "INSERT INTO"}

        def routes():
            result: dict[tuple[str, str], set[str]] = {}
            for edge in scan(self.root):
                if " via StorageIngest." not in edge["effect"] or edge["kind"] not in ("read", "write"):
                    continue
                source, target = edge["from"], edge["to"]
                if edge["kind"] == "write":
                    source, target = target, source
                result.setdefault((source, target), set()).add(edge["when"])
            return result

        primary = {("android_usage_events", "StorageIngest.usageEvents"): verbs,
                   ("upload_diagnostics", writer): verbs, ("upload_diagnostics", android): verbs}
        self.assertEqual(routes(), primary | {("release_spans", entry): verbs, ("release_spans", writer): verbs})
        ingest.write_text(ingest.read_text().replace('"release_spans", spans)', '"beta", spans)'))
        self.assertEqual(routes(), primary | {("beta", entry): verbs, ("beta", writer): verbs})
        code = diagnostics.read_text()
        for argument in ("", ", emptyList()", ", spans = emptyList()"):
            diagnostics.write_text(code.replace("submitted.size, spans)", "submitted.size" + argument + ")"))
            self.assertEqual(routes(), primary | {("beta", entry): verbs})
        diagnostics.write_text(code.replace("submitted.size, spans)", "submitted.size, spans = spans)"))
        self.assertEqual(routes(), primary | {("beta", entry): verbs, ("beta", writer): verbs})

    def test_internal_source_table_constructors_keep_unknown_injections_visible(self):
        self.copy_source("IosSourceUploadService")
        tables = self.copy_source("IosSourceTables")
        model = Path("chronicle-models/src/main/kotlin")
        source = next((ROOT / model).rglob("IosCollectionSource.kt"))
        (self.root / model).mkdir(parents=True)
        (self.root / model / source.name).write_text(source.read_text())
        self.schema.write_text("CREATE TABLE ios_battery(id int);\nCREATE TABLE ios_pedometer(id int);")

        def unresolved():
            return {e["when"] for e in scan(self.root) if e["kind"] == "unresolved"
                    and "${table.name}" in e["effect"]}

        original = tables.read_text()
        self.assertEqual(unresolved(), set())
        tables.write_text(original.replace("IosSourceTable internal constructor", "IosSourceTable public constructor"))
        self.assertEqual(unresolved(), {"INSERT INTO", "FROM"})
        tables.write_text(original)
        (self.source / "Incoming.kt").write_text(
            "fun choose(source: IosCollectionSource) = IosSourceTable(source, listOf(), column)")
        self.assertEqual(unresolved(), {"INSERT INTO", "FROM"})

    def test_constructor_bound_export_branches_reopen_for_other_inputs(self):
        self.copy_source("DataDownloadService")
        self.copy_source("ChroniclePostgresTables")
        self.copy_source("IosSourceTables")
        model = Path("chronicle-models/src/main/kotlin")
        source = next((ROOT / model).rglob("IosCollectionSource.kt"))
        (self.root / model).mkdir(parents=True)
        (self.root / model / source.name).write_text(source.read_text())

        def open_source():
            return any(e["from"] == "Unresolved: $source" and e["to"] == "CollectionExportDefinition.rows"
                       for e in scan(self.root))

        self.assertFalse(open_source())
        (self.source / "Incoming.kt").write_text(
            "fun select(table: PostgresTableDefinition) = CollectionExportDefinition(table)")
        self.assertTrue(open_source())

    def test_research_stores_apply_legacy_exclusions_and_sensor_projection(self):
        service = self.copy_source("DataDownloadService")
        compliance = self.copy_source("StudyComplianceService")
        for source in ("StorageBootstrap", "ChroniclePostgresTables", "PostgresEventTables"):
            self.copy_source(source)
        model = Path("chronicle-models/src/main/kotlin")
        (self.root / model).mkdir(parents=True)
        for name in ("AndroidCollectionSource.kt", "IosCollectionSource.kt"):
            (self.root / model / name).write_text(next((ROOT / model).rglob(name)).read_text())
        projection = self.schema.with_name("V9_3__export_projections.sql")
        ddl = (ROOT / projection.relative_to(self.root)).read_text()
        projection.write_text(ddl)
        legacy = {"android_sensor_data", "battery_telemetry"}
        modern = {"android_system_events", "android_battery_readings", "streams", "sources",
                  "stream_status", "devices", "uploads"}
        names = legacy | modern | {"export_android_system_events", "export_android_sensor_data", "beta"}
        self.schema.write_text("".join(f"CREATE TABLE {name}(id int);\n" for name in names))
        entry = "StudyComplianceService.recentResearchUploadsSql"
        helper = "StudyComplianceService.modernReceipts"

        def upstream():
            return query(scan(self.root), entry, "upstream", True)

        def selected():
            edges = upstream()
            return tuple({e["from"] for e in edges if e["kind"] == "read" and e["from"] in names
                          and e["to"] == target} for target in (entry, helper))

        self.assertEqual(selected(), (legacy, modern))
        self.assertTrue(any("Android" in e["effect"] for e in upstream()
                            if e["to"] == helper and e["from"] == "sources"))
        code = compliance.read_text()
        compliance.write_text(code.replace("FROM public.stream_status", "FROM public.beta"))
        self.assertEqual(selected(), (legacy, modern - {"stream_status"} | {"beta"}))
        compliance.write_text(code)
        self.assertEqual(selected(), (legacy, modern))

        filters = service.read_text()
        service.write_text(filters.replace('"android_system_events", "android_in_app_sections"',
                                           '"android_in_app_sections"'))
        self.assertEqual(selected(), (legacy | {"android_system_events"}, modern))
        service.write_text(filters)
        projection.write_text(ddl.replace("FROM public.android_battery_readings t", "FROM public.beta t"))
        self.assertEqual(selected(), (legacy, modern - {"android_battery_readings"} | {"beta"}))
        projection.write_text(ddl)
        self.assertEqual(selected(), (legacy, modern))

        android = self.root / model / "AndroidCollectionSource.kt"
        sources = android.read_text()
        android.write_text(sources.replace('"android_sensor_data"', '"android_system_events"'))
        self.assertEqual(selected(), (legacy - {"android_sensor_data"}, modern - {"stream_status", "sources"}))
        android.write_text(sources)
        self.assertEqual(selected(), (legacy, modern))
        compliance.write_text(code.replace("ResearchStore(it)", "ResearchStore(otherName(it))"))
        self.assertEqual({e["to"] for e in upstream() if e["kind"] == "unresolved"
                          and "unresolved research store otherName" in e["effect"]}, {entry, helper})

    def test_runtime_study_table_discovery_traces_only_the_real_callers(self):
        self.copy_source("DeletionVerificationQueries")
        callers = self.copy_source("DeletionOperationQueries")
        edges = scan(self.root)
        self.assertTrue(any(e["kind"] == "read" and "information_schema" in e.get("runtime", "")
                            and e["to"].endswith(".studyRowCountSql") for e in edges))

        def targets(rows):
            return {e["to"].split(".")[-1] for e in rows if e["kind"] == "call"
                    and e["from"].endswith(".countStudyRows")}
        self.assertEqual(targets(edges), {"createStudyQuarantine", "rearmRestoredOperation"})
        code = callers.read_text()
        callers.write_text(code.replace("countStudyRows(connection,", "other(connection,", 1))
        self.assertEqual(targets(scan(self.root)), {"createStudyQuarantine"})
        callers.write_text(code.replace("countStudyRows(connection, tableName, studyId)", "other(connection, tableName, studyId)"))
        self.assertEqual(targets(scan(self.root)), {"rearmRestoredOperation"})
        callers.write_text(callers.read_text() +
                           "\nfun arbitrary(table: String) = countStudyRows(connection, table, studyId)\n")
        self.assertTrue(any(e["kind"] == "unresolved" and e["to"].endswith(".studyRowCountSql")
                            for e in scan(self.root)))

    def test_study_discovery_shows_declared_candidates_and_keeps_live_lookup(self):
        path = self.copy_source("DeletionVerificationQueries")
        self.copy_source("DeletionOperationQueries")
        ddl = """CREATE TABLE public.alpha (id int, study_id uuid);
CREATE TABLE beta (id int REFERENCES alpha(study_id));
CREATE TABLE audit (study_id uuid);
CREATE TABLE other.synthetic (study_id uuid);
CREATE TABLE "_invalid" (study_id uuid);
CREATE TABLE "Invalid" (study_id uuid);
CREATE VIEW view_name AS SELECT study_id FROM alpha;
"""
        self.schema.write_text(ddl)

        def candidates():
            edges = [e for e in scan(self.root) if e["to"].endswith(".studyRowCountSql")]
            self.assertTrue(any(e["from"] == "current_schema().{base table with study_id}"
                                and "information_schema" in e.get("runtime", "") for e in edges))
            return {e["from"] for e in edges if e["kind"] == "read" and "runtime" in e["effect"]}

        self.assertEqual(candidates(), {"alpha"})
        path.write_text(path.read_text().replace('"audit",', '"alpha",'))
        self.assertEqual(candidates(), {"audit"})
        self.schema.write_text(ddl.replace('audit (study_id', 'audit (other_id'))
        self.assertFalse(candidates())
        self.schema.write_text(self.schema.read_text() + "ALTER TABLE beta ADD COLUMN study_id uuid;")
        self.assertEqual(candidates(), {"beta"})
        path.write_text(path.read_text().replace("requireTrustedStudyTable(tableName)", "other(tableName)"))
        self.assertTrue(any(e["kind"] == "unresolved" and e["to"].endswith(".studyRowCountSql")
                            for e in scan(self.root)))

    def test_bound_deletion_registry_routes_by_layout_scope_and_action(self):
        registry = self.copy_source("ChronicleDataAssetRegistry")
        self.copy_source("RestoreContinuityReconciler")
        verification = self.copy_source("DeletionVerificationQueries")
        for name in ("ChroniclePostgresTables", "PostgresEventTables", "IosSourceTables"):
            self.copy_source(name)
        model = Path("chronicle-models/src/main/kotlin")
        source = next((ROOT / model).rglob("IosCollectionSource.kt"))
        (self.root / model).mkdir(parents=True)
        (self.root / model / source.name).write_text(source.read_text())
        tables = ("participant_purge_cutoffs", "jobs", "app_usage_survey_answers", "beta")
        self.schema.write_text("".join(f"CREATE TABLE {t}(id int);\n" for t in tables))

        def observed():
            return {(e["from"], e["to"]): e["effect"] for e in scan(self.root)
                    if e["kind"] in ("read", "write")}

        subject = "RestoreContinuityReconciler.subjectQueries"
        delete = "DeletionVerificationQueries.deleteParticipantRows"
        count = "DeletionVerificationQueries.countParticipantRows"
        before = observed()
        self.assertIn("PG19", before["app_usage_survey_answers", subject])
        self.assertIn("V17", before["app_usage_survey", subject])
        self.assertNotIn("PG19", before["app_usage_survey", subject])
        self.assertIn("WITHDRAW_AND_ERASE", before["RestoreContinuityReconciler.eraseTokenRows", "participant_purge_cutoffs"])
        self.assertIn((delete, "jobs"), before)
        self.assertIn(("jobs", count), before)
        self.assertNotIn(("jobs", delete), before)
        registry.write_text(registry.read_text().replace("ChroniclePostgresTables.JOBS.name", '"beta"'))
        after = observed()
        self.assertNotIn((delete, "jobs"), after)
        self.assertIn((delete, "beta"), after)
        verification.write_text(verification.read_text().replace("ParticipantAssetOperation.DELETE,", "ParticipantAssetOperation.COUNT,"))
        self.assertNotIn((delete, "beta"), observed())
        self.assertIn(("beta", delete), observed())
        registry.write_text(registry.read_text().replace('"beta", ParticipantScope', 'dynamicTable(), ParticipantScope'))
        self.assertTrue(any(e["kind"] == "unresolved" and e["to"] == subject for e in scan(self.root)))


if __name__ == "__main__":
    unittest.main()

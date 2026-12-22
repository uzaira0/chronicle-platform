"""LinkML owns every shared enum and the generated database value constraints."""
import importlib.util
import json
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('contracts', ROOT / 'scripts/generate-chronicle-contracts.py')
contracts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(contracts)


def with_spec(document, call):
    """Run call() with the generator reading document as chronicle.yaml."""
    scratch = ROOT / 'build/operator-test-runs'
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        source = Path(directory) / 'contract.yaml'
        source.write_text(yaml.safe_dump(document))
        with patch.object(contracts, 'OPENAPI_PATH', source):
            return call()


def source_body(schema, platform, identifier):
    return schema['enums'][contracts.COLLECTION_PLATFORMS[platform]]['permissible_values'][identifier]


# Check the wire grammar separately from calendar validity. datetime.fromisoformat
# accepts omitted seconds and offsets, and can normalize out-of-range times.
WIRE_DATE_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt](?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
    r"(?:[.][0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def check_fixture_clock(value, path):
    if not isinstance(value, str) or not WIRE_DATE_TIME.fullmatch(value):
        raise ValueError(f"{path} needs an RFC 3339 date-time with seconds and offset")
    try:
        date.fromisoformat(value[:10])
    except ValueError as error:
        raise ValueError(f"{path} has an invalid calendar date") from error


def check_fixture_times(schemas, schema, value, path):
    """Follow the OpenAPI field declarations, including nested records and diagnostics."""
    if "$ref" in schema:
        schema = schemas[schema["$ref"].split("/")[-1]]
    if schema.get("format") == "date-time":
        if value is not None or not schema.get("nullable"):
            check_fixture_clock(value, path)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            check_fixture_times(schemas, schema["items"], item, f"{path}[{index}]")
    elif isinstance(value, dict):
        for name, field in schema.get("properties", {}).items():
            if name in value:
                check_fixture_times(schemas, field, value[name], f"{path}.{name}")
            elif field.get("format") == "date-time" and name in schema.get("required", []):
                raise ValueError(f"{path}.{name} is required")


class ContractGeneratorTest(unittest.TestCase):
    def test_positive_fixture_date_times_include_seconds_and_offsets(self):
        schemas = yaml.safe_load(contracts.OPENAPI_PATH.read_text())["components"]["schemas"]
        registry = json.loads(contracts.PAYLOAD_FIXTURE_REGISTRY.read_text())
        for family in registry["families"]:
            model = family["jvmClass"]
            if model is None:
                self.assertIn(family["family"], {"screen-time-usage", "screen-time-usage-v2"})
                model = "ScreenTimeUsageEnvelope"
            schema = schemas[model.split(".")[-1]]
            positives = [name for name in family["fixtureFiles"] if Path(name).name.startswith("valid")]
            self.assertTrue(positives, family["family"])
            for name in positives:
                with self.subTest(fixture=name):
                    data = json.loads((ROOT / "chronicle-models" / name).read_text())
                    self.assertTrue(data)
                    check_fixture_times(schemas, {"items": schema} if isinstance(data, list) else schema, data, name)

        golden_models = {
            "backend-android-sensor-availability": "StudySensorAvailability",
            "backend-participant": "Participant",
            "backend-participant-stats": "ParticipantStats",
            "backend-questionnaire": "Questionnaire",
            "backend-study": "Study",
            "backend-study-duration": "StudyDuration",
        }
        for path in contracts.WEB_BACKEND_GOLDENS:
            with self.subTest(fixture=path.name):
                data = json.loads(path.read_text())
                if path.stem in ("backend-study-devices", "backend-ios-study-devices"):
                    for devices in data.values():
                        check_fixture_times(schemas, {"items": schemas["StudyDeviceInstance"]}, devices, path.name)
                else:
                    check_fixture_times(schemas, schemas[golden_models[path.stem]], data, path.name)
        for path, keys in [(contracts.FORM_WINDOW_FIXTURE, ("start", "end")),
                           (contracts.WEB_DAY_FIXTURE, ("start", "studyEnds", "studyDataExpires"))]:
            for index, row in enumerate(json.loads(path.read_text())):
                for key in keys:
                    check_fixture_clock(row[key], f"{path.name}[{index}].{key}")

    def test_registration_and_status_edits_share_only_the_writable_states(self):
        doc = yaml.safe_load(contracts.OPENAPI_PATH.read_text())
        schemas = doc["components"]["schemas"]
        allowed = {"ENROLLED", "NOT_ENROLLED", "PAUSED", "COLLECTION_COMPLETED"}
        self.assertEqual(allowed, set(schemas["WritableParticipationStatus"]["enum"]))
        self.assertEqual(allowed | {"UNKNOWN", "ERASED"}, set(schemas["ParticipationStatus"]["enum"]))
        route = "/chronicle/v3/study/{studyId}/participant"
        post = doc["paths"][route]["post"]
        patch = doc["paths"][route + "/{participantId}/status"]["patch"]
        body = post["requestBody"]["content"]["application/json"]["schema"]
        constraint, = (part for part in body["allOf"] if "participationStatus" in part.get("required", []))
        query, = (arg for arg in patch["parameters"] if arg.get("name") == "participationStatus")
        for schema in (constraint["properties"]["participationStatus"], query["schema"]):
            self.assertEqual("#/components/schemas/WritableParticipationStatus", schema["$ref"])
        for op in (post, patch):
            key = op["responses"]["400"]["$ref"].split("/")[-1]
            problem = doc["components"]["responses"][key]["content"]["application/problem+json"]["schema"]
            self.assertIn("tag:chronicle.internal,2026:PARTICIPATION_STATUS_NOT_WRITABLE",
                          problem["properties"]["type"]["enum"])
        self.assertNotIn("200", patch["responses"])
        self.assertNotIn("content", patch["responses"]["204"])

    def test_mobile_upload_and_enrollment_schemas_do_not_copy_route_identity(self):
        document = yaml.safe_load(contracts.OPENAPI_PATH.read_text())
        schemas = document["components"]["schemas"]
        visited = set()

        def check(schema):
            if not isinstance(schema, dict):
                return
            if "$ref" in schema:
                ref = schema["$ref"]
                self.assertTrue(ref.startswith("#/components/schemas/"))
                if ref not in visited:
                    visited.add(ref)
                    target = document
                    for token in ref[2:].split("/"):
                        target = target[token]
                    check(target)
            fields = schema.get("properties", {})
            self.assertFalse({"studyId", "participantId", "randomDeviceId"} & fields.keys())
            for field in fields.values():
                check(field)
            for key in ("items", "additionalProperties"):
                check(schema.get(key))
            for key in ("allOf", "oneOf", "anyOf"):
                for variant in schema.get(key, []):
                    check(variant)

        for path, operations in document["paths"].items():
            suffix = path.partition("/participant/{participantId}/")[2]
            if suffix not in ("enroll", "android") and not suffix.startswith(("android/", "ios/")):
                continue
            with self.subTest(path=path):
                for media in operations.get("post", {}).get("requestBody", {}).get("content", {}).values():
                    check(media["schema"])
        self.assertTrue({"AndroidDevice", "IOSDevice", "ChronicleUsageEvent", "ScreenTimeUsageEnvelope",
                         "AndroidDeviceSensorAvailability"} <= {ref.split("/")[3] for ref in visited})
        self.assertNotIn("name", schemas["IOSDevice"]["properties"])

    def test_only_study_reads_include_sensor_report_identity(self):
        schemas = yaml.safe_load(contracts.OPENAPI_PATH.read_text())["components"]["schemas"]
        upload = schemas["AndroidDeviceSensorAvailability"]["properties"]
        read = schemas["StudySensorAvailability"]["properties"]
        self.assertEqual({"participantId", "randomDeviceId"}, read.keys() - upload.keys())
        self.assertEqual(upload, {key: read[key] for key in upload})

    def test_nested_fixture_clock_rejects_missing_seconds_and_invalid_dates(self):
        schemas = yaml.safe_load(contracts.OPENAPI_PATH.read_text())["components"]["schemas"]
        schema = schemas["ScreenTimeUsageEnvelope"]
        payload = json.loads((contracts.PAYLOAD_FIXTURE_REGISTRY.parent / "screen-time-usage/valid.json").read_text())
        row = payload["records"][0]
        for timestamp in ("2026-07-15T00:00:00Z", "2024-02-29T00:00:00.123456789+05:45"):
            row["capturedAt"] = timestamp
            check_fixture_times(schemas, schema, payload, "usage")
        for timestamp in ("2026-07-15T00:00Z", "2026-07-15T00:00:00", "2026-07-15T00:00:00+01:60",
                          "2026-02-29T00:00:00Z", "2026-07-15T24:00:00Z", "not a timestamp", 0, None):
            row["capturedAt"] = timestamp
            with self.subTest(timestamp=timestamp), self.assertRaisesRegex(ValueError, r"records\[0\]\.capturedAt"):
                check_fixture_times(schemas, schema, payload, "usage")
        del row["capturedAt"]
        with self.assertRaisesRegex(ValueError, "capturedAt is required"):
            check_fixture_times(schemas, schema, payload, "usage")

    def test_mobile_millisecond_fields_document_clock_and_unit(self):
        schemas = yaml.safe_load(contracts.OPENAPI_PATH.read_text())["components"]["schemas"]
        expected = {
            ("AndroidInteractionEvent", "eventTimeMillis"): r"uptime|since boot",
            ("AndroidInteractionEvent", "dwellMillisSincePrev"): r"since the previous interaction",
            ("AndroidAudioContentEvent", "durationMillis"): r"duration",
            ("AndroidAudioContentEvent", "positionMillis"): r"playback position",
            ("AndroidSleepEvent", "segmentStartMillis"): r"epoch",
            ("AndroidSleepEvent", "segmentEndMillis"): r"epoch",
            ("AndroidHealthMetricEvent", "startMillis"): r"epoch",
            ("AndroidHealthMetricEvent", "endMillis"): r"epoch",
            ("AndroidAppNetworkUsageEvent", "bucketStartMillis"): r"epoch",
            ("AndroidAppNetworkUsageEvent", "bucketEndMillis"): r"epoch",
            ("AndroidSystemEvent", "clockShiftMillis"): r"epoch",
            ("AndroidDeviceSettingsEvent", "screenTimeoutMillis"): r"duration",
        }
        fields = {
            (model, name): field
            for model, schema in schemas.items()
            for name, field in schema.get("properties", {}).items()
            if "Millis" in name
        }
        self.assertEqual(set(expected), set(fields), "Classify the clock of each new millisecond field")
        for key, field in fields.items():
            with self.subTest(field=key):
                self.assertEqual(("integer", "int64"), (field["type"], field["format"]))
                description = field["description"].lower()
                self.assertRegex(description, r"\b(ms|millis|milliseconds)\b")
                self.assertRegex(description, expected[key])

    def test_researcher_dialog_and_api_share_the_participation_table(self):
        schema = contracts.load_schema()
        web = contracts.researcher_transitions(schema, include_api_only=False)
        api = contracts.researcher_transitions(schema, include_api_only=True)
        editable = {"ENROLLED", "PAUSED", "COLLECTION_COMPLETED", "NOT_ENROLLED"}
        self.assertEqual(editable | {"UNKNOWN", "ERASED"}, set(api))
        for status, targets in api.items():
            with self.subTest(status=status):
                self.assertEqual(editable - {status} if status in editable else set(), set(targets))
                self.assertEqual(web[status], targets[:len(web[status])])
        self.assertEqual(["ENROLLED"], web["NOT_ENROLLED"])
        self.assertIn("COLLECTION_COMPLETED", api["PAUSED"])
        self.assertNotIn("COLLECTION_COMPLETED", web["PAUSED"])

        # Change one edge at its owner and exercise both real renderers.
        row = schema["enums"]["ParticipationStatus"]["permissible_values"]["PAUSED"]
        row["annotations"]["researcherTargets"]["value"] = "NOT_ENROLLED"
        self.assertIn("  PAUSED: ['NOT_ENROLLED'],", contracts.render_typescript(schema))
        kotlin = contracts.researcher_enrollment_contract(schema)
        paused = kotlin.split("ParticipationStatus.PAUSED.name to setOf(", 1)[1].split(")", 1)[0]
        self.assertNotIn("ParticipationStatus.ENROLLED", paused)
        self.assertIn("ParticipationStatus.COLLECTION_COMPLETED", paused)

    def test_researcher_table_rejects_missing_invalid_and_fallback_edges(self):
        schema = contracts.load_schema()
        rows = schema["enums"]["ParticipationStatus"]["permissible_values"]
        for status, key, value in [
            ("PAUSED", "researcherTargets", None),
            ("PAUSED", "researcherTargets", "FUTURE_STATUS"),
            ("PAUSED", "researcherTargets", "PAUSED"),
            ("PAUSED", "researcherApiOnlyTargets", "ENROLLED"),
            ("UNKNOWN", "researcherTargets", "ENROLLED"),
            ("ERASED", "researcherApiOnlyTargets", "NOT_ENROLLED"),
            ("ENROLLED", "researcherTargets", "UNKNOWN"),
            ("PAUSED", "researcherApiOnlyTargets", "ERASED"),
        ]:
            with self.subTest(status=status, key=key, value=value), patch.dict(
                rows[status]["annotations"], {key: {"value": value}}
            ), self.assertRaises(ValueError):
                contracts.researcher_transitions(schema, include_api_only=True)

    def test_missing_decision_has_one_stable_problem_type(self):
        schema = contracts.load_schema()
        uri = "tag:chronicle.internal,2026:DECISION_UNKNOWN"
        self.assertEqual(uri, contracts.domain_contract(schema)["contracts"]["decisionUnknownType"])
        self.assertIn(f'DECISION_UNKNOWN_TYPE: String = "{uri}"', contracts.render_kotlin_constants(schema))
        with patch.object(contracts.PROBLEM_TYPES.__class__, "read_text", return_value='{"DECISION_UNKNOWN":"about:blank"}'):
            with self.assertRaisesRegex(ValueError, "DECISION_UNKNOWN"):
                contracts.problem_type("DECISION_UNKNOWN")

    def test_battery_upload_presence_build_and_problem_types(self):
        schema = contracts.load_schema()
        source = source_body(schema, 'ios', 'ios_battery')
        route = contracts.annotation(source, 'uploadPath')
        request = yaml.safe_load(contracts.OPENAPI_PATH.read_text())['paths'][route]['post']['requestBody']['content']
        self.assertIn('application/json', request)
        self.assertEqual('binary', request['application/x-protobuf']['schema']['format'])
        envelope, record = contracts.ios_battery_contract(schema).split('message IosBatteryRecord {')
        for name in ('producer_version', 'distribution', 'build_number'):
            self.assertIn(f'optional string {name} =', envelope)
            self.assertNotIn(name, record)
        self.assertIn('optional double level = 7;', record)
        self.assertIn('optional bool low_power_mode = 9;', record)
        self.assertIn('BATTERY_STATE_UNKNOWN = 1;', record)
        for code in ('REQUEST_FIELD_REJECTED', 'UPLOAD_EVIDENCE_MISSING', 'UPLOAD_ROW_REJECTED'):
            self.assertIn(f'{code}_TYPE: String = "{contracts.problem_type(code)}"', contracts.render_kotlin_constants(schema))

    def test_upload_size_problem_type(self):
        uri = "tag:chronicle.internal,2026:REQUEST_TOO_LARGE"
        self.assertEqual(uri, contracts.domain_contract(contracts.load_schema())["contracts"]["requestTooLargeType"])
        self.assertIn(f'REQUEST_TOO_LARGE_TYPE: String = "{uri}"', contracts.render_kotlin_constants(contracts.load_schema()))

    def test_captured_zone_limit_is_shared_across_wire_names(self):
        document = yaml.safe_load(contracts.OPENAPI_PATH.read_text())
        schemas = document['components']['schemas']
        for name, key in [('BatterySample', 'timezone'), ('IosBatteryEvent', 'zone'),
                          ('ScreenTimeUsageRecord', 'timezoneIdentifier')]:
            field = schemas[name]['properties'][key]
            self.assertEqual((100, 100), (field['maxLength'], field['x-maxLengthUtf16']))
        schemas['IosBatteryEvent']['properties']['zone']['x-maxLengthUtf16'] = 64
        with self.assertRaisesRegex(ValueError, 'IosBatteryEvent.zone'):
            with_spec(document, lambda: contracts.api_constraint_outputs(contracts.load_schema()))

    def test_acknowledgment_generated_limit_uses_the_utf16_owner(self):
        document = yaml.safe_load(contracts.OPENAPI_PATH.read_text())
        schemas = document['components']['schemas']
        for name in ('AndroidCollectionAcknowledgment', 'IosCollectionAcknowledgment'):
            field = schemas[name]['properties']['appVersion']
            self.assertEqual(64, field['x-maxLengthUtf16'])
            field['x-maxLengthUtf16'] = 65
        outputs = with_spec(document, lambda: contracts.api_constraint_outputs(contracts.load_schema()))
        target = ROOT / 'chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/CollectionAcknowledgmentConstraints.kt'
        self.assertIn('public const val MAX_APP_VERSION_UTF16_LENGTH: Int = 65', outputs[target])

    def test_acknowledgments_of_both_platforms_bound_app_version_alike(self):
        document = yaml.safe_load(contracts.OPENAPI_PATH.read_text())
        document['components']['schemas']['IosCollectionAcknowledgment']['properties']['appVersion']['x-maxLengthUtf16'] = 65
        with self.assertRaisesRegex(ValueError, 'bound appVersion alike'):
            with_spec(document, lambda: contracts.api_constraint_outputs(contracts.load_schema()))

    def test_every_ios_record_reuses_the_producer_version_constraint(self):
        document = yaml.safe_load(contracts.OPENAPI_PATH.read_text())
        document['components']['schemas']['IosPedometerBin']['properties']['producerVersion'] = {'type': 'string'}
        with self.assertRaisesRegex(ValueError, 'IosPedometerBin.producerVersion'):
            with_spec(document, lambda: contracts.api_constraint_outputs(contracts.load_schema()))

    def test_producer_version_bounds_are_generated_from_the_openapi_owner(self):
        self.assertTrue(hasattr(contracts, 'api_constraint_outputs'))
        output = contracts.api_constraint_outputs(contracts.load_schema())
        target = ROOT / 'chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/ProducerVersionConstraints.kt'
        self.assertIn(target, output)
        self.assertIn('public const val MAX_LENGTH: Int = 64', output[target])
        literal = re.search(r'const val PATTERN: String\s*=\s*(.+)', output[target]).group(1)
        pattern = yaml.safe_load(contracts.OPENAPI_PATH.read_text())['components']['schemas']['BatterySample']['properties']['producerVersion']['pattern']
        self.assertEqual(pattern, json.loads(literal))

    def test_producer_version_uses_exact_unicode_white_space_members(self):
        pattern = yaml.safe_load(contracts.OPENAPI_PATH.read_text())['components']['schemas']['BatterySample']['properties']['producerVersion']['pattern']
        # Unicode PropList White_Space, 25 code points; nearby controls/BOM are outside this declared set.
        white_space = [*range(0x0009, 0x000E), 0x0020, 0x0085, 0x00A0, 0x1680,
                       *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F, 0x205F, 0x3000]
        self.assertEqual(25, len(white_space))
        for codepoint in white_space:
            self.assertIsNone(re.fullmatch(pattern, chr(codepoint)))
        for value in ('v1.2.3', '\u001c', '\u200b', '\ufeff', ' \U0001f642 '):
            self.assertIsNotNone(re.fullmatch(pattern, value))

    def test_storage_codes_are_order_independent_and_unique_across_platforms(self):
        schema = contracts.load_schema()
        original = contracts.storage_outputs(schema)
        enum = schema['enums']['AndroidCollectionSource']
        enum['permissible_values'] = dict(reversed(enum['permissible_values'].items()))
        self.assertEqual(original, contracts.storage_outputs(schema))
        for invalid in (0, 32768, 101):
            with self.subTest(code=invalid), self.assertRaisesRegex(ValueError, 'storageCode'):
                source_body(schema, 'android', 'android_usage_events')['annotations']['storageCode']['value'] = invalid
                contracts.storage_outputs(schema)

    def test_record_codes_preserve_explicit_numbers_and_spelling(self):
        rows = [['health_metrics.metric_type', 32767, 'STEPS'], ['health_metrics.metric_type', 7, 'steps'],
                ['ios_network_path_events.interfaces', 7, 'wiredEthernet']]
        expected = ["    ('health_metrics.metric_type', 7, 'steps')",
                    "    ('health_metrics.metric_type', 32767, 'STEPS')",
                    "    ('ios_network_path_events.interfaces', 7, 'wiredEthernet')"]
        self.assertEqual(expected, contracts.record_codes(rows))
        self.assertEqual(expected, contracts.record_codes(rows[::-1]))

    def test_record_codes_reject_duplicates_and_malformed_values(self):
        row = ['app_audio_activity.event_type', 1, 'PLAYBACK']
        for invalid in ([], {}, [row[:2]], [row, row], [row, [row[0], 2, row[2]]],
                        [row, [row[0], 1, 'OTHER']], [['bad', 1, 'LABEL']], [['a.b', 1, ' padded ']],
                        [['a.b', 1, "a'b"]], [['a.b', 1, None]],
                        *([['a.b', code, 'LABEL']] for code in (True, 1.5, '1', 0, -1, 32768))):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                contracts.record_codes(invalid)

    def test_record_seed_matches_its_own_catalog(self):
        self.assertIn(contracts.STORAGE_RECORD_VALUES, contracts.INPUTS)
        rows = json.loads(contracts.STORAGE_RECORD_VALUES.read_text())
        # 33 since the separated types: battery_telemetry.trigger, device_settings.trigger and the
        # upload_diagnostics prompt_outcome, read_outcome and read_trigger codes.
        self.assertEqual(33, len({column for column, _, _ in rows}))
        self.assertIn(['upload_diagnostics.prompt_outcome', 4, 'UNANSWERED'], rows)
        self.assertIn(['battery_telemetry.trigger', 1, 'SAMPLE'], rows)
        self.assertNotIn('health_metrics.unit', {column for column, _, _ in rows})
        self.assertIn(['app_audio_activity.event_type', 8, 'PLAYBACK'], rows)
        self.assertIn(['health_metrics.metric_type', 1, 'STEPS'], rows)
        self.assertIn(['health_metrics.metric_type', 23, 'steps'], rows)
        outputs = contracts.storage_outputs(contracts.load_schema())
        for name in ('R__record_codes.sql', 'R__code_values.sql'):
            path = contracts.STORAGE_MIGRATIONS / name
            self.assertEqual(path.read_text(), outputs[path])

    def test_storage_graph_rejects_missing_edges_and_stale_anchors(self):
        schema = contracts.load_schema()
        edge = json.loads(contracts.STORAGE_TRANSITIONS.read_text())[0]
        with patch.object(contracts, "STORAGE_TRANSITIONS") as catalog:
            for edges, reason in (([], "Empty storage"), ([edge, edge], "duplicate transition"),
                                  ([dict(edge, check=None)], "check or an explicit gap"),
                                  ([dict(edge, check=dict(edge["check"], anchor="renamedTestForTest"))], "anchor must be unique"),
                                  ([dict(edge, anchor="missingFunctionNameForTest")], "anchor must be unique")):
                catalog.read_text.return_value = json.dumps(edges)
                with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                    contracts.storage_graph(schema, {})

    def test_storage_graph_checks_routes_and_owners_in_both_directions(self):
        schema = contracts.load_schema()
        paths = yaml.safe_load(contracts.OPENAPI_PATH.read_text())["paths"]
        outputs = contracts.storage_graph(schema, paths)
        graph = outputs[ROOT / "docs/generated/storage-state-graph.md"]
        page = outputs[ROOT / "docs/generated/storage-state-graph.html"]
        catalog = json.loads(page.split('id="catalog">', 1)[1].split("</script>", 1)[0])
        expected = json.loads(contracts.STORAGE_TRANSITIONS.read_text())
        for edge in catalog:
            self.assertIn("## " + edge["section"], graph)
            for site in (edge, edge["check"]) if "check" in edge else (edge,):
                line = site.pop("line")
                self.assertIn(site["anchor"], (ROOT / site["file"]).read_text().splitlines()[line - 1])
                self.assertIn(f'{site["file"]}#L{line}', graph)
            if "gap" in edge:
                self.assertIn("BLOCKED - " + edge["when"], graph)
        self.assertEqual(expected, catalog)
        self.assertIn("31 families with registered fixtures", graph)
        self.assertIn("27 android-release-diagnostics | android_upload_diagnostics | uploadAndroidReleaseDiagnostics", graph)
        self.assertIn("26 ios-upload-diagnostics | ios_chronicle_diagnostics | uploadIosUploadDiagnostics", graph)
        self.assertIn("android_usage_events_activity_class", graph)
        self.assertIn("Pending enrollment --> Enrollment replay", graph)
        self.assertIn("Enrollment edit --> Status change refused", graph)
        self.assertIn("Enrollment edit --> Status accepted", graph)
        self.assertIn("Restored --> Withheld", graph)
        self.assertIn("Queued --> Withheld : A sensor row lacks its capture decision", graph)
        self.assertNotIn("Queued --> LegacyUpload", graph)
        for client in ("Android", "iOS research", "iOS Screen Time"):
            self.assertIn(f"Decision unknown --> {client} copy held", graph)
        self.assertIn("Held --> Retained", graph)
        self.assertIn("V17 --> Rehearsed", graph)
        self.assertIn("Rehearsed --> V17", graph)
        self.assertIn("Committed --> Candidate", graph)
        self.assertIn("Stopped --> Purged", graph)
        self.assertIn("V17 --> HeldForMapping", graph)
        self.assertIn("LegacyCapture --> OrderedCapture", graph)
        source = source_body(schema, "android", "android_upload_diagnostics")["annotations"]
        source["table"]["value"] = "wrong_table"
        with self.assertRaisesRegex(ValueError, "mismatch for android-upload-diagnostics"):
            contracts.storage_graph(schema, paths)
        source["table"]["value"] = "upload_diagnostics"
        schema["enums"]["UploadFamily"]["permissible_values"]["unassigned"] = {
            "annotations": {"storageCode": {"value": 32000}}
        }
        with self.assertRaisesRegex(ValueError, "Unmapped upload family unassigned"):
            contracts.storage_graph(schema, paths)

    def test_storage_families_cover_payload_registry(self):
        schema = contracts.load_schema()
        del schema['enums']['UploadFamily']['permissible_values']['android-sensor-data']
        with self.assertRaisesRegex(ValueError, 'android-sensor-data'):
            contracts.storage_outputs(schema)

    def test_collection_sources_are_one_generated_catalog_per_platform(self):
        sources = contracts.all_collection_sources(contracts.load_schema())
        ids = [source['id'] for source in sources]
        self.assertEqual(len(ids), len(set(ids)))
        for source in sources:
            self.assertTrue(source['id'].startswith(source['platform'] + '_'), source['id'])
        sensors = {s['androidSensorType']: s['sensorSampling'] for s in sources if s.get('androidSensorType')}
        self.assertEqual(
            {'accelerometer', 'gyroscope', 'magnetometer', 'gravity', 'linearAcceleration', 'rotationVector'},
            {sensor for sensor, cadence in sensors.items() if cadence == 'continuous'},
        )
        self.assertEqual(
            {'stepCounter', 'light', 'proximity', 'significantMotion', 'tiltDetector', 'screenOrientation'},
            {sensor for sensor, cadence in sensors.items() if cadence == 'onChange'},
        )
        ios = {source['id']: source for source in sources if source['platform'] == 'ios'}
        self.assertEqual(['ios_screen_time', 'ios_chronicle_diagnostics'],
                         [i for i, source in ios.items() if 'app_store' in source['builds']])
        self.assertFalse(ios['ios_healthkit']['active'])

    def test_android_sources_sharing_a_table_share_the_download(self):
        sources = contracts.all_collection_sources(contracts.load_schema())
        # Since the 19 Dec separation each usage-log type has its own table; only the hardware sensors share one.
        for table, export, source_count in (
            ('chronicle_usage_events', 'AndroidAppUsage', 1),
            ('android_sensor_data', 'AndroidSensor', 12),
        ):
            group = [source for source in sources if source['table'] == table]
            self.assertEqual(source_count, len(group))
            self.assertEqual({('android', export)}, {(source['platform'], source['exportType']) for source in group})

    def test_collection_source_contract_rejects_planted_drift(self):
        """Each mutation breaks one rule the source contract promises; the validator must name it."""
        def ontology(mutate):
            def run():
                schema = contracts.load_schema()
                mutate(schema)
                contracts.all_collection_sources(schema)
            return run

        def spec(mutate):
            document = yaml.safe_load(contracts.OPENAPI_PATH.read_text())
            mutate(document)
            return lambda: with_spec(document, lambda: contracts.all_collection_sources(contracts.load_schema()))

        ios_battery_path = '/chronicle/v4/study/{studyId}/participant/{participantId}/ios/battery'
        cases = [
            ('OpenAPI has no POST ' + re.escape(ios_battery_path),
             spec(lambda d: d['paths'].pop(ios_battery_path))),
            ('does not take IosBatteryEvent',
             spec(lambda d: d['paths'][ios_battery_path]['post']['requestBody']['content']['application/json']
                  ['schema']['items'].update({'$ref': '#/components/schemas/IosPedometerBin'}))),
            ('is a device upload no collection source owns',
             spec(lambda d: d['paths'].update({'/chronicle/v4/study/{studyId}/participant/{participantId}/ios/extra':
                                              d['paths'][ios_battery_path]}))),
            ('OpenAPI IosCollectionSource enum must equal',
             spec(lambda d: d['components']['schemas']['IosCollectionSource']['enum'].reverse())),
            ('OpenAPI IosSourceSetting properties',
             spec(lambda d: d['components']['schemas']['IosSourceSetting']['properties'].pop('keepRunningWithLocation'))),
            ('is never enabled implicitly',
             ontology(lambda s: source_body(s, 'ios', 'ios_sound_classification')['annotations']
                      .update({'defaultEnabled': {'value': 'true'}}))),
            ('ios_battery: a source the App Store build does not collect is off by default',
             ontology(lambda s: source_body(s, 'ios', 'ios_battery')['annotations']
                      .update({'defaultEnabled': {'value': 'true'}}))),
            ('option sensorPolicy is not a ios CollectionSourceOption',
             ontology(lambda s: source_body(s, 'ios', 'ios_pedometer')['annotations']['options']
                      .update({'value': ['pedometerPolicy', 'sensorPolicy']}))),
            ('a reserved source has no upload',
             ontology(lambda s: source_body(s, 'ios', 'ios_healthkit')['annotations']
                      .update({'builds': {'value': ['research']}}))),
            ('an id must start with ios_',
             ontology(lambda s: s['enums']['IosCollectionSource']['permissible_values'].update(
                 {'battery_ios': source_body(s, 'ios', 'ios_battery')}))),
            ('collectionCadence is accepted exactly by interval-gated sources',
             ontology(lambda s: source_body(s, 'android', 'android_battery')['annotations']
                      .update({'intervalGated': {'value': 'false'}}))),
            ('table android_sensor_data must use one export type',
             ontology(lambda s: source_body(s, 'android', 'android_sensor_light')['annotations']
                      .update({'exportType': {'value': 'AndroidBattery'}}))),
            ('table android_sensor_data is shared across platforms',
             ontology(lambda s: source_body(s, 'ios', 'ios_battery')['annotations']
                      .update({'table': {'value': 'android_sensor_data'}}))),
            ('exportType AndroidSensor is shared across platforms',
             ontology(lambda s: source_body(s, 'ios', 'ios_battery')['annotations']
                      .update({'exportType': {'value': 'AndroidSensor'}}))),
            ('exportType AndroidBattery must refer to one table',
             ontology(lambda s: source_body(s, 'android', 'android_connectivity')['annotations']
                      .update({'exportType': {'value': 'AndroidBattery'}}))),
        ]
        for message, run in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    run()

    def test_generated_document_title_uses_sentence_case(self):
        title = contracts.render_markdown(contracts.load_schema()).splitlines()[0]
        self.assertEqual('# Chronicle generated contracts', title)

    def test_new_shared_enums_have_one_owner_and_generated_kotlin_consumers(self):
        schema = contracts.load_schema()
        for name in ('ApiKeyScope', 'ParticipantFormKind', 'UploadType'):
            self.assertIn(name, schema['enums'])
        outputs = contracts.study_enum_outputs(schema)
        for name, target in (
            ('ApiKeyScope', 'chronicle-api/src/main/kotlin/com/openlattice/chronicle/apikey/ApiKeyScope.kt'),
            ('ParticipantFormKind', 'chronicle-models/src/main/kotlin/com/openlattice/chronicle/participantaccess/ParticipantFormKind.kt'),
            ('UploadType', 'chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/UploadType.kt'),
        ):
            self.assertIn(ROOT / target, outputs)
            for value, _ in contracts.enum_values(schema, name):
                self.assertIn(f'    {value}', outputs[ROOT / target])
        self.assertIn('AndroidSensorRejected', dict(contracts.enum_values(schema, 'UploadType')))

    def test_database_constraints_are_derived_from_the_ontology(self):
        self.assertTrue(hasattr(contracts, 'fresh_schema_output'), 'Database constraints must be generated')
        schema = contracts.load_schema()
        generated = contracts.fresh_schema_output(schema)
        self.assertIn("CHECK (participant_id ~ '^(?![.]{1,2}$)[A-Za-z0-9_.-]{1,255}$')", generated)
        self.assertIn("CHECK (upload_type IN ('Android', 'AndroidSensor', 'AndroidSensorRejected'))", generated)

    def test_producer_database_bound_follows_the_openapi_scalar(self):
        document = yaml.safe_load(contracts.OPENAPI_PATH.read_text())
        document['components']['schemas']['BatterySample']['properties']['producerVersion']['maxLength'] = 65
        scratch = ROOT / 'build/operator-test-runs'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            source = Path(directory) / 'contract.yaml'
            source.write_text(yaml.safe_dump(document))
            with patch.object(contracts, 'OPENAPI_PATH', source):
                output = contracts.fresh_schema_output(contracts.load_schema())
        constraint = next(line for line in output.splitlines() if 'ADD CONSTRAINT battery_telemetry_producer_version_check ' in line)
        self.assertIn('char_length(producer_version) <= 65', constraint)

    def test_producer_database_regex_is_safe_for_strict_dump_framing(self):
        generated = contracts.fresh_schema_output(contracts.load_schema())
        constraint = next(line for line in generated.splitlines()
                          if 'ADD CONSTRAINT battery_telemetry_producer_version_check ' in line)
        self.assertNotIn("\\", constraint)

    def test_producer_database_regex_preserves_backslash_and_apostrophe_quoting(self):
        document = yaml.safe_load(contracts.OPENAPI_PATH.read_text())
        document['components']['schemas']['BatterySample']['properties']['producerVersion']['pattern'] = r"a\b'c"
        scratch = ROOT / 'build/operator-test-runs'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            source = Path(directory) / 'contract.yaml'
            source.write_text(yaml.safe_dump(document))
            with patch.object(contracts, 'OPENAPI_PATH', source):
                output = contracts.fresh_schema_output(contracts.load_schema())
        constraint = next(line for line in output.splitlines()
                          if 'ADD CONSTRAINT battery_telemetry_producer_version_check ' in line)
        self.assertEqual(
            "ALTER TABLE public.battery_telemetry ADD CONSTRAINT battery_telemetry_producer_version_check "
            "CHECK (producer_version IS NULL OR (char_length(producer_version) <= 64 "
            "AND producer_version ~ ('a' || chr(92) || 'b''c')));", constraint)
        self.assertNotIn("\\", constraint)


if __name__ == '__main__':
    unittest.main()

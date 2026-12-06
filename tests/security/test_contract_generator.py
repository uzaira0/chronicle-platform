"""LinkML owns every shared enum and the generated database value constraints."""
import importlib.util
import json
import re
import tempfile
import unittest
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


class ContractGeneratorTest(unittest.TestCase):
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
        self.assertEqual(['ios_screen_time'], [i for i, source in ios.items() if 'app_store' in source['builds']])
        self.assertFalse(ios['ios_healthkit']['active'])

    def test_android_sources_sharing_a_table_share_the_download(self):
        sources = contracts.all_collection_sources(contracts.load_schema())
        for table, export, source_count in (
            ('chronicle_usage_events', 'AndroidUsageEvents', 4),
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
            ('table chronicle_usage_events must use one export type',
             ontology(lambda s: source_body(s, 'android', 'android_user_identification')['annotations']
                      .update({'exportType': {'value': 'AndroidBattery'}}))),
            ('table android_sensor_data is shared across platforms',
             ontology(lambda s: source_body(s, 'ios', 'ios_battery')['annotations']
                      .update({'table': {'value': 'android_sensor_data'}}))),
            ('exportType AndroidSensor is shared across platforms',
             ontology(lambda s: source_body(s, 'ios', 'ios_battery')['annotations']
                      .update({'exportType': {'value': 'AndroidSensor'}}))),
            ('exportType AndroidBattery must refer to one table',
             ontology(lambda s: source_body(s, 'android', 'android_sensor_availability')['annotations']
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

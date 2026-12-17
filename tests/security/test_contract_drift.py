"""The executable contract lint rejects incomplete wire schemas and copied values."""
import importlib.util
import inspect
import json
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('contract_drift', ROOT / 'tests/security/contract-drift-diff.py')
drift = importlib.util.module_from_spec(spec)
argv = sys.argv
sys.argv = [sys.argv[0]]
spec.loader.exec_module(drift)
sys.argv = argv


class ContractDriftTest(unittest.TestCase):
    def setUp(self):
        drift.failures.clear()
        for name in ("check_numeric_units", "check_typed_bodies", "check_request_operations", "check_api_literal_unions"):
            self.assertTrue(hasattr(drift, name), f"Missing contract lint: {name}")

    def test_release_route_requires_both_placeholder_and_file_server(self):
        apk = "/download-app/chronicle.apk"
        self.assertIn(apk, drift.edge_routes())
        self.assertNotIn("/download-app/other.apk", drift.edge_routes())
        read = Path.read_text
        for filename in ("snippets.caddy", "build-selfhost-release.py"):
            def altered(path):
                text = read(path)
                return text.replace(apk, "/other.apk") if path.name == filename else text
            with self.subTest(filename=filename), patch.object(Path, "read_text", altered):
                self.assertNotIn(apk, drift.edge_routes())

    def test_device_type_rejects_case_drift_and_unrestricted_strings(self):
        contracts = json.loads(drift.LINKML.read_text())["contracts"]
        schemas = yaml.safe_load((ROOT / 'chronicle-api/chronicle.yaml').read_text())["components"]["schemas"]
        sources = {p: [s["id"] for s in contracts[f"{p}CollectionSources"]] for p in contracts["collectionPlatforms"]}
        drift.check_openapi(contracts, schemas, sources)
        self.assertEqual([], drift.failures)
        device = schemas["StudyDeviceInstance"]["properties"]["deviceType"]
        for values in (["None", "ANDROID", "Ios"], None):
            drift.failures.clear()
            if values:
                device["enum"] = values
            else:
                device.pop("enum")
            drift.check_openapi(contracts, schemas, sources)
            self.assertEqual(["OpenAPI StudyDeviceInstance.deviceType must match SourceDeviceType"], drift.failures)

    def test_device_usage_publishes_seconds(self):
        document = yaml.safe_load((ROOT / 'chronicle-api/chronicle.yaml').read_text())
        drift.check_numeric_units(document['components']['schemas'])
        self.assertEqual([], drift.failures)

    def test_component_references_resolve(self):
        document = yaml.safe_load((ROOT / 'chronicle-api/chronicle.yaml').read_text())
        references = set(re.findall(r'#/components/schemas/([^" ]+)', json.dumps(document)))
        for reference in references:
            node = document['components']['schemas']
            for token in reference.split('/'):
                self.assertIn(token, node, reference)
                node = node[token]

    def test_android_checks_sources_outside_local_builds_and_rehearsals(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".work" if (ROOT / ".work").is_dir() else ROOT) as tmp:
            root = Path(tmp)
            for source in ("app/src/main/A.kt", "app/build/B.kt", ".work/copy/app/src/main/C.kt"):
                path = root / source
                path.parent.mkdir(parents=True)
                path.touch()
            with patch.object(drift, "ANDROID", root):
                self.assertEqual([root / "app/src/main/A.kt"], list(drift.android_kotlin_files()))

    def test_wal_timeline_is_an_identifier_only_on_release_spans(self):
        schema = {"properties": {"acceptTimeline": {"type": "integer"}}}
        drift.check_numeric_units({"UploadReleaseSpan": schema, "Other": schema})
        self.assertEqual(["OpenAPI numeric measurement has no unit: Other.acceptTimeline"], drift.failures)

    def test_unit_lint_rejects_unnamed_duration(self):
        drift.check_numeric_units({'Usage': {'properties': {
            'totalTime': {'type': 'number'}, 'samplingRate': {'type': 'number'},
        }}})
        self.assertEqual(2, len(drift.failures))

    def test_unit_lint_accepts_units_and_timestamp_formats(self):
        drift.check_numeric_units({'Usage': {'properties': {
            'durationSeconds': {'type': 'number'},
            'samplingRateHz': {'type': 'number'},
            'totalTime': {'type': 'number', 'description': 'Total seconds.'},
            'timestamp': {'type': 'string', 'format': 'date-time'},
        }}})
        self.assertEqual([], drift.failures)

    def test_all_request_and_response_objects_are_typed(self):
        document = yaml.safe_load((ROOT / 'chronicle-api/chronicle.yaml').read_text())
        self.assertIn('schemas', inspect.signature(drift.check_typed_bodies).parameters)
        drift.check_typed_bodies(document['paths'], document['components']['schemas'])
        self.assertEqual([], drift.failures)

    def test_opaque_nested_response_is_rejected(self):
        drift.check_typed_bodies({'/test': {'get': {'responses': {'200': {'content': {
            'application/json': {'schema': {'type': 'array', 'items': {'type': 'object'}}},
        }}}}}})
        self.assertEqual(1, len(drift.failures))

    def test_opaque_referenced_component_is_rejected(self):
        self.assertIn('schemas', inspect.signature(drift.check_typed_bodies).parameters)
        drift.check_typed_bodies({'/test': {'post': {'requestBody': {'content': {
            'application/json': {'schema': {'$ref': '#/components/schemas/Body'}},
        }}}}}, {'Body': {'type': 'object'}})
        self.assertEqual(1, len(drift.failures))

    def test_web_methods_must_match_the_documented_operation(self):
        paths = {'/chronicle/v3/test': {'get': {}}}
        drift.check_request_operations(paths, [{'path': '/test', 'method': 'POST', 'callee': 'baseQuery'}], set())
        self.assertEqual(1, len(drift.failures))

    def test_api_layer_cannot_copy_a_wire_enum(self):
        for source in ("export type Scope = 'READ' | 'WRITE';", "export type Scope =\n | 'READ'\n | 'WRITE';"):
            drift.failures.clear()
            drift.check_api_literal_unions(source)
            self.assertEqual(1, len(drift.failures))
        drift.failures.clear()
        drift.check_api_literal_unions("export type Scope = components['schemas']['Scope'];")
        self.assertEqual([], drift.failures)

    def test_android_usage_wire_uses_the_newest_published_server_source(self):
        usage = runpy.run_path(str(ROOT / "tests/security/android-usage-wire-contract.py"))
        pages = [[{"tag_name": "2026.12.6", "draft": False}, {"tag_name": "2026.12.8", "draft": True}],
                 [{"tag_name": "2026.12.7", "draft": False}]]
        revision = "a" * 40
        github = Mock(side_effect=[pages, {"release": "2026.12.7", "sourceRevision": revision}])
        with patch.dict(usage["published_server"].__globals__, github_json=github):
            self.assertEqual(("2026.12.7", revision), usage["published_server"]())
        self.assertIn("chronicle-image-sboms-2026.12.7.json", github.call_args.args)

    def test_android_usage_wire_validates_the_bundle_against_the_pinned_client(self):
        usage = runpy.run_path(str(ROOT / "tests/security/android-usage-wire-contract.py"))
        source = usage["client_source"]
        platform, android, tree, other = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
        for expected_commit, expected_tree, error in (
            (android, tree, None),
            (other, tree, "differs from platform gitlink"),
            (android, other, "differs from the pinned Git tree"),
        ):
            with self.subTest(error=error), patch.dict(
                source.__globals__, git=Mock(side_effect=[platform, f"160000 commit {android}\tchronicle", tree]),
            ):
                if error is None:
                    self.assertEqual((platform, android), source(ROOT, platform, expected_commit, expected_tree))
                else:
                    with self.assertRaisesRegex(ValueError, error):
                        source(ROOT, platform, expected_commit, expected_tree)

    def test_android_usage_wire_command_requires_both_android_pins(self):
        for flag in ("--android-revision", "--android-tree"):
            with self.subTest(flag=flag):
                result = subprocess.run([
                    sys.executable, "-B", str(ROOT / "tests/security/android-usage-wire-contract.py"),
                    "--client-revision", "HEAD", flag, "0" * 40,
                ], check=False, cwd=ROOT, capture_output=True, text=True, timeout=10)
                self.assertEqual(2, result.returncode, result.stderr)
                self.assertIn("--android-revision and --android-tree must be provided together", result.stderr)


if __name__ == '__main__':
    unittest.main()

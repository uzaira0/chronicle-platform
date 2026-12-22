import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import replay_ios


class FreshReplayTest(unittest.TestCase):
    project = "chronicle-release-smoke-1220-af4b20-base"
    metadata = (project + "\n/fixture", "postgres (PostgreSQL) 19.0",
                "127.0.0.1\n19481\nhttps://127.0.0.1:19443")

    def test_each_finished_role_checks_its_exports_before_starting_the_next(self):
        args = SimpleNamespace(simulator_udid="SIM", output=Path("out"), derived_data=None,
                               roles=["research", "settings_change"])
        invitations = [("/study", "s", "p"), RuntimeError("later role failed")]
        summary = '{"passedTests":1,"failedTests":0,"skippedTests":0}'
        with (patch.object(replay_ios, "invite", side_effect=invitations),
              patch.object(Path, "open"), patch("subprocess.Popen") as process,
              patch.object(replay_ios, "output", return_value=summary), patch("shutil.copyfile"),
              patch.object(replay_ios, "verify_exports") as verify,
              self.assertRaisesRegex(RuntimeError, "later role failed")):
            process.return_value.__enter__.return_value.wait.return_value = 0
            replay_ios.replay_studies(args, Path("work"), "/api", None, {}, "origin", "ca")
        verify.assert_called_once_with(None, "/study", {}, "research", "s", "p",
                                       args.output / "result-research.json", legacy=False)

    def test_omitted_roles_run_all_cases_on_both_paths(self):
        argv = ["--simulator-udid", "sim", "--output", "unused"]
        self.assertIsNone(replay_ios.parse_args(argv).pg19_fixture)
        argv.extend(["--pg19-fixture", self.project])
        self.assertEqual(replay_ios.parse_args(argv).roles, [])
        self.assertEqual(replay_ios.parse_args([*argv, "wire"]).roles, ["wire"])
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            replay_ios.parse_args([*argv, "absent"])
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            replay_ios.parse_args([*argv, "wire", "wire"])

    def test_malformed_local_endpoint_never_creates_the_output_directory(self):
        args = SimpleNamespace(pg19_fixture=self.project, simulator_udid="SIM", output=Path("unused"))
        devices = '{"devices":{"runtime":[{"udid":"SIM","isAvailable":true}]}}'
        for host in ("0.0.0.0", "[::]", "169.254.1.1", "[fe80::1]", "127.0.0.1:0", "localhost:",
                     "localhost:65536", "localhost:abc", "localhost?x", "localhost/foo", "localhost#frag"):
            responses = [devices, *self.metadata[:2], "127.0.0.1\n19481\nhttps://" + host]
            with (self.subTest(host=host), patch.object(replay_ios, "output", side_effect=responses),
                  patch.object(Path, "mkdir") as mkdir, self.assertRaises(ValueError)):
                replay_ios.replay(args)
            mkdir.assert_not_called()

    def test_release_smoke_uses_its_local_dashboard_and_current_exports(self):
        login = Mock(return_value=("browser", {}))
        with (patch.object(replay_ios, "output", side_effect=self.metadata),
              patch.object(Path, "read_text", return_value="-----BEGIN CERTIFICATE-----\nY2E=\n-----END CERTIFICATE-----"),
              patch("sys.stdin", io.StringIO("dummy\r\n")), patch.dict(replay_ios.CLIENT, dashboard_client=login)):
            fixture = replay_ios.open_pg19(self.project)
        login.assert_called_once_with("https://127.0.0.1:19481", "/fixture/tls/dashboard-ca.crt", "dummy")
        self.assertEqual(fixture, ("https://127.0.0.1:19481/chronicle/api/web", "browser", {},
                                   "https://127.0.0.1:19443", "Y2E"))

    def test_multiple_public_cas_are_rejected(self):
        pem = "-----BEGIN CERTIFICATE-----\nY2E=\n-----END CERTIFICATE-----\n"
        with (patch.object(replay_ios, "output", side_effect=self.metadata),
              patch.object(Path, "read_text", return_value=pem * 2),
              self.assertRaisesRegex(ValueError, "one public CA")):
            replay_ios.open_pg19(self.project)

    def test_refuse_other_stacks_older_postgres_and_remote_connections_before_login(self):
        for project, outputs in [
            ("live", []),
            (self.project, ["other\n/fixture"]),
            (self.project, [self.metadata[0], "postgres (PostgreSQL) 18.7"]),
            (self.project, [*self.metadata[:2], "0.0.0.0\n19481\nhttps://127.0.0.1:19443"]),
            (self.project, [*self.metadata[:2], "127.0.0.1\n19481\nhttps://8.8.8.8"]),
        ]:
            login = Mock()
            with (self.subTest(project=project, outputs=outputs), patch.dict(replay_ios.CLIENT, dashboard_client=login),
                  patch.object(replay_ios, "output", side_effect=outputs), self.assertRaises(ValueError)):
                replay_ios.open_pg19(project)
            login.assert_not_called()


class DiagnosticsReplayTest(unittest.TestCase):
    source = "ios_chronicle_diagnostics"
    instant = "2026-01-01T00:00:00.123Z"

    def setUp(self):
        self.event = {"eventId": "e", "day": "2026-01-01", "moduleFamily": "APP_RUNTIME",
                      "issueCode": "CLOCK_CHANGED", "count": 1, "clockShiftSeconds": -3600,
                      "firstOccurredAt": self.instant, "lastOccurredAt": self.instant}
        self.record = dict.fromkeys(field["name"] for field in replay_ios.EXPORTS[self.source][1])
        self.record.update(study_id="s", participant_id="p", random_device_id="d", event_id="e",
                           diagnostic_day="2026-01-01", module_family="APP_RUNTIME", issue_code="CLOCK_CHANGED",
                           occurrence_count=1, first_occurred_at=self.instant, last_occurred_at=self.instant,
                           clock_shift_seconds=-3600, uploaded_at="2026-01-01T00:00:01Z")

    def verify(self, role, records):
        build = "research" if role == "wire" else "app_store"
        receipt = Mock()
        receipt.read_text.return_value = json.dumps({
            "studyId": "s", "participantId": "p", "pendingAcks": 0, "deviceId": "d", "build": build,
            "plan": {"accepted": [self.source], "declined": [], "unavailable": []}, "diagnostics": self.event})
        ack = {"participantId": "p", "platform": "ios", "build": build, "sourceRandomDeviceId": "d",
               "acknowledgedSources": [self.source], "declinedSources": [], "unavailableSources": []}
        request = Mock(side_effect=[[ack], {"p": [{"randomDeviceId": "d"}]}, records])
        exports = {self.source: replay_ios.EXPORTS[self.source]}
        with patch.dict(replay_ios.CLIENT, request=request), patch.object(replay_ios, "EXPORTS", exports):
            replay_ios.verify_exports(None, "/study", {}, role, "s", "p", receipt)

    def test_diagnostics_have_an_event_id_and_no_research_queue_on_both_builds(self):
        for role in ("wire", "app_store"):
            with self.subTest(role=role):
                self.verify(role, [self.record])

    def test_legacy_fixture_requires_disabled_diagnostics_and_no_exported_events(self):
        result = {"settingsRead": {"enabled": ["ios_screen_time"]}, "diagnostics": {}}
        replay_ios.verify_diagnostics(result, {}, [], "wire", legacy=True)
        with self.assertRaises(AssertionError):
            replay_ios.verify_diagnostics(result, {"e": self.record}, [], "wire", legacy=True)
        result["settingsRead"]["enabled"].append(self.source)
        with self.assertRaises(AssertionError):
            replay_ios.verify_diagnostics(result, {}, [], "wire", legacy=True)

    def test_diagnostics_require_the_native_event_once_with_the_original_values(self):
        for wrong in [[], [self.record, self.record], [dict(self.record, event_id="another")],
                      [dict(self.record, occurrence_count=True)], [dict(self.record, clock_shift_seconds=3600)],
                      [dict(self.record, last_occurred_at="2026-01-01T00:00:01Z")],
                      [dict(self.record, random_device_id="other")]]:
            with self.subTest(records=wrong), self.assertRaises(AssertionError):
                self.verify("wire", wrong)


class BatteryReplayTest(unittest.TestCase):
    def test_screen_time_export_includes_typed_timezone_provenance(self):
        _, fields = replay_ios.EXPORTS["ios_screen_time"]
        self.assertEqual([field for field in fields if field["name"] == "timezone_provenance"],
                         [{"name": "timezone_provenance", "type": "text"}])

    def test_pause_uses_the_selected_participants_status_revision(self):
        request = Mock(side_effect=[[{"participantId": "other", "statusRevision": 17},
                                    {"participantId": "p", "statusRevision": 3}], None])
        with patch.dict(replay_ios.CLIENT, request=request):
            replay_ios.publish_pause(None, "/study", {}, "p")
        self.assertEqual(request.call_args_list[0].args[1], "/study/participants")
        request.assert_called_with(None, "/study/participant/p/status?participationStatus=PAUSED",
                                   "PATCH", None, {"If-Match": '"3"'}, expected=(204,))

    def test_export_uses_capture_floor_and_exact_levels(self):
        queued, records = [], []
        for index, level in enumerate((0.7900000214576721, 0, None)):
            sent: dict[str, str | float] = {"recordId": str(index), "recordedAt": "2026-01-01T00:00:00.123Z"}
            if level is not None:
                sent["level"] = level
            queued.append({"recordId": str(index), "json": json.dumps(sent),
                           "captureSeconds": "1767225600", "captureNanos": "123456900"})
            records.append({"study_id": "s", "participant_id": "p", "random_device_id": "d", "record_id": str(index),
                            "recorded_at": "2025-12-31T19:00:00.123456-05:00", "timezone": "UTC", "level": level,
                            "state": "unknown", "low_power_mode": None, "observed_by": None, "producer_version": None,
                            "uploaded_at": "2026-01-01T00:00:01Z"})
        receipt = Mock()
        receipt.read_text.return_value = json.dumps({
            "studyId": "s", "participantId": "p", "pendingAcks": 0, "deviceId": "d", "build": "research",
            "plan": {"accepted": [], "declined": [], "unavailable": []}, "pausedResearchIds": [],
            "queued": {"ios_battery": queued}})
        ack = {"participantId": "p", "platform": "ios", "build": "research", "sourceRandomDeviceId": "d",
               "acknowledgedSources": [], "declinedSources": [], "unavailableSources": []}

        def request(browser, url, headers):
            if url.endswith("/acknowledgments"):
                return [ack]
            if url.endswith("/devices"):
                return {"p": [{"randomDeviceId": "d"}]}
            return records if "dataType=IosBattery&" in url else []

        battery = {"ios_battery": replay_ios.EXPORTS["ios_battery"]}
        with patch.dict(replay_ios.CLIENT, request=request), patch.object(replay_ios, "EXPORTS", battery):
            def verify():
                replay_ios.verify_exports(None, "/study", {}, "wire", "s", "p", receipt)

            verify()
            for index, key, wrong in [(0, "recorded_at", "2026-01-01T00:00:00.123457Z"),
                                      (0, "recorded_at", "2026-01-01T00:00:00.123Z"),
                                      (0, "level", 0.79), (1, "level", None), (2, "level", 0)]:
                with (self.subTest(index=index, wrong=wrong), patch.dict(records[index], {key: wrong}),
                      self.assertRaises(AssertionError)):
                    verify()

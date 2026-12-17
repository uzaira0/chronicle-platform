import json
import unittest
from unittest.mock import Mock, patch

import replay_ios


class BatteryReplayTest(unittest.TestCase):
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
            sent = {"recordId": str(index), "recordedAt": "2026-01-01T00:00:00.123Z"}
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

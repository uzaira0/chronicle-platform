# Chronicle storage delivery contracts

Run `python3 scripts/generate-chronicle-contracts.py --serve` and open the printed address for current dependencies.
These are declared routes and fixtures. See the [acceptance inventory](../handoff/storage-acceptance.tsv) for separate checks.


## Delivery paths

For physical columns, see the [decision inventory](../../chronicle-server/src/test/docker/storage/proposed-columns.tsv) and [PostgreSQL checks](../../chronicle-server/src/test/docker/storage/compare-columns.sql).

45 source definitions · 31 family codes · 31 families with registered fixtures.
A shared table can have multiple contributing sources. Enrollment has its own device record. The sensor receipt path below is the JSON route.

| Code and family | Collection sources | API operation | Server owner | Table | Export | Fixtures |
|---|---|---|---|---|---|---|
| 1 android-sensor-data | android_sensor_accelerometer, android_sensor_gravity, android_sensor_gyroscope, android_sensor_light, android_sensor_linear_acceleration, android_sensor_magnetometer, android_sensor_proximity, android_sensor_rotation_vector, android_sensor_screen_orientation, android_sensor_significant_motion, android_sensor_step_counter, android_sensor_tilt_detector | uploadAndroidSensorDataReceiptV4 | [AndroidSensorDataUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/AndroidSensorDataUploadService.kt) | android_sensor_data | AndroidSensor | 3 |
| 2 screen-time-usage | ios_screen_time | uploadScreenTimeDataV4 | [ScreenTimeUsageUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/ScreenTimeUsageUploadService.kt) | ios_screen_time_usage | IosScreenTime | 1 |
| 3 screen-time-usage-v2 | ios_screen_time | uploadScreenTimeDataV4 | [ScreenTimeUsageUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/ScreenTimeUsageUploadService.kt) | ios_screen_time_usage | IosScreenTime | 4 |
| 4 device-settings | android_device_settings | uploadDeviceSettings | [DeviceSettingsUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/DeviceSettingsUploadService.kt) | device_settings | AndroidSettingsHistory | 2 |
| 5 battery-telemetry | android_battery | uploadBatteryTelemetryV4 | [BatteryTelemetryUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/BatteryTelemetryUploadService.kt) | battery_telemetry | AndroidBattery | 2 |
| 6 interaction-events | android_accessibility_interaction | uploadInteractionEvents | [InteractionEventsUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/InteractionEventsUploadService.kt) | interaction_events | AndroidAccessibilityInteraction | 2 |
| 7 app-audio-activity | android_audio_activity | uploadAudioActivityEvents | [AppAudioActivityUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/AppAudioActivityUploadService.kt) | app_audio_activity | AndroidAudioActivity | 2 |
| 8 app-audio-content | android_audio_content | uploadAudioContentEvents | [AppAudioContentUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/AppAudioContentUploadService.kt) | app_audio_content | AndroidAudioContent | 1 |
| 9 notification-activity | android_notification_activity | uploadNotificationActivityEvents | [NotificationActivityUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/NotificationActivityUploadService.kt) | notification_activity | AndroidNotificationActivity | 1 |
| 10 sleep-events | android_sleep_segments | uploadSleepEvents | [SleepEventsUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/SleepEventsUploadService.kt) | sleep_events | AndroidSleepSegments | 2 |
| 11 activity-recognition | android_activity_recognition | uploadActivityRecognitionEvents | [ActivityRecognitionEventsUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/ActivityRecognitionEventsUploadService.kt) | activity_recognition_events | AndroidActivityRecognition | 1 |
| 12 health-metrics | android_health_connect | uploadHealthMetrics | [HealthMetricsUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/HealthMetricsUploadService.kt) | health_metrics | AndroidHealthConnect | 2 |
| 13 connectivity-state | android_connectivity | uploadConnectivityStateEvents | [ConnectivityStateEventsUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/ConnectivityStateEventsUploadService.kt) | connectivity_state_events | AndroidConnectionStatus | 1 |
| 14 app-network-usage | android_app_network_usage | uploadAppNetworkUsage | [AppNetworkUsageUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/AppNetworkUsageUploadService.kt) | app_network_usage | AndroidAppNetworkUsage | 2 |
| 15 ios-device | Device enrollment | Enrollment | [EnrollmentService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/enrollment/EnrollmentService.kt) | DEVICES | — | 2 |
| 16 ios-screen-state | ios_screen_state | uploadIosScreenStateV4 | [IosScreenStateUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/IosSourceUploadService.kt) | ios_screen_state_events | IosScreenState | 2 |
| 17 ios-motion-activity | ios_motion_activity | uploadIosMotionActivityV4 | [IosMotionActivityUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/IosSourceUploadService.kt) | ios_motion_activity | IosMotionActivity | 2 |
| 18 ios-pedometer | ios_pedometer | uploadIosPedometerV4 | [IosPedometerUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/IosSourceUploadService.kt) | ios_pedometer | IosPedometer | 2 |
| 19 ios-battery | ios_battery | uploadIosBatteryV4 | [IosBatteryUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/IosSourceUploadService.kt) | ios_battery | IosBattery | 2 |
| 20 ios-network-path | ios_network_path | uploadIosNetworkPathV4 | [IosNetworkPathUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/IosSourceUploadService.kt) | ios_network_path_events | IosNetworkPath | 2 |
| 21 ios-sound-classification | ios_sound_classification | uploadIosSoundClassificationV4 | [IosSoundClassificationUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/IosSourceUploadService.kt) | ios_sound_classification | IosSoundClassification | 2 |
| 22 ios-user-identification | ios_user_identification | uploadIosUserIdentificationV4 | [IosUserIdentificationUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/IosSourceUploadService.kt) | ios_user_identification | IosSharedDeviceUse | 2 |
| 23 android-usage-events | android_usage_events | uploadAndroidUsageEventDataV4 | [AppDataUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/AppDataUploadService.kt) | chronicle_usage_events | AndroidAppUsage | 2 |
| 24 android-upload-diagnostics | android_upload_diagnostics | uploadAndroidUploadDiagnostics | [UploadDiagnosticsUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/UploadDiagnosticsUploadService.kt) | upload_diagnostics | AndroidChronicleDiagnostics | 2 |
| 25 android-sensor-availability | android_sensor_availability | reportAndroidSensorAvailability | [AndroidSensorAvailabilityRepository](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/storage/AndroidSensorAvailabilityRepository.kt) | android_device_sensor_availability | — | 2 |
| 26 ios-upload-diagnostics | ios_chronicle_diagnostics | uploadIosUploadDiagnostics | [UploadDiagnosticsUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/UploadDiagnosticsUploadService.kt) | ios_upload_diagnostics | IosChronicleDiagnostics | 7 |
| 27 android-release-diagnostics | android_upload_diagnostics | uploadAndroidReleaseDiagnostics | [UploadDiagnosticsUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/UploadDiagnosticsUploadService.kt) | release_spans | — | 2 |
| 28 android-system-events | android_device_lifecycle | uploadAndroidSystemEvents | [AndroidSystemEventsUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/AndroidSeparatedTypeUploads.kt) | android_system_events | AndroidSystemEvents | 2 |
| 29 android-in-app-sections | android_usage_events_activity_class | uploadAndroidInAppSections | [AndroidInAppSectionsUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/AndroidSeparatedTypeUploads.kt) | android_in_app_sections | AndroidInAppSections | 2 |
| 30 android-shared-device-use | android_user_identification | uploadAndroidSharedDeviceUse | [AndroidSharedDeviceUseUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/AndroidSeparatedTypeUploads.kt) | android_shared_device_use | AndroidSharedDeviceUse | 2 |
| 31 android-notifications | android_notifications | uploadAndroidNotifications | [AndroidNotificationsUploadService](../../chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/AndroidSeparatedTypeUploads.kt) | android_notifications | AndroidNotifications | 2 |

## Sources without an upload route

- android_questionnaire (active)
- android_app_inventory (inactive)
- android_accessibility_content (inactive)
- android_location (inactive)
- android_call_log (inactive)
- android_sms_log (inactive)
- ios_healthkit (inactive)

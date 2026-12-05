# Per-platform collection sources and the iOS research build (design, 3 Dec 2026)

The user, 3 Dec 2026: "allow specification specifically separate for ios and android for what data to collect that maps
onto the apis and schemas exactly and in a way that doesnt cause any confusion or mixups"; "we need to allow the web
dashboard and server to support those again"; the full iOS version is "a separate version with clean UI unlike the old
version which was also messy"; screen on/off and lock/unlock on iOS "we need this as they [Avicenna] implemented it".
Standing rulings: no backward compatibility for old clients or old on-device formats ("you dont need to waste time on
backwards ocmpatibility . just ensure future compability", 2 Dec), but our own DB migrations are required; no data
before consent; recorded device timestamps and zones are uploaded as captured.

The contract (sections 2 to 5) is implemented on the `feat/per-platform-sources-20261203` branches of the root,
chronicle-models and chronicle-api. Section 6 is for the server, web, Android and iOS lanes, which build on those
branches. Section 8 lists every file the contract lives in, section 9 the old→new mapping the server migration uses,
and section 10 the decisions this document did not settle before implementation.

## 1. What was wrong (survey of c33ed128, 3 Dec)

- One platform-neutral `CollectionModuleId` list served both platforms. `usage_events` was UsageStatsManager on Android
  and DeviceActivity Screen Time on iOS; `sensor_step_counter`, `activity_recognition`, `health_connect`,
  `connectivity_state`, `battery_telemetry` meant different APIs per platform in the pre-strip iOS app.
- The setting class was `AndroidDataCollectionSetting` but both platforms read it.
- `connectivity_state_events` and `health_metrics` hold iOS and Android rows with no platform column.
- `/ios/battery` stored rows with no consent check; `/ios/connectivity-state` and `/ios/health-connect` reused Android
  request models.
- `CollectionModuleId.kt`, `CollectionPrivacyClass.kt`, `ParticipantDataType.kt`, the OpenAPI enum, the web
  presentation table, Android's per-flavour `approved-module-registry.json` and iOS's `IOSCollectionModuleId` were
  hand-copied lists; generated contracts at c33ed128 were already stale.

## 2. The rule

Every collection source is exactly one platform API on exactly one platform, and maps to exactly one upload endpoint,
one request schema, one table, and one export type that no other source or platform uses. Its id starts with the
platform and names the API. A study's data-collection setting has an `android` section and an `ios` section; each
section accepts only its own platform's ids. Nothing is shared across platforms except the consent machinery.

Android sources that ride one existing upload (the four usage-event sources on `POST .../android`, the twelve sensor
sources on `POST .../android/sensors/receipt`) keep that one endpoint and table and name their part of it in the
ontology's `rows` annotation; each still has its own export type. Nothing is shared across platforms.

## 3. One source of truth

`ontology/chronicle.linkml.yaml` defines `AndroidCollectionSource` and `IosCollectionSource`, replacing
`CollectionModuleId`. Each value carries: `api` (exact framework class/method), `uploadPath`, `requestSchema`,
`table`, `exportType`, `rows` (for a shared Android upload), `privacyClass`, `consentGated`, `defaultEnabled`,
`intervalGated`, `active`, `deviceDependent` (hardware or an OS service the phone may lack), `permission` (what the
participant grants), `options` (the per-source settings it accepts, from `CollectionSourceOption`), and for Android
`flavours` (amazon, open, research; Play ships open) with the per-flavour registry entry, for iOS `builds` (app_store,
research). `CollectionPlatform`, `AndroidFlavour`, `IosBuild`, `CollectionSourceOption`, `HealthConnectRecordType`
and `IosHealthKitQuantityType` are ontology enums too, and the per-source policy defaults are ontology constants
(`COLLECTION_DEFAULT_*`).

`scripts/generate-chronicle-contracts.py` emits every list that was hand-copied: the Kotlin enums in
chronicle-models, the OpenAPI enum checks, web TS, the Android flavour registries, CUE, Markdown, the domain-contract
JSON and the raw-id ast-grep rule. `validate_collection_sources` checks every rule of section 2 against the ontology
and `chronicle-api/chronicle.yaml` (one POST per upload path taking the named request schema, no device upload path
without an owning source, nothing shared across platforms, reserved sources collect nothing, options belong to the
source's platform, privacy-sensitive sources never on by default, OpenAPI enums equal the ontology in order, the
per-source setting schemas list exactly the platform's options). `--check` fails on any drift.
`ParticipantDataType` is per source (`AndroidUsageEvents`, `IosScreenState`, ...) plus `AppUsageSurvey`.

## 4. Sources

### iOS (`ios_*`)

| id | API | builds | rows (fields beyond recordId, recordedAt, zone, producerVersion) | table |
|---|---|---|---|---|
| `ios_screen_time` | `DeviceActivityData.activityData` (FamilyControls, app-and-website-usage) | app_store, research | existing schema-2 rows (`ScreenTimeUsageEnvelope`) | `ios_screen_time_usage` (exists) |
| `ios_screen_state` | Darwin notifications `com.apple.springboard.lockstate`, `com.apple.iokit.hid.displayStatus` (`notify_register_dispatch` + `notify_get_state`), cross-checked with `UIApplication.protectedDataWillBecomeUnavailable/DidBecomeAvailable`; app kept running by `CLLocationManager` background updates | research | `kind` (display, lock, monitoring), `state` (on/off, locked/unlocked, started/stopped), `observedBy` (notification, launch_snapshot; absent on monitoring rows) | `ios_screen_state_events` |
| `ios_motion_activity` | `CMMotionActivityManager.queryActivityStarting` (7-day history) | research | `startDate`, `confidence`, booleans stationary/walking/running/automotive/cycling/unknown | `ios_motion_activity` |
| `ios_pedometer` | `CMPedometer.queryPedometerData(from:to:)` per bin | research | `binStart`, `binEnd`, `steps`, `distanceMeters`, `floorsAscended`, `floorsDescended`, `averageActivePace` (null when iOS gives none) | `ios_pedometer` |
| `ios_battery` | `UIDevice.batteryLevel/batteryState`, `ProcessInfo.isLowPowerModeEnabled` + their change notifications | research | `level` (null when unknown), `state`, `lowPowerMode`, `observedBy` | `ios_battery` (iOS rows leave `battery_telemetry`) |
| `ios_network_path` | `NWPathMonitor` | research | `status`, `interfaces` (wifi, cellular, wiredEthernet, loopback, other), `isExpensive`, `isConstrained` | `ios_network_path_events` |
| `ios_sound_classification` | `SNClassifySoundRequest(classifierIdentifier: .version1)` on duty-cycled microphone windows; no audio kept | research | `windowStart`, `windowSeconds`, labels with confidence | `ios_sound_classification` |
| `ios_user_identification` | in-app prompt; triggers: DeviceActivityMonitor `eventDidReachThreshold`, Shortcuts action, participant | research | `promptedAt`, `answeredAt`, `answer` (participant, someone_else, no_answer), `trigger`, `thresholdMinutes` | `ios_user_identification` |
| `ios_healthkit` (inactive: the user, 3 Dec, "it can come out of the research build FOR NOW") | `HKSampleQuery`/`HKAnchoredObjectQuery` for the quantity types the study lists | none for now (would need the HealthKit capability on the App ID) | `typeIdentifier`, `startDate`, `endDate`, `value`, `unit`, `sourceBundleId` | `ios_healthkit_samples` (planned) |

`ios_healthkit` stays in the ontology as a reserved source (`active: false`, no upload path, table or export type, no
build), so the dashboard does not offer it and no lane implements an upload for it. Its planned record
(`IosHealthKitSample` in chronicle-models and chronicle.yaml) and its option `healthKitQuantityTypes` are kept, so it
can be turned on later by setting `active`, `builds`, `uploadPath`, `requestSchema`, `table` and `exportType` in the
ontology without redesign.

Screen-state keep-alive (the user, 3 Dec: background location is allowed "as long as we throw it away immediately"):
`ios_screen_state` accepts the option `keepRunningWithLocation`, default true. Every position is discarded in the
location callback and never stored, queued, logged or uploaded; a study may turn it off and accept gaps. The iOS
research build asks for "Always" location only while `ios_screen_state` is enabled with `keepRunningWithLocation` on,
says so in the permission text (the ontology's `permission` annotation), and discards every position (no location
source exists). The App Store build carries only `ios_screen_time` plus the Shortcuts action on purpose. The user,
3 Dec: the reason is "to raise the chances of the app gettting accepted initially, to test if the screen time stuff
even works in the official build for US devices". A source is added to `app_store` in the ontology's `builds` only
when the user decides so after that build is accepted.

iOS defaults: only `ios_screen_time` is on by default. Every other iOS source, `ios_battery` included, is off until a
study turns it on: a study left at its defaults must ask the App Store build for nothing it lacks, or that build tells
every participant the study also asks for data only the research version collects (decided 3 Dec 2026). The
contract generator refuses an iOS source that is on by default without `app_store` in its `builds`. Policy defaults: pedometer bin 900 s; sound window 15 s every 300 s; user
identification threshold 30 min; `keepRunningWithLocation` true.

### Android (`android_*`)

Each module is renamed to the API it uses (section 9); tables used only by Android keep their names; shared tables
lose their iOS rows. Active Android sources: 30 of 35. The five reserved ids (`android_app_inventory`,
`android_accessibility_content`, `android_location`, `android_call_log`, `android_sms_log`) have a platform API but
collect nothing. `time_use_diary` and `gaze_tracking` are dropped: neither is a platform API (the time-use diary is a
study feature with its own setting). `communication_log` is split into `android_call_log` (`CallLog.Calls`) and
`android_sms_log` (`Telephony.Sms`), two APIs with two permissions.

## 5. Setting, consent, server

- Setting (`StudySettingType.DataCollection`): `{"@class": "com.openlattice.chronicle.collection.CollectionSettings",
  "version": 3, "settingsVersion": N, "android": {"sources": {id: {...}}}, "ios": {"sources": {id: {...}}}}`.
  A source setting has `enabled`, `required`, `consentEpoch` and only the fields its ontology `options` name
  (`AndroidSourceSetting`: `collectionCadence`, `sensorPolicy`, `interactionPolicy`, `healthConnectRecordTypes`;
  `IosSourceSetting`: `pedometerPolicy`, `soundClassificationPolicy`, `userIdentificationPolicy`,
  `healthKitQuantityTypes`, `keepRunningWithLocation`). A source missing from its section takes its ontology
  default. `sensorPolicy` is a plain nested `AndroidSensorSetting` with no `@class`.
- Writes: `CollectionSettings.writeErrors()` / `requireWritable()` reject an id of the other platform, an unknown id,
  a reserved source turned on, and a field the source does not accept, each error naming the id and the section
  (for example "android section does not accept ios_battery: it is an ios source").
- Reads by devices: `GET /chronicle/v3/study/{studyId}/settings/collection/android` and `.../ios` return that
  platform's projection (`AndroidCollectionSettings` / `IosCollectionSettings`: `platform`, `version`,
  `settingsVersion`, `sources` with every active source's effective setting). Device readers ignore unknown ids and
  fields. The enrollment preview takes `?platform=android|ios` and its manifest (schema version 2) carries only that
  platform's projection. `GET .../settings/type/{settingType}` is researcher-only. The old shared projection and
  `AndroidDataCollectionSetting` are removed.
- Devices report their build on every acknowledgment: `AndroidCollectionAcknowledgment.flavour`
  (`POST .../android/collection-ack`) and `IosCollectionAcknowledgment.build` (`POST .../ios/collection-ack`), with
  `acknowledgedSources`, `declinedSources` and `unavailableSources`. Accepted and declined sources must be collected
  by the build; a source may be reported unavailable only when the build lacks it or it is device-dependent
  (`DeviceCollectionCapability`). At enrollment every required source must be accepted; reporting one unavailable
  prevents enrollment, whether the build or the device lacks it. Optional sources may be unavailable. After enrollment,
  a `SETTINGS_CHANGE` acknowledgment may still report a required source unavailable and collection continues without it.
  The stored `CollectionAcknowledgmentEntry` carries `platform` and `build`.
- Acknowledgments, consent epochs, required/halt rules work per source id (`CollectionConsentPolicy.kt`):
  `collectionIsHalted`, `standingRequiredDeclines` and `participantConsentState` take the participant's platforms,
  so an iOS required source does not halt an Android-only participant. With the data-collection feature off, only
  the operational-diagnostics sources (`android_upload_diagnostics`) stay on. Every upload endpoint checks consent
  for its one source (battery included).
- iOS uploads: one `POST /chronicle/v4/study/{studyId}/participant/{participantId}/ios/<source>` per active source
  but Screen Time (`screen-state`, `motion-activity`, `pedometer`, `battery`, `network-path`,
  `sound-classification`, `user-identification`), each taking an array of its one record class (at most 50,000)
  with the collection version and decision headers, answering `UploadReceipt`. Records carry `recordedAt` with the
  device's UTC offset and `zone` (IANA id) exactly as captured. `ios/connectivity-state`, `ios/health-connect`,
  `ios/healthkit` and the plain `android/sensors` route are removed; Android sensor samples upload only through
  `android/sensors/receipt`.
- Migration (server lane): existing study settings become `android` (renamed ids, section 9) + `ios`
  (`ios_screen_time` mirrors the old `usage_events` state, everything else off). Acknowledgment rows are rewritten
  with the new ids; the append-only settings-revision ledger keeps its historical rows and the migration records the
  old→new mapping.
- Exports, downloads, webhooks and the selfhost restore-table policy list every new table and export type.

## 6. Clients and dashboard

- Web: a Data collection page with an Android section and an iOS section. Each row shows the source name, the API in
  plain words, what one row records, the permission the participant grants, which build can collect it, and the
  required/optional/off control plus its options. EN and ES. Participant views and exports per source. The root
  guard (`tests/security/domain-contract-guardrails.sh`) expects `study-constants.ts` to expose
  `AndroidCollectionSource` and `IosCollectionSource`, a `COLLECTION_SOURCE_PRESENTATION` table whose `value`s are
  `ANDROID_COLLECTION_SOURCE.<NAME>` / `IOS_COLLECTION_SOURCE.<NAME>` covering exactly the active sources, defaults
  joined from `ANDROID_COLLECTION_SOURCE_CONTRACTS` / `IOS_COLLECTION_SOURCE_CONTRACTS`, and
  `INTERVAL_CONFIGURABLE_SOURCES = new Set(INTERVAL_GATED_ANDROID_COLLECTION_SOURCES)`.
- Android: reads only its section (`.../settings/collection/android`), renames ids, migrates its Room data, flavour
  registries come from the generator, reports its flavour on every acknowledgment. The guard expects
  `ExpansionPullSchedule.INTERVAL_GATED_SOURCES = AndroidCollectionSource.entries.filter { it.intervalGated }`.
- iOS: two builds from one project and one bundle id: `app_store` (Screen Time + Shortcuts action) and `research`
  (all active iOS sources, TestFlight). Clean UI built from the existing component kit, not the pre-strip screens.
  Reads `.../settings/collection/ios`, reports its build on every acknowledgment.

## 7. Release coupling

Old apps stop collecting against a server with the new setting (no backward compatibility). The server and the
Android versionCode ship together, and existing studies' settings are migrated by the server migration. The iOS
builds ship with the same server release; a device that has not updated keeps its data queued until it does.

## 8. Where the contract lives

| What | File |
|---|---|
| Sources, options, builds, defaults, export types | `ontology/chronicle.linkml.yaml` |
| Generator and source-contract validation | `scripts/generate-chronicle-contracts.py` (`collection_sources`, `validate_collection_sources`, `collection_source_outputs`) |
| Generated Kotlin enums | `chronicle-models/src/main/kotlin/com/openlattice/chronicle/collection/{AndroidCollectionSource,IosCollectionSource,CollectionPlatform,AndroidFlavour,IosBuild,CollectionSourceOption,HealthConnectRecordType,IosHealthKitQuantityType}.kt`, `.../study/ParticipantDataType.kt`, `.../generated/CollectionDefaultValues.kt` |
| Source interface | `chronicle-models/.../collection/CollectionSource.kt` |
| Setting, sections, projections, write errors | `chronicle-models/.../collection/CollectionSettings.kt`, `SourceSettings.kt` |
| Consent and halt | `chronicle-models/.../collection/CollectionConsentPolicy.kt` |
| Acknowledgments and builds | `chronicle-models/.../collection/CollectionAcknowledgment.kt`, `CollectionAcknowledgmentEntry.kt`, `DeviceCollectionCapability.kt` |
| iOS request records | `chronicle-models/.../collection/IosSourceRecords.kt`; fixtures `chronicle-models/fixtures/payloads/ios-*/` |
| API | `chronicle-api/chronicle.yaml`, `chronicle-api/src/main/kotlin/com/openlattice/chronicle/study/StudyApi.kt`, `EnrollmentManifest.kt` |
| Generated consumers | `chronicle-web/src/modern/generated/chronicle-contracts.ts`, `chronicle-web/src/modern/types/chronicle-api.generated.ts`, `chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/UploadType.kt`, `chronicle-server/src/test/resources/openapi-schemas.json`, `chronicle/app/src/{amazon,open}/assets/approved-module-registry.json`, `deploy/cue/chronicle_contracts.gen.cue`, `docs/generated/chronicle-contracts.md`, `generated/domain-contracts/chronicle-domain-contracts.json`, `tests/security/ast-grep/collection-source-id-no-raw-string.yml` |
| Drift checks | `tests/security/schema-guardrails.sh`, `contract-drift-diff.py`, `domain-contract-guardrails.sh`, `play-store-module-registry-check.py`, `endpoint-consumer-coverage.py`, `test_contract_generator.py`, `collection-guardrail-fixtures.sh` |

## 9. Old → new ids (for the server migration)

Collection module ids (`CollectionModuleId` at c33ed128) to source ids:

| old module id | new source id | note |
|---|---|---|
| `usage_events` | `android_usage_events` | Android rows; on iOS the same old id meant Screen Time, so an iOS study's state goes to `ios_screen_time` |
| `in_app_activity_class` | `android_usage_events_activity_class` | |
| `device_lifecycle` | `android_device_lifecycle` | |
| `user_identification` | `android_user_identification` | |
| `upload_telemetry` | `android_upload_diagnostics` | |
| `sensor_availability` | `android_sensor_availability` | |
| `questionnaire` | `android_questionnaire` | |
| `battery_telemetry` | `android_battery` | iOS rows in `battery_telemetry` move to `ios_battery` |
| `sensor_accelerometer` | `android_sensor_accelerometer` | |
| `sensor_gyroscope` | `android_sensor_gyroscope` | |
| `sensor_magnetometer` | `android_sensor_magnetometer` | |
| `sensor_gravity` | `android_sensor_gravity` | |
| `sensor_linear_acceleration` | `android_sensor_linear_acceleration` | |
| `sensor_rotation_vector` | `android_sensor_rotation_vector` | |
| `sensor_step_counter` | `android_sensor_step_counter` | |
| `sensor_light` | `android_sensor_light` | |
| `sensor_proximity` | `android_sensor_proximity` | |
| `sensor_significant_motion` | `android_sensor_significant_motion` | |
| `sensor_tilt_detector` | `android_sensor_tilt_detector` | |
| `sensor_screen_orientation` | `android_sensor_screen_orientation` | |
| `interaction_events` | `android_accessibility_interaction` | |
| `audio_activity` | `android_audio_activity` | |
| `audio_content` | `android_audio_content` | |
| `notification_activity` | `android_notification_activity` | |
| `sleep` | `android_sleep_segments` | |
| `activity_recognition` | `android_activity_recognition` | |
| `health_connect` | `android_health_connect` | iOS rows in `health_metrics`: see the migration bullet in section 5 |
| `connectivity_state` | `android_connectivity` | iOS rows in `connectivity_state_events`: see the migration bullet in section 5 |
| `app_network_usage` | `android_app_network_usage` | |
| `device_settings` | `android_device_settings` | |
| `app_inventory` (reserved) | `android_app_inventory` (reserved) | |
| `interaction_content` (reserved) | `android_accessibility_content` (reserved) | |
| `location` (reserved) | `android_location` (reserved) | |
| `communication_log` (reserved) | `android_call_log`, `android_sms_log` (reserved) | split: two APIs, two permissions |
| `time_use_diary` (reserved) | none | dropped: a study feature, not a platform API |
| `gaze_tracking` (reserved) | none | dropped: no platform API |

Export types (`ParticipantDataType` at c33ed128) to new export types:

| old | new |
|---|---|
| `UsageEvents` | split by row: `AndroidUsageEvents`, `AndroidUsageEventsActivityClass` (the activity_class column), `AndroidDeviceLifecycle` (device-lifecycle rows), `AndroidUserIdentification` (the username column) |
| `IOSScreenTime` | `IosScreenTime` |
| `AndroidSensor` | one per sensor: `AndroidSensorAccelerometer` ... `AndroidSensorScreenOrientation` |
| `SensorAvailability` | `AndroidSensorAvailability` |
| `BatteryTelemetry` | `AndroidBattery` (iOS rows: `IosBattery`) |
| `InteractionEvents` | `AndroidAccessibilityInteraction` |
| `AudioActivity` | `AndroidAudioActivity` |
| `AudioContent` | `AndroidAudioContent` |
| `NotificationActivity` | `AndroidNotificationActivity` |
| `SleepEvents` | `AndroidSleepSegments` |
| `ActivityRecognition` | `AndroidActivityRecognition` |
| `HealthMetrics` | `AndroidHealthConnect` |
| `ConnectivityState` | `AndroidConnectivity` |
| `AppNetworkUsage` | `AndroidAppNetworkUsage` |
| `DeviceSettings` | `AndroidDeviceSettings` |
| `UploadDiagnostics` | `AndroidUploadDiagnostics` |
| `AppUsageSurvey` | `AppUsageSurvey` |

New iOS export types with no old counterpart: `IosScreenState`, `IosMotionActivity`, `IosPedometer`,
`IosNetworkPath`, `IosSoundClassification`, `IosUserIdentification`.

Setting and wire renames: `AndroidDataCollectionSetting` (version 2, `modules`) → `CollectionSettings` (version 3,
`android.sources` / `ios.sources`); `CollectionModuleSetting` → `AndroidSourceSetting` / `IosSourceSetting`;
`CollectionAcknowledgment.acknowledgedModules` / `declinedModules` / `unavailableModules` →
`acknowledgedSources` / `declinedSources` / `unavailableSources` plus `flavour` or `build`;
`ParticipantConsentState.declinedRequiredModules` / `modulesAwaitingDecision` → `declinedRequiredSources` /
`sourcesAwaitingDecision`; `CollectionAcknowledgmentEntry.currentConsentedModules` → `currentConsentedSources`.
Operation renames: `uploadIosBatteryTelemetry` → `uploadIosBatteryV4` (new record `IosBatteryEvent`);
`reportCollectionAcknowledgmentV4` on the iOS path → `reportCollectionAcknowledgmentIosV4`;
`uploadAndroidSensorDataV4`, `uploadIosConnectivityStateEvents`, `uploadIosHealthMetrics` are removed.

## 10. Decisions this design did not settle before implementation

- Android flavours are `amazon`, `open`, `research` (the build's own flavour names); Play ships `open`. The earlier
  draft said play/open/research.
- `deviceDependent` was added: a research device may lack a sensor or Google Play services, so a source the build
  collects may still be reported unavailable only when it is device-dependent. If required, it prevents enrollment
  on that device; if optional, collection continues without it.
- The build travels on the acknowledgment (`flavour` / `build`), not on `SourceDevice`: stored device JSON has no
  build, a reinstall can change the build, and the acknowledgment is where availability is reported and validated.
- The enrollment preview takes a required `platform` query parameter, and the manifest's schema version is 2.
- `IosObservation` (notification, launch_snapshot) is shared by the screen-state and battery records.
- Policy defaults are ontology constants, and `HealthConnectRecordType` moved into the ontology.
- The usage export is split into four export types (one per usage-event source), and the sensor export into one per
  sensor, because each source has its own export type.
- `CollectionSettings.version` must be 3; no reader accepts version 2.
- Consent and halt functions take the participant's platforms; the data-collection feature switch keeps only the
  `OPERATIONAL_DIAGNOSTICS` sources on.
- `AndroidSensorSetting` is no longer a `StudySetting` subtype: no `StudySettingType` key can hold it alone, and as a
  subtype Jackson required an `@class` inside `sensorPolicy` that the spec does not carry.
- The plain `POST .../android/sensors` route is removed (no Android build uses it); the selfhost mobile canary, the
  release smoke, the load tests and the upload security test now use `android/sensors/receipt` and its
  `UploadReceipt`.
- The iOS fixture families name `Ios*UploadService` backend handlers and the API-only list names
  `StudyV4Controller.uploadIos*V4`, `StudyV4Controller.reportCollectionAcknowledgmentIosV4` and
  `StudyController.get{Android,Ios}CollectionSettings` for the server lane to implement under those names.

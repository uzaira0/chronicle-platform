# Pilot exports

The seven pilot modules use four export datasets. `AndroidUsageEvents` carries app usage,
activity classes, device lifecycle events and user-identification labels together.
`AndroidBattery`, `AndroidSensorAvailability` and `AndroidUploadDiagnostics` carry the other three modules.
A fifth dataset, `AppUsageSurvey`, holds the daily app-usage survey answers of shared devices.
`AndroidSensor` exports Android sensor readings separately.

Participant downloads are one dataset per download, streamed straight to the browser:
CSV from the dashboard, CSV or JSON (`responseType=json`) from the API.
There are no server-side export jobs or stored export files. A download takes
explicit participant IDs (`participantId`, one or more; a request with none is refused):
select them on the Participants page. Select all picks the participants shown; the page
shows 100 at a time, and Show more reveals the next 100 before you select all.
The date bounds are independently optional (`startDate`, `endDate`); the dashboard sends
days in the study time zone. Omitting either bound includes retained history in that
direction. Supplied bounds must define a positive range. The download does not limit
the number of rows.
JSON is an array of row objects. CSV renders absent values as blank cells; strings that
could be interpreted as spreadsheet formulas are prefixed with an apostrophe.

The default JSON projection preserves SQL `null` for nullable usage-event and app-survey text fields, including
`activity_class`, `application_label` and `username`. Missing usage/survey timestamps
are empty strings. Dedicated collection datasets (including battery and sensor
availability) and upload diagnostics use empty strings for missing scalar values.
The default JSON and CSV projections render PostgreSQL arrays and JSON values as strings. An empty
sensor availability array is `{}`. Test for both `null` and `""` when treating usage text as missing.

For machine analysis, request `responseType=json&schemaVersion=2` on the same participant download.
This streams the same authorized rows with JSON numbers, booleans, arrays and objects as native values,
and explicit JSON `null` for missing values. Literal text is preserved. Existing CSV and JSON client
defaults are unchanged. The Android usage projection also reports `timezone_provenance` as
`reported_at_read` or `unknown`. Historical
time-zone fill values have unknown provenance. The per-dataset fields and range keys are declared
in the [Chronicle research export contract](../ontology/chronicle.linkml.yaml).

For **questionnaire responses**, add `schemaVersion=2` to the query or form at
`/chronicle/v3/survey/{studyId}/questionnaire/{questionnaireId}/data`.
Select `type=csv`, `type=json` or `type=yaml`. Group rows by `submission_id`
even when two submissions have the same completion time. JSON and YAML return
`response` as a list or null. In CSV, read the cell with a CSV parser first,
then decode its contents as JSON. The value `null` means no stored list,
`[]` means an empty list and `[null]` means one missing entry. Exports preserve
the order and duplicates stored in the database. The submission API accepts
a set, so repeated choices may already have been combined before storage.
Omitting the version keeps the original
four columns and PostgreSQL array text.

`AppUsageSurvey` has one row per answered survey day, app and block. A survey day is a
calendar day in the study time zone; the daily survey has one block, the whole day (the
hourly survey has one per hour). A day the participant confirmed with nothing to review is
one row at the start of the day with an empty `app_package_name`, no `application_label`
and `users` `{}`. "I don't know" is stored in `users` like the other answers.

The download type sets the column contract. App usage, device lifecycle and
optional identity fields share `AndroidUsageEvents` so the preprocessing app can
reconstruct sessions. `AndroidSensor` contains all Android sensor types and can be
filtered with `sensorTypes`. Collection settings control new collection.
Authorized exports can still return retained rows after a source is disabled.

Android usage is acknowledged when it reaches the durable upload buffer. The
buffer drains to event storage separately, so an acknowledged event may not
appear in an immediate download. `event_timestamp` records occurrence and
`uploaded_at` records receipt. Legacy rows with no zone can use a nearby event,
the study zone, or UTC. Modern rows retain their reported zone or its absence.
Chronicle stores one usage row per participant, enrolled device (`random_device_id`)
and phone receipt (`client_event_id`). Rows that look identical but differ in either
value are separate occurrences; split a participant's rows into device timelines by
`random_device_id`. `uncertain_reread` is `true` on modern rows whose overlap with
previously collected history the phone could not resolve, `false` when it could, and
empty (JSON `null`) on rows from Android builds before usage identity version 2.
`random_device_id` is empty (JSON `null`) only on rows stored before the server
recorded the uploading device; an older build's row stored after that has a
device and an empty `uncertain_reread`. With exact-row deduplication on (its default), the preprocessing app
treats (`study_id`, `participant_id`, `random_device_id`, `client_event_id`) as one
occurrence: copies merge only when the captured event also agrees (event time,
interaction type, package, label, username and activity class); copies that disagree
are all kept and reported as receipt conflicts. A receipt with any `false` copy is
always kept. A receipt whose copies are all `true` joins an identical row from the
same study, participant and device whose flag is `false` or empty, and is otherwise
kept and counted. A row with no device or no receipt merges with another only when
study, participant, device (empty when there is none), event time, interaction type and
package all match; the row kept is the first by receipt and then by its exported cells.
A stored row without a device and the phone's later re-read of it with one are both
kept, and one download can hold both. A row without a device belongs to its
participant's phone when the participant has exactly one device in that study;
otherwise it stays on a timeline of its own and is counted. The app keeps captured
times: every printed time carries the fraction of a second the phone captured, events
of one phone at the same instant are ordered (an app opening, then other events, then
stops, then by receipt) without changing their timestamps, and app episodes, screen
sessions, gaps and usage sessions are each one phone's. Android can rebase timestamps when
the device clock changes and can lose events around shutdown before persisting
them. [Android usage event documentation](https://developer.android.com/reference/android/app/usage/UsageEvents.Event#DEVICE_SHUTDOWN)

All datasets include `study_id` (study UUID) and `participant_id` (researcher-assigned ID).

| Dataset | Columns and values |
| --- | --- |
| AndroidUsageEvents | `app_package_name`: Android package; `application_label`: app label; `activity_class`: activity class when allowed; `interaction_type`: readable event label; `event_type`: numeric Chronicle/Android usage event code; `event_timestamp`: event time; `timezone`: captured IANA zone; `username`: selected user label on UsageStats events (`Study participant` or `Someone else`; rows from releases before 2026-10-29 say `Target child` or `Other`), empty before a selection, when identification is not consented, and on supplemental Device Lifecycle events; `uploaded_at`: server receipt time; `client_event_id`: phone-assigned retry identity; `random_device_id`: authenticated enrolled app instance, empty on rows stored before the server recorded the uploading device; `uncertain_reread`: `true`, `false` or empty in CSV and `true`, `false` or `null` in JSON, independently of `random_device_id`, as described above. |
| AppUsageSurvey | `survey_date`: the answered survey day; `app_package_name` and `application_label`: the app asked about; `event_timestamp`: start of the answered block (the start of the day for the daily survey), not a usage event time; `timezone`: study time zone of the survey day; `users`: the selected answers as a PostgreSQL array string, for example `{"Parent alone","I don't know"}`; `submission_date`: server receipt instant shared by the submitted batch, not a calendar date; `answer_lag_seconds`: seconds from the end of the survey day to `submission_date`. |
| AndroidBattery | `sample_id`: phone-assigned retry identity; `sample_timestamp`: capture time; `timezone`: phone IANA zone; `level_percent`: 0–100; `charging_state`: UNKNOWN, CHARGING, DISCHARGING, NOT_CHARGING or FULL; `plug_type`: UNPLUGGED, AC, USB, WIRELESS or DOCK; `health`: UNKNOWN, GOOD, OVERHEAT, DEAD, OVER_VOLTAGE, UNSPECIFIED_FAILURE or COLD; `temperature_deci_c`: tenths of a degree Celsius; `voltage_millivolts`: millivolts; `uploaded_at`: server receipt time; `low_power_mode`: empty for Android pilot samples; `random_device_id`: authenticated enrolled app instance; `device_type`: Android or Ios; `producer_version`: collector build recorded with the sample at capture. Historic source metadata and versions that older collectors did not record are empty, never inferred from the current app or enrollment version. |
| AndroidSensorAvailability | `random_device_id`: enrolled app instance; `available_sensors`: every modeled sensor type the device has, checked whether or not any sensor module is enabled (a modeled type missing from the list is one the device lacks); `reported_at`: latest server receipt time. The schema also has `screen_width_pixels`, `screen_height_pixels`, `screen_density_dpi` (Android's density bucket), `screen_xdpi` and `screen_ydpi` (exact physical pixels per inch along each axis, nullable reals), `display_rotation` and `interaction_pointer_capture_capability`. From Android 95 the app fills the screen fields (width, height, density, `screen_xdpi`, `screen_ydpi` and rotation), read from the default display in its current rotation when the report is sent; `interaction_pointer_capture_capability` stays empty. Reports from Android 94 and earlier leave all of them empty. Each value is stored and exported as sent. The `android_sensor_availability` module toggle decides whether the report is sent. There is one latest snapshot per participant/device, rather than one row per refresh. |
| AndroidSensor | `sample_id`: phone-assigned retry identity; `sensor_type`: sensor name; `sample_timestamp`: capture time; `timezone`: device IANA zone; `random_device_id`: enrolled app instance; `x`, `y`, `z`, `w`: axis values where the sensor defines them; `values`: complete reading as a JSON array in schema version 2 and a serialized JSON array in legacy exports; `accuracy`: Android-reported accuracy; `uploaded_at`: server receipt time. For light readings, `x` and `values[0]` both contain illuminance in lux. |
| AndroidUploadDiagnostics | `random_device_id`: enrolled app instance; `event_id`: diagnostic retry identity; `diagnostic_day`: phone-local occurrence day; `module_family`: affected collection family; `issue_code`: closed failure category; `occurrence_count`: equivalent failures at one observation time; `first_occurred_at` and `last_occurred_at`: that instant (always equal); `http_status`: response code when available; `error_type`: redacted exception class when available; `uploaded_at`: server receipt time; `capture_hold_reason`: closed reason for a reported Android capture hold when available. Credentials, URLs, exception messages and stack traces are excluded. |

### Android light readings

Since build 95, the app stores the first light reading and then stores changes at most
once per second by default. A study-specific rate overrides that cap when it differs
from the general sensor default. If changes arrive before the next storage slot, the
app holds the latest change and stores it with its own capture timestamp when the slot
opens. An unchanged reading is stored if it arrives at least 60 seconds after the last
stored reading. Builds 92–94 stored every reading Android delivered, so a 10 Hz
callback stream produced ten rows per second.

### Held Android captures

The study **Overview** shows an alert while any device has reported set-aside
rows (the quarantined issue codes, such as a sample the server refused): the
number of devices and, for each device and reason, the summed row count over
every retained day and the latest report. The counts are reported counts, like
the history below.

Open the participant's **Android diagnostics history** and filter for
`SAMPLE_QUARANTINED`. A reported hold gives an observation-time count. Earlier
servers show generic quarantine history. The participant's **Uploads → Details**
shows the current held count by reason on that device. Historic counts can include
records that subsequently uploaded or were erased. Held events carry a diagnostic
UUID, an observation time, and a count. The payload, capture UUID, and disputed
capture timestamp stay on the device.

**Upload Now** sends pending records. If a response was lost, a transport retry
uses the original event UUID. A complete receipt finalizes each discarded record
under the enrollment that submitted it. Chronicle keeps the original bytes and
available authorization evidence on that device for study review. Ask for the
participant's **Uploads → Details** counts when reviewing a server refusal.

For missing authorization, review contemporaneous evidence tied to the same
record and original enrollment. A settings version alone leaves the decision
sequence unresolved. For a disputed clock, review contemporaneous evidence that
bounds the actual capture against the study cutoff. A newly set clock supplies no
historical anchor for an unobserved interval. Leave the capture held when the
evidence is inconclusive. A new sharing decision applies through the existing
consent flow. A study-approved retrospective transfer would require separate
participant authorization and proof that the original capture was permitted.
Withdrawal, a verified capture window, and required erasure still govern the
record. An ordinary pause keeps these encrypted holds. A verified hard stop
clears the affected enrollment's held research records on the phone.

Usage, battery and sensor date ranges include their lower instant and exclude their upper
instant. Availability uses `reported_at` with the same rule. The survey selects the survey
days (`survey_date`) that start inside the range in the study's time zone, also after that
zone is corrected. Usage, battery
and survey timestamps render in each row's `timezone`; compare instants when clocks repeat at
the Santiago daylight-saving transition. Diagnostic ranges select local occurrence
days: a midnight upper bound excludes that day; a later time includes it. Diagnostic
row counts measure stored occurrences, while `occurrence_count` measures failures.

Retries preserve usage `client_event_id`, battery `sample_id` and diagnostic `event_id`.
Resending the same batch does not add duplicate rows. Usage exports read event storage;
acknowledged events appear after the upload-buffer mover stores them. Availability replaces the same
device's latest snapshot. User-identification selections are retained locally to label
subsequent UsageStats events, including available startup/shutdown events collected by App Usage.
Supplemental Device Lifecycle events always have an empty `username`, including charger events.
Selections do not create a standalone uploaded record or a separate Android export dataset.

Executable checks: `PilotE2ETest` covers public enrollment, all pilot upload
surfaces, retries, streamed CSV and JSON downloads of every dataset, date bounds across
Santiago's repeated hour, and 25 devices with 31 days of samples across a 400-day requested range at the default
15-minute collection cadence (224,000 exported rows including daily diagnostic
aggregates and latest availability snapshots). This is a synthetic volume check;
physical collection through reboot, Doze and OEM restrictions needs the Pixel drill.

## iOS Screen Time

For studies using the bare iOS app, select `IosScreenTime` (dashboard label
**Screen Time**). This is a separate dataset from the Android pilot datasets.
Uploads commit directly to `ios_screen_time_usage`; acknowledged rows are ready to
export without a buffer-drain delay. Webhook data-submission notifications use the
same `IosScreenTime` data type.

The screenshot-processing app reads screenshots and exports its own OCR results.
Its screenshot dates and numbered hour columns belong to that workflow. Native
Screen Time exports carry the observation interval and capture instant separately.
Typed JSON (schema version 2) adds `timezone_provenance`. A value of
`reported_at_read` means the phone supplied its zone when it read Screen Time.
The phone may have changed zones during or after the measured hour. Earlier
records without that evidence report `unknown`.

The export is a dictionary of app, web-domain, category and whole-phone usage, with these columns:

| Columns | Meaning |
| --- | --- |
| `study_id`, `participant_id` | Study UUID and researcher-assigned participant ID. |
| `random_device_id` | Enrolled app instance; windows from different devices stay separate. |
| `record_id` | Phone-assigned capture record UUID. |
| `row_kind` | `application` (app name or bundle ID, no web domain), `webDomain` (domain present, including an empty label from Apple; no app labels), `categoryHour` (one Apple category's hour: only `category_name`) or `deviceHour` (the whole phone's hour: no labels). The last two come from app versions that send record schema 2 to a server that stores it. |
| `captured_at` | Actual capture instant, retained without rounding. |
| `observation_start`, `observation_end` | Absolute bounds of the measured window, normally an hour. |
| `timezone` | Device IANA zone at readout. Repeated DST hours remain distinct absolute windows. |
| `app_name`, `bundle_identifier`, `web_domain`, `category_name` | Optional app label, bundle ID, web domain and category label. Newer app versions send `app_name` only when Apple gives a display name different from the bundle ID. |
| `duration_seconds` | Cumulative usage in seconds for this app/domain/category, or the whole phone, in this window. An app row with 0 seconds is kept when the app sent notifications or was picked up. |
| `notification_count`, `pickup_count` | Optional cumulative counts; missing counts remain absent. |
| `first_pickup_at` | `deviceHour` only: first pickup of the phone in the window (Apple's `firstPickup`). |
| `longest_activity_start`, `longest_activity_end` | `deviceHour` only: the longest stretch of continuous use in the window. |
| `pickups_without_app_count` | `deviceHour` only: cumulative pickups in the window that opened no app. |
| `screen_time_updated_at` | When Apple last updated the Screen Time data the capture read (record schema 2 rows). |
| `device_model` | `iPhone`, `iPad` or another model name of the capturing device (record schema 2 rows). |
| `uploaded_at` | Server receipt instant; used for upload compliance. |

The database keeps captures; export keeps exactly the newest capture for each
participant/device/window and app/domain/category identity. A later capture
of the same window replaces its earlier total in the export: do not sum raw
captures as additional minutes. Different apps and web domains have separate rows;
the server refuses a row whose labels contradict its row kind. Do not add `categoryHour`
or `deviceHour` rows to the app and web-domain rows of the same hour: they are totals of
the same usage, not more of it. Date bounds select
`observation_start`, lower inclusive and upper exclusive. Optional scalar values export as empty strings in CSV and JSON,
matching the other dedicated collection datasets. `capture_labels_hash` is an
internal index column and is never exported.

## Replay a research download

On a fresh checkout, install the web test dependencies from their lockfile
with `(cd chronicle-web && bun install --frozen-lockfile)`.

`bash scripts/local-ci.sh android-replay` sends Android-captured requests through
the loopback test server and compares the returned CSV and JSON. Set
`CHRONICLE_ANDROID_REPLAY_DOWNLOADER_REPO` and `CHRONICLE_ANDROID_REPLAY_READER_REPO`
to Git checkouts at the [required revisions](../tests/research/prepare_android_replay.sh).
The runner builds from the committed file trees using Python 3.12, the
[hash-locked Python dependencies](../tests/research/android-replay-requirements.txt),
and the reader's Cargo lockfile with Rust 1.97.1. The runner prepares and builds
both inputs offline. To populate empty caches, run these commands on the replay
host with network access, the pinned checkouts, and a fresh `build/replay-prep-venv`
path. Use the same `UV_CACHE_DIR` and `CARGO_HOME` that the replay will use.

```sh
uv --no-config venv --python 3.12 --no-python-downloads build/replay-prep-venv
uv --no-config pip sync --require-hashes --only-binary :all: \
  --python build/replay-prep-venv/bin/python tests/research/android-replay-requirements.txt
rustup run 1.97.1 cargo fetch --locked \
  --target "$(rustup run 1.97.1 rustc -vV | sed -n 's/^host: //p')" \
  --manifest-path "$CHRONICLE_ANDROID_REPLAY_READER_REPO/rust/chronicle_preprocessing_runtime_wasm/Cargo.toml"
```

The bulk downloader saves the selected synthetic study and participant's raw
events. The Android preprocessor's native workspace runtime reads that file and
exports app usage. The [expected app CSV](../tests/research/android-replay-expected-app.csv)
records the Banco open and pause as one 120-second interval in America/Santiago.
The [identity fixture](../tests/research/android-replay-expected-usage-identity.csv)
checks that the reader decodes all four same-time resumes from two devices.
With exact-row deduplication and timestamp adjustment disabled, the runtime
reports three zero-length intervals with blank credited durations and one
open interval with no observed end.

The native iOS replay uses the repository's test backend, a temporary local TLS
endpoint and an existing booted iOS test simulator. The tests reset Chronicle's
enrollment, so use a simulator reserved for test data. Run it from the root
with Python 3.11 or newer, Xcode and its iOS runtime, the server JDK, Docker, and
`caddy:2.11.9-alpine` present locally.

```sh
python3 tests/research/replay_ios.py \
  --simulator-udid "$CHRONICLE_TEST_SIMULATOR_UDID" \
  --output build/ios-replay-results
```

The runner exercises the research, wire, App Store and settings-change cases.
It checks the phone's decisions against the study's acknowledgment trail and
compares uploaded rows with the authorized typed JSON exports. The Screen Time
cases supply synthetic application rows to the upload coordinator. The wire
case pauses collection through the researcher API and verifies that all eight
iOS datasets export the queued observations from before the pause. The phone
keeps observations from the closed window in its queue. The
settings-change case runs the Shortcut after publishing a new collection
revision. The output directory contains XCTest results, phone receipts and
synthetic export snapshots.

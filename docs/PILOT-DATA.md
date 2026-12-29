# Pilot exports

Use `AndroidCombinedUsage` to reconstruct sessions across data types. For a
file with only App Usage events in the older layout, use
`AndroidOriginalChronicleUsage`. Both downloads join In-App Sections and
Shared Device Use when matching records exist. Only the combined file
includes service classes for foreground service starts and stops.

Android build 106 records each type separately. A study can collect System
Events or Notifications even when App Usage is off. The combined file
includes the following rows and fields from enabled sources.

| Study choice | Separate download | Contribution to the combined file |
| --- | --- | --- |
| App Usage | `AndroidAppUsage` | App and service events, interactions and shortcuts |
| In-App Sections | `AndroidInAppSections` | Activity class for resume, pause and stop, matched by device and event ID |
| Shared Device Use | `AndroidSharedDeviceUse` | User label for rows covered by an answer on that device |
| System Events | `AndroidSystemEvents` | Screen and lock changes, startup, shutdown, user unlock and stop (15–18, 26–29) |
| Notifications | `AndroidNotifications` | Notification views and interruptions, without the title or text |
| Settings History | `AndroidSettingsHistory` | Configuration changes and Battery Saver switches |
| Battery | `AndroidBattery` | Power connected or disconnected, battery low or okay |
| Connection Status | `AndroidConnectionStatus` | Network available or lost and airplane mode changes |

For low memory and other system events outside the listed codes, use
`AndroidSystemEvents`. Settings History includes the screen dimensions and density.
A hardware report in `AndroidSensorAvailability` requires consent to at least
one hardware sensor enabled by the study. `AndroidChronicleDiagnostics` contains
reports from participants who allowed Chronicle Diagnostics.
The immediate Shared Device Use question accepts only `Study Participant`
or `Someone Else`. The later daily or hourly survey has its own download,
`AppUsageSurvey`.
`AndroidSensor` exports Android sensor readings separately.

Participant downloads are one dataset per download, streamed straight to the browser:
CSV from the dashboard, CSV or JSON or PARQUET from the API. Use `responseType=json`
for JSON. Only `AndroidSensor` on PostgreSQL 19 supports `responseType=parquet`.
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
and `users` `{}`. The study chooses the version in its App Usage Survey setting (Daily by
default). Daily answers are `Study Participant`, `Someone Else`, `Study Participant With
Someone Else` and the exclusive `I Don't Know`, stored in `users` like the other answers.
Hourly stores `Study Participant` for each hour the answerer marked as the participant's (apps
only the participant used, and the chosen hours of apps they shared) and `Someone Else` for
every other listed hour. These strings are stored in English whatever language the form showed.

For a shared iPhone, turn on **App Usage Survey on iPhone** under **Screen Time**
before enrolling participants. The iPhone option defaults to off. Both platforms
use the same Daily or Hourly choice. These settings lock at first enrollment.
Participants who share the device and consent to Screen Time can tap **Open App
Usage Survey** in Chronicle to answer in their browser. Reminders are optional.

For iPhone answers, `app_package_name` contains the app's bundle identifier.
The survey uses completed Screen Time hours in the study time zone. It excludes
hours that cross enrollment or a pause and applies the study's usage threshold
to each app's total for the day. Repeated readings of an hour do not add time.
The form shows how many eligible hours have arrived. If coverage is incomplete,
the participant can review available apps and return later. They cannot confirm
an empty day until the remaining hours arrive.

The download type sets the column contract. `AndroidSensor` contains all Android sensor types and can be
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
| AndroidCombinedUsage and AndroidOriginalChronicleUsage | `app_package_name`: Android package; `application_label`: app label; `activity_class`: activity class when allowed; `interaction_type`: readable event label; `event_type`: numeric Chronicle/Android usage event code; `event_timestamp`: event time; `timezone`: captured IANA zone; `username`: most recently answered Shared Device Use label covering the event time on this device, empty without a match; `uploaded_at`: server receipt time; `client_event_id`: phone-assigned retry identity; `random_device_id`: authenticated enrolled app instance, empty on rows stored before the server recorded the uploading device; `uncertain_reread`: `true`, `false` or empty in CSV and `true`, `false` or `null` in JSON, independently of `random_device_id`, as described above. |
| AppUsageSurvey | `survey_date`: the answered survey day; `app_package_name` and `application_label`: the app asked about; `event_timestamp`: start of the answered block (the start of the day for the daily survey), not a usage event time; `timezone`: study time zone of the survey day; `users`: the selected answers as a PostgreSQL array string, for example `{"Study Participant","Someone Else"}`; `submission_date`: server receipt instant shared by the submitted batch, not a calendar date; `answer_lag_seconds`: seconds from the end of the survey day to `submission_date`. |
| AndroidBattery | `sample_id`: phone-assigned retry identity; `sample_timestamp`: capture time; `timezone`: phone IANA zone; `level_percent`: 0–100; `charging_state`: UNKNOWN, CHARGING, DISCHARGING, NOT_CHARGING or FULL; `plug_type`: UNPLUGGED, AC, USB, WIRELESS or DOCK; `health`: UNKNOWN, GOOD, OVERHEAT, DEAD, OVER_VOLTAGE, UNSPECIFIED_FAILURE or COLD; `temperature_deci_c`: tenths of a degree Celsius; `voltage_millivolts`: millivolts; `uploaded_at`: server receipt time; `low_power_mode`: empty for Android pilot samples; `random_device_id`: authenticated enrolled app instance; `device_type`: Android or Ios; `producer_version`: collector build recorded with the sample at capture. Historic source metadata and versions that older collectors did not record are empty, never inferred from the current app or enrollment version. |
| AndroidSensorAvailability | The latest report per enrolled device (`random_device_id`). `available_sensors` lists the modeled sensor types present on that phone. `reported_at` is the time the server received the report. `interaction_pointer_capture_capability` is empty. |
| AndroidSettingsHistory | Each settings sample has a timestamp and trigger. Its display fields include `screen_width_pixels`, `screen_height_pixels`, `screen_density_dpi`, `screen_xdpi`, `screen_ydpi` and `display_rotation`. |
| AndroidSensor | `sample_id`: phone-assigned retry identity; `sensor_type`: sensor name; `sample_timestamp`: capture time; `timezone`: device IANA zone; `random_device_id`: enrolled app instance; `x`, `y`, `z`, `w`: axis values where the sensor defines them; `values`: complete reading as a JSON array in schema version 2 and a serialized JSON array in legacy exports; `accuracy`: Android-reported accuracy; `uploaded_at`: server receipt time. For light readings, `x` and `values[0]` both contain illuminance in lux. |
| AndroidChronicleDiagnostics | `random_device_id`: enrolled app instance; `event_id`: diagnostic retry identity; `diagnostic_day`: phone-local occurrence day; `module_family`: affected collection family; `issue_code`: closed failure category; `occurrence_count`: equivalent failures at one observation time; `first_occurred_at` and `last_occurred_at`: that instant (always equal); `http_status`: response code when available; `error_type`: redacted exception class when available; `uploaded_at`: server receipt time; `capture_hold_reason`: closed reason for a reported Android capture hold when available. Credentials, URLs, exception messages and stack traces are excluded. |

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
device's latest snapshot. Shared Device Use answers have their own
download, filtered by `answered_at`. The two usage files look up answers by
the event time, including the start of the answer interval (`applies_from`)
and excluding its end (`applies_until`). An answer from before the requested
range can therefore label an event inside it.

Executable checks: `PilotE2ETest` covers public enrollment, all pilot upload
surfaces, retries, streamed CSV and JSON downloads of every dataset, date bounds across
Santiago's repeated hour, and 25 devices with 31 days of samples across a 400-day requested range at the default
15-minute collection cadence (224,000 exported rows including daily diagnostic
aggregates and latest availability snapshots). This is a synthetic volume check;
physical collection through reboot, Doze and OEM restrictions needs the Pixel drill.

## iOS Screen Time

For studies using the bare iOS app, select `IosScreenTime` (dashboard label
**Screen Time**). This is a separate dataset from the Android pilot datasets.
Acknowledged uploads are ready for export immediately. PostgreSQL 19 stores
the readings in `ios_screen_time_captures`. Earlier installations use
`ios_screen_time_usage`. Webhook data-submission notifications use the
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

The PG19 download also carries `selection` rows. These report how many apps,
categories and websites were selected (`selected_app_count`,
`selected_category_count`, `selected_web_domain_count`) and when the selection
changed (`selection_changed_at`). The duration is zero for these rows.

The hourly export keeps one reading per participant, device, window and item.
It prefers the latest Apple update time, even when the corrected total is lower.
If two readings have equal or unknown update times, the phone's sequence within
a generation and the capture time across generations settle ties. An app's
bundle ID stays the same when its display name changes. A missing item in a
later upload does not delete the earlier reading, because uploads can be split.
Do not sum repeated captures as additional minutes. Different apps and web domains have separate rows.
The server refuses a row whose labels contradict its row kind. Do not add `categoryHour`
or `deviceHour` rows to the app and web-domain rows of the same hour: they are totals of
the same usage, not more of it. Date bounds select
`observation_start`, lower inclusive and upper exclusive. Optional scalar values export as empty strings in CSV and JSON,
matching the other dedicated collection datasets. `capture_labels_hash` is an
internal index column and is never exported.

### 15-Minute Screen Time

Select **15-Minute Screen Time** (`IosScreenTime15Min`) to compare readings of
the hourly totals. This download uses the Screen Time data already collected
with consent. The hourly download and the App Usage Survey remain separate.

For example, if the phone reports 120 seconds at 10:15 and 180 at 10:30,
`observed_change_seconds` is 60. Apple may report activity late or revise
earlier readings, so those 60 seconds may include use from before 10:15.
The exact time of use is unknown.

The hourly total starts at zero, so the first quarter needs only the reading
at its end. Later quarters need fresh readings at both boundaries. The phone
must capture each reading within 60 seconds of the boundary. Apple's update
time must be within 60 seconds of both the boundary and the capture. At the
end of an hour the update must also be at or after that hour ends.

The download covers only items and hours the phone reported. A successful
upload can omit a reading. For example, if the phone reports a total of
zero at 10:30 but supplied no whole-device total at 10:15, both 10:00–10:15
and 10:15–10:30 are `missing`. The changes stay blank. A numeric zero means
the two totals were equal. You can compare totals on either side of a gap
within an hour, but you cannot tell how the change splits between quarters.

Use the hourly download for totals. Adding up the observed quarters can
undercount an app, category or website that first appears partway through
the hour (`first_seen`). Later revisions can also change the hourly total
without showing which quarter changed. When a change exceeds 900 seconds,
check `source_start` and `source_end`. Readings a few seconds off schedule
can span slightly more than 15 minutes.

A bundle identifier or website domain keeps an item together across label changes.
Categories have only their reported names. A translated category may therefore
appear separately. A totals-only upload or a partially received batch cannot
establish that an earlier item was removed. The latest reported value for that
item remains available to downloads and surveys until a newer value arrives.

| Columns | Meaning |
| --- | --- |
| `study_id`, `participant_id`, `random_device_id` | Study, participant and enrolled device, as in the hourly download. |
| `device_model` | Apple’s device family when available. Different families are separate. Two devices of the same family on one account cannot be distinguished by this field. |
| `row_kind`, `app_name`, `bundle_identifier`, `web_domain`, `category_name` | The item whose cumulative totals are compared. App, website, category and device totals can overlap. |
| `timezone` | Reported time zone, when available. |
| `slot_start`, `slot_end` | Scheduled quarter-hour boundaries. The download range includes its lower bound and excludes its upper bound, using `slot_start`. |
| `source_start`, `source_end` | Apple's Screen Time update times, when available. The first quarter uses the start of the hour as its baseline. |
| `start_total_seconds`, `end_total_seconds` | Corresponding cumulative totals for the hour, in seconds. |
| `observed_change_seconds` | End total minus start total for an observed interval. Zero means the totals were equal. Unknown changes are blank in CSV and null in typed JSON. |
| `status` | `observed` for a usable change, `missing` for an absent reading, `first_seen` when an item first appears mid-hour without a starting reading, `stale` for an outdated reading or `correction` for a decrease or impossible increase. Only `observed` rows have a numeric change. |

## Replay a research download

On a fresh checkout, install the web test dependencies from their lockfile
with `(cd chronicle-web && bun install --frozen-lockfile)`.

`bash scripts/local-ci.sh android-replay` sends Android-captured requests through
the loopback test server and compares the returned CSV and JSON. Set
`CHRONICLE_ANDROID_REPLAY_DOWNLOADER_REPO` and `CHRONICLE_ANDROID_REPLAY_READER_REPO`
to Git checkouts at the [required revisions](../tests/research/prepare_android_replay.sh).
The runner uses the candidate downloader and checks its bundled contract byte
for byte against the platform. Until the candidate is published, the earlier
pinned checkout also works. Only that checkout requires the [private downloader
patch](../tests/research/android-replay-downloader.patch) and replacement contract
in its extracted copy. Both paths check the downloader code and research export
definitions by SHA-256 and compare the diary definitions. Both source checkouts
remain untouched. The runner uses Python 3.12, the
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

The bulk downloader requests `AndroidCombinedUsage` for the synthetic participant.
The two fixtures upload only App Usage. The combined CSV must leave `username`
and `activity_class` empty because neither fixture supplies Shared Device Use
answers or In-App Sections. The Android preprocessor's native runtime reads
this CSV. The [expected app CSV](../tests/research/android-replay-expected-app.csv)
records two 120-second intervals in America/Santiago, one each for Banco and WhatsApp.

The [identity fixture](../tests/research/android-replay-expected-usage-identity.csv)
checks that the reader decodes all four same-time resumes from two devices.
With exact-row deduplication and timestamp correction enabled, one interval
has zero elapsed time and blank credited durations. Each phone also has one
open interval with no observed end. The replay checks the source device of
each interval against the reader's row lineage.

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

For all nine iOS exports, use a running disposable PostgreSQL 19 release-smoke
project with local HTTPS, a loopback dashboard and exported test CAs. Append
`--pg19-fixture "$COMPOSE_PROJECT_NAME"` to the command and pass that fixture's
temporary dashboard password on standard input from the test launcher.
The runner creates synthetic studies on the fixture. The release-smoke
launcher remains responsible for removing it. The default Playwright backend
uses the older database layout and disables Chronicle Diagnostics.

The runner exercises the research, wire, App Store and settings-change cases.
It checks the phone's decisions against the study's acknowledgment trail and
compares uploaded rows with the authorized typed JSON exports. The Screen Time
cases supply synthetic application rows to the upload coordinator. The wire
case pauses collection through the researcher API and verifies the eight
datasets of queued observations from before the pause. On PostgreSQL 19 it
also verifies the clock change in Chronicle Diagnostics. The phone
keeps observations from the closed window in its queue. The
settings-change case runs the Shortcut after publishing a new collection
revision. The output directory contains XCTest results, phone receipts and
synthetic export snapshots.

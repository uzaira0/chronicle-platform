# Replaying Android research downloads

## Fresh PG19 candidate

Use synthetic data only. Start with the saved published 2026.12.12 CSV
directory in `PUBLISHED_CSV`. Use the published rebuild with the original
metadata-only questionnaire YAML. A later fixture with corrected answers
is intentionally rejected as a baseline. The checker verifies its 29 CSV digests and
classifications against the checked-in expected results. It discovers which
inputs the pinned app accepts, then requires fresh counterparts and the
survey support file. The server fixture writes through the current ingest
and survey services and reads the download service on a new encrypted
database. No old database is needed.

The Kotlin fixture verifies every published hash and reconstructs the
pre-separation reference from the published inputs and documented corrections
under `research/reference`. The checker requires the exact 79-file digest from
runs 459 and 507. This reference has 62 exact matches to the published files,
16 documented fixture differences and one corrected questionnaire YAML.

The current server produces 98 files under `research/pg19`. The checker
compares the unchanged responses byte for byte with the reference. For every
changed family, it checks CSV, JSON and typed JSON against explicit field
changes. The screen dimensions move from Sensor Availability to Settings
History. Shared Device Use answers and In-App Sections now have separate
files. The gate verifies the 98 files using a second digest reproduced on
two independent fresh databases.

Of the 38 download families, 31 have named CSVs in this replay. Three are
support files and `FreshSeparatedTypesTest` checks three others.
`FreshResearchExportTest.quarterHours` checks the derived `IosScreenTime15Min`
CSV and typed JSON in memory. It writes no additional reference file.
To inspect a change, run this in each output directory and compare the lists.

```bash
LC_ALL=C shasum -a 256 -- * | LC_ALL=C sort -k2
```

The digest covers one lowercase SHA-256, two spaces, the case-sensitive
filename and a newline per file, ordered by filename. Review the changed
values against the published fixture and repeat the fresh run before
updating the digest. Never generate the expected value during the test.

From the platform root run the private `fresh-pg19` job. It compiles the
current server tests, builds and checks the installed native sensor codec,
and supplies JUnit and the Mockito agent. It first tests signed receipt
inputs on a disposable encrypted database. The job needs Restic and OpenSSL with Ed25519 on PATH. It creates two
private temporary repositories, reads the PG19 cluster identity and cursor,
and verifies that an interruption before publication preserves generation
one. After publication it interrupts the local switch and reopens the
required repository to recover generation two. Both copies must agree.
One JVM records the signed decision before rotation. Another JVM uses the
retired public key to verify the same proof on both enrollment and sequence
retries. A separate empty database exercises checkpoint restoration. Live
HTTP delivery requires a separate installed-stack test.
The freshConcurrentReplay task sends 1,000 concurrent battery uploads,
replays them on one connection, then repeats with two pools of four
connections. Only the upload sequence may advance on either replay.
The audit check compares the stored attempt and outcome for a completed
CSV, a cursor failure and an interrupted response. The diary check rejects
duplicate answers for one activity slot and forces PG19 to refuse a
submission audit. It verifies that neither diary nor receipt survives,
then retries and replays the same key. The same task also waits for a researcher
write to block behind a phone withdrawal, verifies rejection of the stale
write and checks that a current revision cannot undo the withdrawal.
Three more databases isolate the export fixtures.

Build `schema-bench-pg19:19.0.1-4` as described in
[the storage fixture](../../chronicle-server/src/test/docker/storage/README.md).
Provide absolute paths to the built separated-types preprocessing app
(`APP_ROOT`, tested at `15a8a817`), the pinned historical build
(`BASELINE_APP_ROOT`, tested at `83f3b22a`), the legacy preprocessing source and its Python interpreter (`LEGACY_ROOT`,
`LEGACY_PYTHON`) and the synthetic baseline (`PUBLISHED_CSV`). Use Node 24+
and install the web project's Playwright dependencies and Chromium.
Choose an unused absolute path for the export directory.
The saved baseline directory must contain all 29 CSVs, 49 JSON files and
the questionnaire YAML. The second isolated database supplies the research
outputs. The runner compares the two copies of App Usage and App Usage Survey
before adding the independently produced Combined and Original Chronicle CSVs
for the tied events and the timed session.

A third isolated database receives a diary submission through the service.
The study and participant downloads must include the raw answers. The
summary contains headers only until externally computed results exist.
A successful download alone does not tell the researcher how many
summaries are available.

```sh
export APP_ROOT BASELINE_APP_ROOT LEGACY_PYTHON LEGACY_ROOT PUBLISHED_CSV
export STORAGE_EXPORT_DIR="$PWD/.work/fresh-downloads"
bash scripts/local-ci.sh fresh-pg19
```

The historical app compares the published files with the pinned reference.
The last 14 records of `results.jsonl` still match the original expected
results. These cover 12 paired cases and both time-correction settings for
the undated survey. The legacy Python checker also compares the actual new
Combined download against the published CSV with just the shared-device
answers updated to match their time interval.

The current app reads both server layouts directly. The earlier tied rows
fall outside the answer interval, and the timed session has the answer
`Someone Else`. The session includes two activity classes joined by the
original event IDs. The Arrow lineage must identify its input. For comparison
the checker substitutes the first file's digest in memory and requires
all other session bytes to match. Original Chronicle renders the tied
fixture's legacy label as `Unknown importance: 987`. The new runtime keeps
both distinct UUIDs for the simultaneous resumes, giving three app rows
where the historical run had two. Chromium checks the 60-second app
session, 62-second screen session, survey assignment and cleaning summaries.

The same research fixture exports Study Dates, Enrolled Devices and Device
Sharing to `research/support`. The Rust runtime uses these downloads with
both session layouts and the seven-row Combined file. The study spans two
days. The first has no participant activity and the second has no data.
Compliance must report one shared Android device, one known minute for the
session attributed to Someone Else and zero minutes for the tied rows.

A separate Combined file joins App Usage to In-App Sections and includes
System Events, Notifications and Connection Status. Both correction settings
must account for all seven rows. The digest of `layouts.jsonl` pins both
runtime output sets, including the two mixed-source runs. Review any output
differences and reproduce them on a second fresh database before updating
either the download or the runtime digest.

## Historical comparison reference

The following procedure is outside the fresh-install gate.
From the platform root, choose a **new** output directory. Use the same PG18
and encrypted PG19 fixture images and native sensor codec as the transition
test. The compiled runner can also be passed to the transition script.

```sh
pairs="$(mktemp -d)/downloads"
STORAGE_EXPORT_TEST=1 STORAGE_EXPORT_DIR="$pairs" \
  bash chronicle-server/src/test/docker/storage/run-transition.sh
options=tests/deployment/storage-preprocessing-options.json
node tests/deployment/storage-preprocessing.mjs "$APP_ROOT" --self-test "$options"
node tests/deployment/storage-preprocessing.mjs "$APP_ROOT" "$pairs" "$options" > "$pairs/results.jsonl"
diff -u tests/deployment/storage-preprocessing.expected.jsonl "$pairs/results.jsonl"
"$LEGACY_PYTHON" -B tests/deployment/storage-preprocessing.py "$LEGACY_ROOT" "$pairs"
```

Use Node with TypeScript stripping (tested on 26.12.1), the app checkout
`2040d45d` and its packaged WASM, plus the Python checkout `6cb6a31`
with its dependencies and pandas 2.3.3. Keep Python assertions enabled.
The first Node run verifies a positive screen session and a changed label.
The second checks CSV eligibility with the app's own validator across all
24 participant data types and associated files. It checks every accepted
file, with and without time correction and with the survey as a support
file. The app's parsed events, row lineage, processed data, session output
and attribution must agree. The Python comparison excludes only the generated
processing timestamp. It requires the legacy label refusal on both versions
when time correction is enabled.

The 29 CSV and 49 JSON digests in the expected file come from the published 2026.12.12
source (`95b9632e`, server `5309f619`) and the same synthetic V17 inputs.
The candidate reads each input on both layouts. Keep the diff against
the expected file so a shared serializer change cannot silently change
both sides of the comparison. The old YAML contained only column metadata.
The current YAML flow sequence must match the pinned questionnaire JSON.

The app's raw input is CSV. The typed component import is a different
workflow. A matching rejection is evidence of unchanged behavior, never
evidence that a file was successfully processed. Test the authorized HTTP
download on the candidate before approving the release.

### Battery records without a reliable device

The comparison includes two distinct checks. The ordinary PG19 application
download must contain exactly the verified Android reading. The other two
records have no known device or have an iOS label. They remain in the
restricted archive and prevent cutover. The offline migration owner uses the
same serializers to compare all three original readings against V17 for
CSV and both JSON formats. That comparison runs before the test writes the
paired files. The `pg19` directory always contains the application output.
No battery CSV in this fixture has the columns required for Android usage
preprocessing.

## Independent release baseline

Use JDK 25, Docker with the cached fixture image, and a local checkout
containing the published platform commit and all five JVM submodule pins.
Provide a new absolute directory for the build. The script builds archived
sources offline and imports two test files. Only the throwaway database
is removed on exit. It compares the 79 files with the candidate’s V17 read.

```sh
bash tests/deployment/storage-published-exports.sh "$PLATFORM_CLONE" "$NEW_BUILD_DIR" "$pairs"
```

The transition test also saves `undated-survey.csv` separately from the
published data. It comes from an all-time read after clearing the survey
day in a rolled-back transaction. The app must process it with time
correction both on and off. The Python tool has no equivalent survey join.

## Browser replay

With the Chronicle web test installation of Playwright and Chromium, use the
preprocessing app’s local build directory. The command opens a fresh context
for each CSV. It selects Activity Resumed, uses the file picker, processes
the file and saves the result ZIP to a temporary directory. It compares all
69 headers, every ordered value except the processing time, and the cleaning
summaries. The session case also enables screen processing. Check the
32-column screen export and its cleaning summary separately. Both sides
must include the full 60-second app session inside a 62-second screen session.

```sh
python3 -IB tests/deployment/storage-preprocessing-browser.py "$APP_ROOT/web/dist" "$pairs"
```

Node 22 and Node 26 can compress the same module differently. The test
checks the bytes Chromium fetched against `runtime-wasm-transport.json`,
then decompresses them and checks the same pinned SHA-256 as the Node replay.
It also loads the sharing and survey files
and requires exactly one session labeled `fixture (From Survey)` on each side.
It does not exercise participant enrollment or server-side authorization.

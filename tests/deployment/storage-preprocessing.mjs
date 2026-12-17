// Node 24+ with TypeScript stripping. Use only synthetic export fixtures.
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { createHash } from "node:crypto";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

const [app, dir, optionsFile, flag] = process.argv.slice(2);
const freshOnly = flag === "--fresh";
assert(
  process.argv.length === 5 || (freshOnly && process.argv.length === 6 && dir !== "--self-test"),
  "node tests/deployment/storage-preprocessing.mjs APP_ROOT PAIR_DIR|--self-test OPTIONS_JSON [--fresh]",
);
const self = dir === "--self-test";
const src = resolve(app, "web/src");
const stem = "chronicle_preprocessing_runtime_wasm";
const base = join(src, "wasm", stem, "pkg", stem);
const { collectRawColumnViolations } = await import(
  pathToFileURL(join(src, "lib/validation.ts"))
);
const runtime = await import(pathToFileURL(base + ".js"));
const wasm = readFileSync(base + "_bg.wasm");
runtime.initSync({ module: wasm });
const sha = (bytes) => createHash("sha256").update(bytes).digest("hex");
assert.equal(
  sha(wasm),
  "298bd8cb55abc5daeac02ea1c44170679b198408690b55e83b25f50ebd34cfc5",
  "review the changed app runtime before replacing the verified package",
);
const options = JSON.parse(readFileSync(optionsFile, "utf8"));
const inspect = (file, bytes) =>
  JSON.parse(runtime.inspect_raw_file_v1(bytes, file, bytes.length));
const violations = (file, bytes) =>
  collectRawColumnViolations([inspect(file, bytes)]);
const usage = "AndroidUsageEvents.csv",
  session = "AndroidUsageEvents.session.csv",
  survey = "AppUsageSurvey.csv";
function execute(
  inputFileName,
  bytes,
  side,
  mode,
  surveyBytes,
  correct = true,
) {
  assert.deepEqual(violations(inputFileName, bytes), []);
  const supports = new runtime.RuntimeSupportFiles();
  const config = {
    ...options,
    usage_session_mode: mode,
    include_screen_output: mode !== "app_usage",
    correct_duplicate_event_timestamps: correct,
    enable_person_attribution: Boolean(surveyBytes),
  };
  if (surveyBytes) {
    // Survey attribution joins on the exact timestamp. Correction shifts colliding fixture events.
    supports.put_with_name(
      "device_sharing_file",
      "sharing.csv",
      Buffer.from("participant_id,sharing_status\nfixture,Shared\n"),
    );
    supports.put_with_name("survey_attribution_file", survey, surveyBytes);
  }
  const id = side + inputFileName + mode + Boolean(surveyBytes) + correct;
  const request = JSON.stringify({
    protocolVersion: "chronicle-preprocessing-runtime/v2",
    requestId: "consumer16-" + id,
    command: "ExecuteWorkspace",
    executionEngine: "incremental",
    provenanceEvidence: true,
    workspaceRootDigest: null,
    workspaceId: "sha256:" + sha(id),
    inputFileName,
    inputSha256: "sha256:" + sha(bytes),
    options: config,
  });
  let handle;
  try {
    runtime.scientific_preflight_json(request, bytes, supports);
    handle = runtime.execute_workspace(request, bytes, supports);
    const { counts } = JSON.parse(handle.manifest_json());
    assert.equal(counts.original, inspect(inputFileName, bytes).rowCount);
    const artifacts = {};
    let fromSurvey = false;
    for (let i = 0; i < handle.artifact_count; i++) {
      const { kind } = JSON.parse(handle.artifact_metadata_json(i));
      if (
        ![
          "app-csv",
          "screen-csv",
          "row-lineage-arrow",
          "node-output:parse_events",
          "node-output:attribute_person",
        ].includes(kind)
      )
        continue;
      const data = Buffer.from(handle.take_artifact_bytes(i));
      if (freshOnly && kind === "row-lineage-arrow" && inputFileName === usage) {
        // The source digest must track the actual CSV. Compare every other byte of the lineage.
        const digest = "sha256:" + sha(bytes);
        const reference = "sha256:" + sha(a.get(usage));
        let offset = data.indexOf(digest);
        assert(offset >= 0, "lineage did not identify its input");
        while (offset >= 0) {
          data.write(reference, offset);
          offset = data.indexOf(digest, offset + digest.length);
        }
      }
      artifacts[kind] = sha(data);
      if (kind === "app-csv") {
        fromSurvey = data.includes("From Survey");
        if (inputFileName === session) {
          assert(
            data.includes("org.example,Example,"),
            "missing session package and label",
          );
          assert(
            data.includes("01:05:00") && data.includes("01:06:00"),
            "session bounds",
          );
        }
      }
    }
    assert(
      artifacts["app-csv"] &&
        artifacts["node-output:parse_events"] &&
        artifacts["row-lineage-arrow"],
    );
    if (config.include_screen_output) assert(artifacts["screen-csv"]);
    if (surveyBytes) assert(artifacts["node-output:attribute_person"]);
    return { counts, artifacts, fromSurvey };
  } finally {
    handle?.free();
    supports.free();
  }
}
function files(side) {
  if (self)
    return new Map([
      [
        usage,
        Buffer.from(
          "study_id,participant_id,application_label,interaction_type,app_package_name,event_timestamp,timezone\n" +
            "Study,fixture,Chat,Activity Resumed,example.chat,2026-01-01T01:00:00Z,Etc/UTC\n" +
            "Study,fixture,Chat,Activity Paused,example.chat,2026-01-01T01:01:00Z,Etc/UTC\n",
        ),
      ],
      [
        session,
        Buffer.from(
          "study_id,participant_id,username,application_label,interaction_type,app_package_name,event_timestamp,timezone\n" +
            "Study,fixture,guest,Example,Activity Resumed,org.example,2026-01-01T01:05:00Z,Etc/UTC\n" +
            "Study,fixture,guest,Example,Activity Stopped,org.example,2026-01-01T01:06:00Z,Etc/UTC\n",
        ),
      ],
      [
        survey,
        Buffer.from(
          "participant_id,event_timestamp,users\nfixture,2026-01-01T01:00:00Z,Other\nfixture,2026-01-01T01:05:00Z,fixture\n",
        ),
      ],
      [
        "missing.csv",
        Buffer.from(
          "participant_id,observation_start\nfixture,2026-01-01T01:00:00Z\n",
        ),
      ],
    ]);
  return new Map(
    readdirSync(join(dir, side))
      .filter((f) => f.endsWith(".csv"))
      .sort()
      .map((f) => [f, readFileSync(join(dir, side, f))]),
  );
}
const a = files("v17"),
  b = files("pg19");
const publishedFiles = new Set(a.keys());
if (freshOnly) {
  // Discover every previously accepted input from the frozen published CSV corpus.
  const expected = readFileSync(new URL("./storage-preprocessing.expected.jsonl", import.meta.url), "utf8")
    .trim().split("\n").map((line) => JSON.parse(line));
  const csv = expected.filter((entry) => entry.file?.endsWith(".csv") && entry.publishedSha256);
  assert.equal(csv.length, 29);
  assert.deepEqual([...a.keys()], csv.map((entry) => entry.file).sort());
  for (const { file, publishedSha256, missing } of csv) {
    assert.equal(sha(a.get(file)), publishedSha256, file);
    assert.deepEqual(violations(file, a.get(file))[0]?.missingColumns ?? [], missing, file);
    if (missing.length && file !== survey) a.delete(file);
  }
  for (const file of a.keys()) assert(b.has(file), file + " missing from fresh exports");
} else {
  assert.deepEqual([...a.keys()], [...b.keys()]);
}
if (!self) {
  const contract = readFileSync(
    new URL(
      "../../chronicle-models/src/main/kotlin/com/openlattice/chronicle/study/ParticipantDataType.kt",
      import.meta.url,
    ),
    "utf8",
  );
  const families = Array.from(
    contract.matchAll(/^    (\w+),$/gm),
    (m) => m[1] + ".csv",
  );
  assert.equal(families.length, 24);
  for (const f of families) assert(publishedFiles.has(f), f);
}
console.log(
  JSON.stringify({
    wasm: sha(wasm),
    options: sha(JSON.stringify(options)),
    self,
  }),
);
if (!self && !freshOnly) {
  const source = join(dir, "v17");
  const names = readdirSync(source).filter((name) => name.endsWith(".json")).sort();
  assert.equal(names.length, 49);
  for (const file of names) {
    console.log(JSON.stringify({ file, publishedSha256: sha(readFileSync(join(source, file))) }));
  }
  assert.deepEqual(readFileSync(join(source, "QuestionnaireResponses.yaml")),
    readFileSync(join(source, "QuestionnaireResponses.json")));
}
const eligible = [];
for (const [file, oldBytes] of a) {
  const newBytes = b.get(file);
  const oldGate = violations(file, oldBytes);
  assert.deepEqual(violations(file, newBytes), oldGate, file);
  const rows = [oldBytes, newBytes].map(
    (bytes) => inspect(file, bytes).rowCount,
  );
  console.log(
    JSON.stringify({
      file,
      rows,
      identical: oldBytes.equals(newBytes),
      missing: oldGate[0]?.missingColumns ?? [],
      publishedSha256: sha(oldBytes),
    }),
  );
  if (!oldGate.length) eligible.push(file);
}
assert(eligible.includes(usage) && eligible.includes(session));
assert(a.has(survey));
for (const file of [...eligible, survey]) {
  let expected = a.get(file);
  if (freshOnly && file === usage) {
    // New mobile writes supply UUIDs and explicit booleans for the three older synthetic events.
    const device = "00000000-0000-4000-8000-000000000002";
    let text = expected.toString();
    for (const [second, suffix] of [["00", "17"], ["01", "18"], ["02", "16"]]) {
      const stamp = "2026-01-01T02:00:" + second + "Z";
      const prior = second === "02" ? "legacy usage / 3" : "";
      const original = stamp + "," + prior + "," + device + ",";
      assert(text.includes(original));
      text = text.replace(original, stamp + ",00000000-0000-4000-8000-0000000000" + suffix + "," + device + ",false");
    }
    expected = Buffer.from(text);
  }
  const old = inspect(file, a.get(file)),
    fresh = inspect(file, b.get(file));
  assert(old.rowCount > 0, file + " must have fixture rows");
  if (file === survey) assert.equal(old.rowCount, 2, file);
  if (file === session) {
    assert.equal(old.rowCount, self ? 2 : 4, file);
    if (!self) {
      assert(old.columns.includes("activity_class"));
      assert.equal(a.get(file).toString().split("org.example.MainActivity").length - 1, 2);
    }
  }
  if (!self && file === usage) {
    assert.equal(old.rowCount, 4);
    assert(
      a.get(file).includes("  Exact.Ö  "),
      "exact spacing and non-ASCII usage label",
    );
  }
  assert.deepEqual(fresh, inspect(file, expected), file + " inspection changed");
  if (file === survey)
    for (const key of ["participant_id", "event_timestamp", "users"])
      assert(old.columns.includes(key), key);
  // Byte identity includes fields the kernel trims or ignores, and preserves source row order.
  assert(expected.equals(b.get(file)), file + " input bytes changed");
  console.log(JSON.stringify({ file, sha256: sha(b.get(file)) }));
}
for (const file of eligible) {
  const modes = [
    ["app_usage", false, true],
    ["app_usage", false, false],
    ["app_and_screen_usage", false, true],
    ["app_and_screen_usage", false, false],
  ];
  modes.push(["app_usage", true, true], ["app_usage", true, false]);
  for (const [mode, withSurvey, correct] of modes) {
    const run = (side, files) =>
      execute(
        file,
        files.get(file),
        side,
        mode,
        withSurvey ? files.get(survey) : null,
        correct,
      );
    const old = run("v17", a),
      fresh = run("pg19", b);
    assert.deepEqual(fresh, old, file + " " + mode + " output changed");
    if (!self && file === session && mode === "app_and_screen_usage") {
      assert.equal(old.counts.screen, 1, "expected one converted screen session");
    }
    console.log(JSON.stringify({ file, mode, withSurvey, correct, ...old }));
    if (withSurvey && (file === session || !correct))
      assert(old.fromSurvey, "survey row not reflected in output");
  }
}

if (!self) {
  // The all-time query can also return a real survey answer with no recorded day.
  const undated = readFileSync(join(dir, "undated-survey.csv"));
  assert.equal(inspect(survey, undated).rowCount, 2);
  assert(undated.toString().trimEnd().endsWith(",,"));
  for (const correct of [true, false]) {
    const run = execute(session, b.get(session), "undated", "app_usage", undated, correct);
    assert(run.fromSurvey, "the original event timestamp still identifies the survey answer");
    console.log(JSON.stringify({ undated: sha(undated), correct, ...run }));
  }
}

if (self) {
  const header =
    "study_id,participant_id,username,application_label,interaction_type,app_package_name,event_timestamp,timezone\n";
  const screen = Buffer.from(
    header +
      "Study,fixture,guest,,Screen Interactive,android,2026-01-01T01:00:00Z,Etc/UTC\n" +
      "Study,fixture,guest,Chat,Activity Resumed,example.chat,2026-01-01T01:00:01Z,Etc/UTC\n" +
      "Study,fixture,guest,Chat,Activity Paused,example.chat,2026-01-01T01:01:01Z,Etc/UTC\n" +
      "Study,fixture,guest,,Screen Non-Interactive,android,2026-01-01T01:01:02Z,Etc/UTC\n",
  );
  const real = execute(
    "screen.csv",
    screen,
    "positive",
    "app_and_screen_usage",
  );
  assert(real.counts.screen > 0);
  const changed = execute(
    "screen.csv",
    Buffer.from(screen.toString().replaceAll("Chat", "Different")),
    "negative",
    "app_and_screen_usage",
  );
  assert.equal(changed.counts.original, real.counts.original);
  assert.notEqual(changed.artifacts["app-csv"], real.artifacts["app-csv"]);
  assert.notEqual(
    changed.artifacts["node-output:parse_events"],
    real.artifacts["node-output:parse_events"],
  );
  console.log(
    JSON.stringify({ screenControl: real.counts, detectedLabelMutation: true }),
  );
}

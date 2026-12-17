//! validate: prediction against measurement for every validation run (`V*`, `SOAK*` under `--runs`), written as
//! VALIDATION.md and as the `[status]` map in data/validation.toml that the report prints next to each output.
//!
//! Each run's `result.json` (from `driver/capdrive.py`) holds the configuration the model is evaluated on
//! (including the run's conditions: wall time, sessions, partitions, copy rate) and the measured values under the
//! model's own output keys. Calibration runs (`C*`) are not read: they produced the coefficients.

use chronicle_capacity_model::{Coefficients, Config, evaluate};
use chronicle_capacity_model::validation::{UsageHoldout, UsageSize};
use serde_json::Value;
use std::collections::BTreeMap;
use std::fmt::Write as _;

const LIMIT: f64 = 0.15;

// Physical relations only. Neither the measurements nor these inputs enter the historical study fits.
use chronicle_capacity_model::btree_sim::{Pattern, simulate};
use chronicle_capacity_model::pglayout::{self as pg, BOOL, Col::*, INT2, INT4, INT8, TIMESTAMPTZ, UUID};

fn usage(package: usize, activity: pg::Col, label: pg::Col, interaction: usize) -> usize {
    let cols = [TIMESTAMPTZ, INT8, UUID, INT8, TIMESTAMPTZ, INT4, INT4, INT4, INT4,
        INT2, INT2, INT2, INT2, BOOL, Var(package), activity, label,
        Var("device".len()), Var("America/Santiago".len()), Var(interaction)];
    pg::align(pg::heap_tuple(&cols).1, 8)
}

fn relation(lens: &[usize], devices: u32, days: u32, batch: u32, alias: bool, coef: &Coefficients) -> (u64, u64) {
    let rows = f64::from(devices * days * batch);
    let heap = pg::heap_pages(lens, rows, 100);
    let table = heap + pg::map_pages(heap, true) + 1.0; // empty TOAST index
    let pat = Pattern { devices, per_device: 1, rows: days * batch, per_request: batch, by_stream: true, phased: false };
    let item = pg::btree_item(&[INT8, UUID]);
    let leaves = simulate(pat, (pg::BTREE_USABLE / item) as u32, item <= pg::SPLIT_AFTER_NEW_MAX, rows / heap, 0.90);
    let mut indexes = leaves + pg::btree_upper(leaves, item);
    if alias {
        let fill = coef.entry("btree.leaf_fill.random").unwrap().value;
        let (leaf, upper) = pg::btree_pages(rows, pg::btree_item(&[INT8, Var(36)]), fill);
        indexes += leaf + upper;
    }
    ((table * pg::BLCKSZ) as u64, (indexes * pg::BLCKSZ) as u64)
}

fn usage_forecast(coef: &Coefficients) -> [(u64, u64); 3] {
    // usage_size.sql repeats 100 packages. Approximate the two boundary rows with ordinary rows.
    let replay: Vec<_> = (1..=100).map(|i| {
        let n = i % 100;
        let text = if i % 2 == 0 { "Activity Resumed" } else { "Move to Foreground" };
        usage(format!("org.example.package{n}").len(), Var("org.example.MainActivity".len()), Var(format!("Example {n}").len()), text.len())
    }).collect();
    // driver/usage_holdout.sql loads 197 ordered events in each device-day, alternating by device.
    let held: Vec<_> = (1..=197).map(|i| {
        let activity = if i % 4 == 0 { Null } else { Var("study.MainActivity".len()) };
        let label = if i % 5 == 0 { "測".len() * 45 } else { "Café".len() };
        usage(format!("org.study.app{}", i % 37).len(), activity, Var(label), "Activity Resumed".len())
    }).collect();
    let alias = pg::align(pg::heap_tuple(&[INT8, Var(36), UUID]).1, 8);
    [relation(&replay, 1, 1, 100002, false, coef), relation(&held, 10, 30, 197, false, coef), relation(&[alias], 10, 30, 197, true, coef)]
}

#[test]
fn inline_usage_forecast() {
    // Preserve the original replay arithmetic separately from the forward model.
    assert_eq!(usage_forecast(&Coefficients::builtin()), [
        (20_529_152, 4_071_424), (12_656_640, 4_120_576), (5_545_984, 9_347_072)
    ]);
    let mut md = String::new();
    usage_comparison(&mut md).unwrap();
    assert!(md.contains("49.8%") && md.contains("81.2%"));
    assert!(md.contains("20529152 (+0.00%)") && md.contains("4071424 (-0.20%)"));
    assert!(md.contains("31645696 bytes") && md.contains("31670272 bytes (+0.078%)"));
    assert!(md.contains("10.3% smaller") && md.contains("535.46") && md.contains("47.0%"));
}

#[derive(serde::Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
struct UsageProfile {
    devices: u32,
    days: u32,
    events_per_day: u32,
    // Repeating UTF-8 byte lengths in capture order. A missing activity is SQL NULL.
    pattern: Vec<(usize, Option<usize>, usize)>,
}

#[test]
fn fresh_usage_scale() {
    let profile = r#"{"devices":5000,"days":365,"events_per_day":6,"pattern":[[20,null,10]]}"#;
    let forecast = forecast_profile(profile).unwrap();
    assert_eq!(forecast["rows"], 10_950_000);
    assert!(forecast["total_bytes"].as_u64().unwrap() > u64::from(u32::MAX));
    assert!(forecast_profile(&profile.replace("5000", "5001")).is_err());
}

pub fn forecast_profile(input: &str) -> Result<Value, String> {
    let profile: UsageProfile = serde_json::from_str(input).map_err(|e| e.to_string())?;
    let UsageProfile { devices, days, events_per_day: batch, ref pattern } = profile;
    if !(1..=5000).contains(&devices) || !(1..=365).contains(&days) || !(1..=215).contains(&batch)
        || pattern.is_empty() || !(batch as usize).is_multiple_of(pattern.len()) {
        return Err("Require 1–5000 devices, 1–365 days, 1–215 events/day and a pattern dividing each day".into());
    }
    let rows = devices * days * batch;
    let mut lens = Vec::new();
    let mut chunks = Vec::new();
    for &(package, activity, label) in pattern {
        if !(1..=255).contains(&package) || activity.is_some_and(|n| n > 512) || label > 8192 {
            return Err("Require package 1–255, activity null or 0–512 and label 0–8192 UTF-8 bytes".into());
        }
        let tuple = |col| usage(package, activity.map_or(Null, Var), col, "Activity Resumed".len());
        let len = tuple(Var(label));
        if len > 2032 {
            // The stress input uses incompressible labels. Shorter compressed labels need another profile.
            chunks.extend(pg::toast_chunks(label));
            lens.push(tuple(External));
        } else {
            lens.push(len);
        }
    }
    let coef = Coefficients::builtin();
    let count = (rows as usize / pattern.len() * chunks.len()) as f64;
    let heap = pg::heap_pages(&chunks, count, 100);
    let (leaf, upper) = pg::btree_pages(count, pg::btree_item(&[pg::OID, INT4]), 0.90);
    let toast = ((heap + pg::map_pages(heap, true) + leaf + upper) * pg::BLCKSZ) as u64;
    let (table, index) = relation(&lens, devices, days, batch, false, &coef);
    let table = table + toast - pg::BLCKSZ as u64; // replace the empty TOAST index
    let alias = pg::align(pg::heap_tuple(&[INT8, Var(36), UUID]).1, 8);
    let (id_table, grouped) = relation(&[alias], devices, days, batch, false, &coef);
    // Both calibration tables have the same ordered (stream_id, record_id) keys.
    let cal = UsageHoldout::load()?;
    let extra = cal.client_record_ids.index_bytes - cal.android_usage_events.index_bytes;
    let page = pg::BLCKSZ as u64;
    let id_index = grouped + (extra * u64::from(rows)).div_ceil(UsageHoldout::ROWS * page) * page;
    Ok(serde_json::json!({
        "scope": "Fresh usage relations only, one original UUID string per event, incompressible labels, no WAL or backups",
        "profile": profile, "rows": rows, "total_bytes": table + index + id_table + id_index,
        "android_usage_events": {"table_bytes": table, "index_bytes": index, "toast_bytes": toast},
        "client_record_ids": {"table_bytes": id_table, "index_bytes": id_index, "toast_bytes": page}
    }))
}

const SPARSE_REVISION: &str = "dc35aef37167e7791d5fced61d4f579f28dd854d";
// SHA-256 of studies/usage-sparse.json at the pre-measurement commit 8f103caa.
const SPARSE_SHA256: &str = "b51fc84d53fb4b756c3754887dacf7aaba9319522737b5558a80c32263383416";
const SPARSE_REPEAT: &str = include_str!("../../inputs/bench/logs/usage-sparse-bound.json");

fn verify_sparse_repeat(capture: &Value, profile: &Value) -> Result<(), String> {
    if capture["profile"] != *profile || capture["profile_sha256"] != SPARSE_SHA256
        || capture["server_revision"] != SPARSE_REVISION {
        return Err("sparse repeat disagrees with the forecast profile, SHA-256 or server revision".into());
    }
    Ok(())
}

#[test]
fn sparse_repeat_rejects_changed_inputs() {
    let profile: Value = serde_json::from_str(include_str!("../../studies/usage-sparse.json")).unwrap();
    let capture: Value = serde_json::from_str(SPARSE_REPEAT).unwrap();
    verify_sparse_repeat(&capture, &profile).unwrap();
    for key in ["profile_sha256", "server_revision"] {
        let mut changed = capture.clone();
        changed[key] = Value::String("0".repeat(capture[key].as_str().unwrap().len()));
        assert!(verify_sparse_repeat(&changed, &profile).is_err());
    }
    let mut changed = capture;
    changed["profile"]["pattern"][0][0] = Value::from(19);
    assert!(verify_sparse_repeat(&changed, &profile).is_err());
}

fn forward_usage(md: &mut String) -> Result<(), String> {
    let _ = writeln!(md, "## Forward usage forecasts\n");
    let _ = writeln!(md, "For a fresh study, run `capacity-model report studies/default.toml --fresh`. The study projects inline event and original ID tables and indexes from the [59,100-event calibration](inputs/bench/logs/usage_holdout.json). It scales bytes by row count, rounds each component up to a page and keeps one empty TOAST index per relation. Only Android usage loses its lookup charge. Each **study rate** row below compares this method retrospectively with a saved capture. These projections assume similar text widths and one original UUID per event. They were calculated after the captures.\n");
    let _ = writeln!(md, "`capacity-model preflight STUDY.toml FREE_BYTES` uses the same projection for one shared rehearsal disk. It counts configured backups, a staged full set and a second cluster including WAL, with REPACK running separately and 30 GiB left free. Fresh reports and preflight reject `repack_concurrently` because it left a TOAST index unencrypted in the PG19 test. Historical replay retains the recorded method. The result uses high model values. No measured whole-installation, WAL, backup or recovery bound follows from it.\n");
    let _ = writeln!(md, "Run `capacity-model usage-forecast studies/usage-forward.json` for a fresh event table and its original IDs. Each pattern entry gives UTF-8 byte counts for package, nullable activity and label. The pattern repeats within a single daily upload. Username, zone and interaction take 6, 16 and 16 bytes. The supplied lengths are synthetic. The wider profile puts an incompressible 3,584-byte label on every sixteenth event.\n");
    let _ = writeln!(md, "The model simulates grouped UUIDv7 splits and PostgreSQL page packing. For the text index, subtract the matching ordered index footprint from the calibration ID indexes and scale the remaining 5,218,304 bytes over 59,100 rows, rounding up to pages. The calculation counts one 36-byte original UUID per event. TOAST includes its index and is already in table bytes.\n");
    let _ = writeln!(md, "The local session recorded the first two forecasts at 05:23 UTC on 14 December 2026. Commit `3b30d30b` includes both predictions and both captures together, so Git cannot establish their order. Those runs used server revision `8f87284c`.\n");
    let _ = writeln!(md, "For the third case, commit `8f103caa20e66cac3b2e0efa220e5275a560d6d0` recorded only the sparse profile and its forecast before the isolated measurement on server revision `a1e90b17`. Half the activities are null. The 126- and 127-byte labels exercise both sides of PostgreSQL’s short variable-length header limit.\n");
    let _ = writeln!(md, "The three original captures recorded counts only for workload identification. Their profile and revision assignments come from session records. Only the separate sparse repeat records the complete profile, its SHA-256 and the server commit used for all fixture SQL. Reproduce it with `USAGE_SERVER_REVISION={SPARSE_REVISION} cap -m 2G bash driver/usage_holdout.sh usage-sparse`. All cases use the pinned image and calibration settings. Each internal ID is distinct. The target is at most {:.0}% absolute error for each component and total.\n", LIMIT * 100.0);
    let _ = writeln!(md, "Commit `032bb9f2` froze the 10×30, 100×90 and 200×30 forecasts before measurement. Each ran once on a new encrypted PG19 database with inline text, zstd WAL and the installed server schema. Each checked every exported event against the synthetic input. Database growth includes control rows. WAL covers the two data inserts only. Neither figure measures whole-server disk use or backup size. Reproduce from the platform root with `bash tests/security/storage-postgres19.sh --usage usage-10x30 SERVER_INSTALL PG19_IMAGE`, substituting each profile.\n");
    for (name, input, frozen, observed) in [
        ("usage-forward", include_str!("../../studies/usage-forward.json"), include_str!("../../validation/usage-forward-prediction.json"), include_str!("../../inputs/bench/logs/usage-forward.json")),
        ("usage-toast", include_str!("../../studies/usage-toast.json"), include_str!("../../validation/usage-toast-prediction.json"), include_str!("../../inputs/bench/logs/usage-toast.json")),
        ("usage-sparse", include_str!("../../studies/usage-sparse.json"), include_str!("../../validation/usage-sparse-prediction.json"), include_str!("../../inputs/bench/logs/usage-sparse.json")),
        ("usage-sparse-bound", include_str!("../../studies/usage-sparse.json"), include_str!("../../validation/usage-sparse-prediction.json"), SPARSE_REPEAT),
        ("usage-10x30", include_str!("../../studies/usage-10x30.json"), include_str!("../../validation/usage-10x30-prediction.json"), include_str!("../../inputs/bench/logs/usage-10x30.json")),
        ("usage-100x90", include_str!("../../studies/usage-100x90.json"), include_str!("../../validation/usage-100x90-prediction.json"), include_str!("../../inputs/bench/logs/usage-100x90.json")),
        ("usage-200x30", include_str!("../../studies/usage-200x30.json"), include_str!("../../validation/usage-200x30-prediction.json"), include_str!("../../inputs/bench/logs/usage-200x30.json")),
    ] {
        let p: Value = serde_json::from_str(frozen).map_err(|e| e.to_string())?;
        let m: Value = serde_json::from_str(observed).map_err(|e| e.to_string())?;
        let fresh = matches!(name, "usage-10x30" | "usage-100x90" | "usage-200x30");
        let dimensions = if fresh { &m["profile"] } else { &m };
        if forecast_profile(input)? != p || p["rows"] != m["rows"]
            || ["devices", "days", "events_per_day"].iter().any(|k| p["profile"][*k] != dimensions[*k])
            || fresh && (p["profile"] != *dimensions
                || m["distribution"] != "c175ac7b7950db9a2bb48644c8b8c434590bcf26e8d8122ac1ec61df79b869f1"
                || m["image"] != "sha256:8720fe421536fb8881acd728a73ae6d3b45e7ed21562ebc680b7c224aa307c83") {
            return Err(format!("{name} disagrees with the saved forecast or capture inputs"));
        }
        let profile = if name == "usage-sparse-bound" {
            verify_sparse_repeat(&m, &p["profile"])?;
            "usage-sparse"
        } else {
            name
        };
        let _ = writeln!(md, "### {name}\n\n[Profile](studies/{profile}.json) · [Prediction](validation/{profile}-prediction.json) · [Capture](inputs/bench/logs/{name}.json)\n");
        let _ = writeln!(md, "{} devices × {} days × {} events = {} rows.\n", dimensions["devices"], dimensions["days"], dimensions["events_per_day"], m["rows"]);
        let _ = writeln!(md, "| Bytes | Forecast | Measured | Error |\n| --- | ---: | ---: | ---: |");
        let mut compare = |label: &str, pred: &Value, measured: &Value| -> Result<(), String> {
            let a = pred.as_u64().ok_or("missing prediction")?;
            let b = measured.as_u64().filter(|n| *n > 0).ok_or("missing measurement")?;
            let error = a as f64 / b as f64 - 1.0;
            let flag = if error.abs() > LIMIT { " outside target" } else { "" };
            let _ = writeln!(md, "| {label} | {a} | {b} | {:+.2}%{flag} |", 100.0 * error);
            Ok(())
        };
        let mut total = 0;
        for (key, label) in [("android_usage_events", "Event"), ("client_record_ids", "Original ID")] {
            for (field, part) in [("table_bytes", "table"), ("toast_bytes", "TOAST (included)"), ("index_bytes", "indexes")] {
                compare(&format!("{label} {part}"), &p[key][field], &m[key][field])?;
            }
            total += m[key]["table_bytes"].as_u64().ok_or("missing table")?
                + m[key]["index_bytes"].as_u64().ok_or("missing indexes")?;
        }
        compare("Combined", &p["total_bytes"], &Value::from(total))?;
        if fresh {
            let profile: UsageProfile = serde_json::from_str(input).map_err(|e| e.to_string())?;
            let mut cfg = Config::default();
            cfg.sensors.clear();
            cfg.events.retain(|e| e.layout == "android_usage_events");
            cfg.study.android_devices = profile.devices;
            cfg.study.collection_days = f64::from(profile.days);
            cfg.events[0].rows_per_device_day = f64::from(profile.events_per_day);
            let r = chronicle_capacity_model::model::evaluate_fresh(&cfg, &Coefficients::builtin())?;
            let projected = r.get("disk.records.total").ok_or("missing fresh usage total")?.value as u64;
            compare("Combined, study rate (retrospective)", &Value::from(projected), &Value::from(total))?;
            let growth = m["loaded_database_bytes"].as_u64().ok_or("missing loaded size")?
                .checked_sub(m["initial_database_bytes"].as_u64().ok_or("missing initial size")?).ok_or("negative growth")?;
            if m["total_bytes"] != total { return Err(format!("{name} relation sum differs")); }
            let _ = writeln!(md, "\nDatabase growth {growth} bytes. Insert WAL for events and IDs {} bytes.\n", m["inline_wal_bytes"]);
            continue;
        }
        let _ = writeln!(md, "\nPaired V17 size {} bytes. Observed insert WAL was {} bytes for V17 and {} for inline events plus IDs.\n", m["usage_v17"]["total_bytes"], m["v17_wal_bytes"], m["inline_wal_bytes"]);
    }
    let _ = writeln!(md, "Use these errors only for these fresh synthetic inputs. Other text distributions, compressible long values, mixed client identity schemes, late arrivals, aged data and additional studies can change page occupancy. No whole-installation, WAL or backup bound was measured.\n");
    Ok(())
}

#[test]
fn forward_predictions_are_frozen_and_scoped() {
    let mut md = String::new();
    forward_usage(&mut md).unwrap();
    assert_eq!(md.matches("study rate (retrospective)").count(), 3);
    assert!(md.contains("64512 rows") && md.contains("7168 rows") && md.contains("14400 rows"));
    assert!(!md.contains("outside target"), "{md}");
    assert!(forecast_profile(r#"{"devices":10,"days":3,"events_per_day":4,"pattern":[]}"#).is_err());
}

fn usage_comparison(md: &mut String) -> Result<(), String> {
    let replay: BTreeMap<String, UsageSize> = serde_json::from_str(include_str!("../../inputs/bench/logs/usage_inline.json"))
        .map_err(|e| e.to_string())?;
    let old = &replay["usage_v17"];
    let new = &replay["android_usage_events"];
    let held = UsageHoldout::load()?;
    // A trial --coef for the historical runs cannot change a frozen holdout prediction.
    let [repeat, events, ids] = usage_forecast(&Coefficients::builtin());
    let _ = writeln!(md, "\n## Encrypted Android usage relations\n");
    let _ = writeln!(md, "These comparisons are separate from the historical study validation counts. The [paired replay](inputs/bench/logs/usage_inline.json) uses [usage_size.sql](../../chronicle-server/src/test/docker/storage/usage_size.sql) at server revision `84370581`. Both encrypted layouts use the same synthetic UUIDv7 IDs, one stream, two receipts with the same timestamp, 100 packages and 100,002 events. The model approximates the two boundary events with ordinary rows.\n");
    let _ = writeln!(md, "| Case | Table B | Of which TOAST B | Index B | Total B | B/event | Table forecast B | Index forecast B |");
    let _ = writeln!(md, "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |");
    let mut row = |name: &str, size: &UsageSize, rows: u64, pred: Option<(u64, u64)>| -> Result<(), String> {
        if size.table_bytes + size.index_bytes != size.total_bytes || (size.total_bytes as f64 / rows as f64 - size.bytes_per_event).abs() > 0.005 {
            return Err(format!("inconsistent measured size for {name}"));
        }
        let forecast = |p: u64, actual: u64| format!("{p} ({:+.2}%)", 100.0 * (p as f64 / actual as f64 - 1.0));
        let values = pred.map_or_else(|| "— | —".into(), |(t, i)| format!("{} | {}", forecast(t, size.table_bytes), forecast(i, size.index_bytes)));
        let toast = size.toast_bytes.map_or_else(|| "—".into(), |n| n.to_string());
        let _ = writeln!(md, "| {name} | {} | {toast} | {} | {} | {:.2} | {values} |", size.table_bytes, size.index_bytes, size.total_bytes, size.bytes_per_event);
        Ok(())
    };
    row("Replay V17", old, 100002, None)?;
    row("Replay inline", new, 100002, Some(repeat))?;
    row("Calibration V17", &held.usage_v17, 59100, None)?;
    row("Calibration inline events", &held.android_usage_events, 59100, Some(events))?;
    row("Calibration original IDs", &held.client_record_ids, 59100, Some(ids))?;
    let e = &held.android_usage_events;
    let a = &held.client_record_ids;
    let total = e.total_bytes + a.total_bytes;
    row("Calibration inline including IDs", &UsageSize {
        table_bytes: e.table_bytes + a.table_bytes,
        index_bytes: e.index_bytes + a.index_bytes,
        total_bytes: total,
        bytes_per_event: total as f64 / 59100.0,
        toast_bytes: e.toast_bytes.zip(a.toast_bytes).map(|(x,y)| x+y),
    }, 59100, Some((events.0 + ids.0, events.1 + ids.1)))?;
    let saving = |a: u64, b: u64| 100.0 * (1.0 - b as f64 / a as f64);
    let _ = writeln!(md, "\nThe paired replay saved {:.1}% on the event relation alone, including an {:.1}% reduction in its indexes. It excludes the original ID table, which accounts for {:.1}% of the combined calibration size.\n", saving(old.total_bytes, new.total_bytes), saving(old.index_bytes, new.index_bytes), 100.0 * a.total_bytes as f64 / total as f64);
    let predicted = events.0 + events.1 + ids.0 + ids.1;
    let _ = writeln!(md, "The [independent workload](driver/usage_holdout.sql) has 10 streams × 30 days × 197 events, one receipt per device-day. Every fourth activity is null. Every fifth label is 135 UTF-8 bytes. All 59,100 original UUID strings survive the join. Events plus original IDs used {total} bytes, {:.1}% smaller than their paired V17 layout. The model replay estimated {predicted} bytes ({:+.3}%).\n", saving(held.usage_v17.total_bytes, total), 100.0 * (predicted as f64 / total as f64 - 1.0));
    let _ = writeln!(md, "Reproduce the [paired capture](inputs/bench/logs/usage_holdout.json) with `cap -m 2G bash driver/usage_holdout.sh` from the crate root. Both layouts ran on Percona 19.0.1 with pg_tde 2.3 and zstd WAL. Autovacuum was off. Sizes follow VACUUM. Insert WAL after separate checkpoints measured {} bytes for the V17 fixture and {} for inline events plus IDs. Synchronized timestamps and fixed UUIDv7 suffixes yield 5,910 distinct internal IDs across ten streams. Text follows a repeating 197-event pattern. These are cluster log position deltas for synthetic bulk inserts, without a WAL forecast.\n", held.v17_wal_bytes, held.inline_wal_bytes);
    let _ = writeln!(md, "The calculation uses PostgreSQL tuple packing, map pages, one empty TOAST index per table and grouped UUIDv7 splits. It assumes the historical random UUID leaf fill for the original text ID index. The measurements do not tune these inputs. No range for a whole installation follows from these relations. Shared tables, archive, backups, peak restore space, aged or mixed studies and service performance remain unmeasured here.\n");
    Ok(())
}

/// Runs made as holdouts after the last change to the model and the driver (V10 and V11 on 8 Dec evening, V12 on
/// 9 Dec): no coefficient is fitted on them, but changes were since made from their residuals (FIXED, and V12's
/// first read in validation/V12-frozen.md), so they are reported as replays like V1-V9 and SOAK, not as holdouts.
const HOLDOUT: &[&str] = &["V10", "V11", "V12"];

use chronicle_capacity_model::validation::{CONTENDED_LOAD, load_at_load_start};

/// Outputs whose prediction for a run takes a value measured in that same run (RunConditions): the comparison checks
/// the rest of the formula given that value, not a prediction from the study's settings alone.
const REPLAY: &[(&str, &str)] = &[
    ("maint.repack_free_needed", "the repacked partition's bytes before the repack"),
    ("maint.repack_partition", "the repacked partition's bytes before the repack"),
    ("maint.storage_move_downtime", "the run's own copy rate (bytes / cp seconds) and the bytes it copied (the volume estimate is compared separately as disk.move_volume)"),
    ("wal.checkpoints_per_day", "the load's wall time"),
    ("wal.fpi_total", "the load's wall time and statements (checkpoint rounds), Android client session attendance when recorded, and vacuums attributable to sensor partitions (TOAST ownership requires the saved catalog map)"),
    ("wal.total", "wal.fpi_total's replayed inputs (the load's checkpoint rounds and the vacuums the run recorded), since the total includes the images"),
    ("ram.pg.idle_backends", "the idle connections the run held open while memory was sampled (run.idle_connections)"),
    ("ram.pg.typical", "the run's idle connections (run.idle_connections), as ram.pg.idle_backends"),
    ("disk.sensor.indexes", "the rows per partition, partition start times and each device's first-request share"),
    ("disk.sensor.total", "the rows per partition (index part)"),
    ("disk.database", "the rows per partition (index part)"),
    ("backup.full_copy", "the repacked partition's bytes (pgBackRest after the repack)"),
];

/// Outputs that take no value from the run themselves but are computed from replayed outputs above (Sol, 77a9714c: the
/// move volume was counted as a prediction from the configuration alone). Each names the replayed outputs it inherits.
const INHERITED: &[(&str, &str)] = &[
    ("disk.move_volume", "disk.database (the run's rows per partition) and the load's WAL in pg_wal (wal.total's replayed checkpoint rounds and vacuums)"),
    ("disk.data_disk_used", "disk.database and disk.pg_wal, as disk.move_volume"),
    ("disk.pg_wal", "wal.total's replayed checkpoint rounds and vacuums"),
];

/// Outputs whose measured side is itself computed from a run's measurement, not measured whole.
const PROJECTED: &[(&str, &str)] = &[
    ("lat.export_study_bytes", "one participant's measured CSV bytes times the devices (driver/capdrive.py), not a whole-study export"),
];

/// The marker after an output's name in the per-run tables: (replay) when the prediction takes a value from the run,
/// (projection) when the measured side is computed from one.
fn marker(k: &str) -> &'static str {
    if REPLAY.iter().any(|(o, _)| *o == k) {
        " (replay)"
    } else if INHERITED.iter().any(|(o, _)| *o == k) {
        " (inherits replayed inputs)"
    } else if PROJECTED.iter().any(|(o, _)| *o == k) {
        " (projection)"
    } else {
        ""
    }
}

/// The per-run marker, with "vacuum uncertain" where the image prediction rests on vacuum evidence whose relation or
/// time the run did not record.
fn marker_for(r: &Row) -> String {
    let m = marker(&r.key);
    if r.uncertain { format!("{} (vacuum uncertain)", m) } else { m.to_string() }
}

/// Outputs no run here can measure, with the reason.
const NOT_VALIDATED: &[(&str, &str)] = &[
    ("disk.dead", "needs erasures in closed partitions over months; the runs erase one participant and VACUUM it (maint.vacuum_after_erasure)"),
    ("disk.data_disk_used", "a sum of validated table, WAL and temp outputs plus the input fixed_disk_gb"),
    ("disk.data_disk_free", "input disk size minus disk.data_disk_used"),
    ("disk.data_disk_free_after_reserve", "arithmetic on validated outputs"),
    ("disk.monitoring", "VictoriaMetrics formula from its sizing guide; the monitoring overlay is not run here"),
    ("backup.per_location", "retention over 15 days, 5 weeks and 4 months needs daily backups over months (MQ41, MQ43); one full copy is validated (backup.full_copy)"),
    ("backup.all_locations", "backup.per_location x locations"),
    ("backup.per_location_after_expire", "as backup.per_location; tests/results.rs backup30_engines compares it with item 41's day 30 for today's scheme, option A and pgBackRest"),
    ("upload.sensor_requests_per_upload", "arithmetic on the study inputs and the wire size coefficients"),
    ("disk.restore_drill_scratch", "equal to disk.database"),
    ("disk.pre_update_dump", "the pg_dump formula of backup.full_copy (pg_dump engines), validated there"),
    ("maint.repacks_in_study", "arithmetic on the study inputs"),
    ("cpu.read_core_s_per_day", "workload rates x the validated latencies"),
    ("ram.backend_xmx_share", "settings"),
    ("disk.repack_reserve", "same quantity as maint.repack_free_needed"),
    ("backup.disk_free", "input disk size minus backup.per_location"),
    ("net.upload_per_android_device_day", "the record part needs the client's record messages (MQ30); the sensor part is validated (net.sensor_upload_per_device_day)"),
    ("net.server_ingress_per_day", "as net.upload_per_android_device_day"),
    ("net.upload_per_ios_device_day", "the record part needs the client's record messages (MQ30); no run loads iOS devices' uploads over the network"),
    ("net.records_upload_per_android_device_day", "as net.upload_per_android_device_day"),
    ("disk.records.android", "a split of disk.records.total by platform; the record tables are validated per table (disk.records.*)"),
    ("disk.records.ios", "as disk.records.android"),
    ("disk.records.empty", "as disk.records.android: the families with no devices in the study (empty tables)"),
    ("disk.lookups", "a part of disk.small (validated as a whole); the runs do not size app_components apart"),
    ("tput.peak_readings_s", "arithmetic on the study inputs (devices, Hz, upload interval)"),
    ("tput.insert_capacity_readings_s", "steady-state form of tput.load_readings_s at the pool's session count; that load rate is outside 15% in 8 of the 12 runs compared (-22% to +255%, see Outside 15%), so this output is not validated either"),
    ("tput.single_session_readings_s", "as tput.insert_capacity_readings_s at one session"),
    ("tput.headroom", "ratio of the two outputs above"),
    ("cpu.ingest_core_s_per_day", "includes JVM request handling, which is not built; its PostgreSQL part (cpu.insert_core_s_total) is outside 15% in 6 of the 12 runs compared (-55% to +31%, see Outside 15%)"),
    ("cpu.encode_core_s_per_day", "the Rust codec probe measures it directly (coefficient), there is no second measurement"),
    ("cpu.insert_core_s_per_day", "per-day form of cpu.insert_core_s_total"),
    ("cpu.peak_ingest_cores", "depends on the JVM part (not built)"),
    ("cpu.export_core_s_per_million", "decode and CSV coefficients are measured directly by the probe; their composition is validated through lat.download_week_all and lat.export_participant"),
    ("cpu.backup_core_s", "measured directly as a coefficient (container CPU during the backup)"),
    ("lat.download_week_stream_peak", "M/M/1 factor on a validated latency at a utilisation the Mac cannot reproduce under its other load"),
    ("lat.export_study", "devices x lat.export_participant (one worker)"),
    ("maint.backup_time", "a direct rate measurement (coefficient); the runs' own backups are its calibration"),
    ("maint.restore_time", "a projection of the selected engine's measured local step, with a target-write-speed floor. Logical captures time PostgreSQL importing staged archives. The coefficient names its source captures and the checks they passed. Regeneration requires successful import, source and target inventories, matching table hashes and explicit per-relation encryption. Archive retrieval, staging, verification and cutover have no measured durations here. The pgBackRest captures time only file copy into an empty volume. Service WAL replay is projected and still needs the MQ71 measurement."),
    ("maint.repack_partition", "a direct rate measurement (coefficient)"),
    ("ram.pg.peak", "a planning bound (every heavy query at 3 x work_mem, all autovacuum workers at once), not a prediction"),
    ("ram.pg.active_queries", "part of the planning bound"),
    ("ram.pg.maintenance", "settings"),
    ("ram.pg.shared_memory", "allocation from settings; the resident part is validated (ram.pg.shm_touched)"),
    ("ram.backend", "the redesigned JVM backend is not built; idle figure from docker stats of the current stack"),
    ("ram.backend_limit", "setting"),
    ("ram.web", "docker stats of the current stack at idle (coefficient)"),
    ("ram.backup_container", "docker stats of the current stack at idle (coefficient)"),
    ("ram.monitoring", "sum of the overlay's limits"),
    ("ram.total_typical", "includes the JVM backend (not built)"),
    ("ram.total_worst", "sum of limits and the planning bound"),
    ("readings_per_device_day", "arithmetic on the study inputs"),
    ("bursts_per_device_day", "arithmetic on the study inputs"),
    ("readings_total", "arithmetic on the study inputs"),
    ("wal.per_day", "per-day form of wal.total"),
    ("wal.per_reading", "per-reading form of wal.total"),
    ("wal.fpi_per_day", "per-day form of wal.fpi_total"),
    ("disk.sensor.per_reading", "per-reading form of disk.sensor.total"),
    ("internal.peak_cores_share", "internal"),
    ("maint.repack_guard_data_disk", "PROPOSAL 12's policy: 0.9 x the largest partition before the rewrite without a WAL archive, 2.7 x under one; the multipliers round the measured REPACK copy and WAL factors (RESULTS.md items 38-39) on a partition 10% dead. A policy, not an estimate: the measured space is disk.repack_reserve"),
    ("maint.repack_guard_backup", "PROPOSAL 12's policy: 1.8 x the partition at each backup location under a WAL archive, the measured WAL factor with the assumed archived share (backup.wal_archive_ratio)"),
    ("upload.sensor_requests_per_device_day", "arithmetic on the study inputs (upload intervals with a burst, batching)"),
    ("payload_bytes_per_reading", "the codec's measured bytes (payload.* coefficients); the runs compare the tables that hold it (disk.sensor.*) and the network bytes (net.sensor_upload_per_device_day)"),
    // measured by the runs, but not in the regime the output is for
    ("disk.pg_wal", "the runs hold a physical replication slot over the load so that pg_walinspect can attribute every full-page image, so pg_wal keeps the whole load's WAL; steady-state pg_wal (max_wal_size and the REPACK slot) is MQ35"),
    ("disk.temp", "the output is an index build spilling past maintenance_work_mem; every run's indexes are far smaller, and the runs' REPACKs wrote 0 B of temp files (SOAK 1 MB)"),
];

/// Outputs that were more than 15% off in an earlier validation pass, and the model change that brought them in
/// (a better model or a measured coefficient; no range was widened).
const FIXED: &[(&str, &str)] = &[
    ("maint.storage_move_downtime (V10 +29%, V11 +31%, V12 +10%)", "once each run's move was replayed on the bytes it copied (Sol, db279ed1), the checksum term was 35% slow on the 1-2 GB volumes: maint.sha256_bytes_per_s was a median of 2 x bytes / time over 75-330 MB C volumes (286 MB/s), which carried sha256sum's start and file walk into the rate. The checksum time is now fitted as a fixed part plus a rate (maint.checksum_fixed_s 0.40 s, 408 MB/s, C runs only, residuals -3% to +5%), which puts the V runs' checksums within 2% except V9 (-11%) and V2 (-50%, its start also slept)"),
    ("disk.records.*", "+15% to +29%: record tables have only fixed-width columns, so PostgreSQL makes no TOAST table (the model had counted an empty TOAST index); upload_diagnostics' primary key includes upload_id (36 B items, not 28); the leaf-split simulation took a page that still held older rows of the last stream for the rightmost page"),
    ("disk.uploads", "+16% to +18%: a device sends a sensor request only in an upload interval in which a burst ended (a screen-on window of H hours spans H x 4 + 1 intervals), plus the intervals that hold an on-change burst"),
    ("disk.sensor.indexes", "-17% to +24%: the leaf-split simulation now runs on the write path's request cycle: a day of upload intervals with the screen-on window and on-change sensors, each request carrying the end of one interval and the start of the next by the device's phase, devices taking turns in phase order (not key order), each partition over its own rounds in time; checked to the page against the exact insert order of C1 and V1 (capacity-model btree-trace)"),
    ("disk.small", "-18% to -25%: the interned app rows (events[].app_components, 1,000 per device) were left out"),
    ("backup.full_copy", "+20% to +68% (pgBackRest): the repository holds the database's files uncompressed plus a fixed 24 MB (other databases, global, manifest) measured as repository minus database bytes, not a ratio; a run backs up after its maintenance phase erased one participant and repacked one partition. pg_dump also writes the interned apps (dump.lookup_bytes_per_row)"),
    ("wal.total, wal.records_total (S6b)", "+18,600%: a measured S6b run loads day rows directly (as RESULTS.md's S6b did); in service the bursts are written as burst rows and the nightly rebuild writes the day rows, and the model had multiplied day-row TOAST chunks by bursts"),
    ("net.sensor_upload_per_device_day", "+18.7% (V6): the run driver's 4th and 5th values were rolled copies of the first columns, which DEFLATE matches; they now come from another stretch of the recording"),
    ("wal.fpi_total (V9 -85%)", "autovacuum freezes every new heap and TOAST page once (autovacuum_freeze_min_age = 0); after a checkpoint that logs a full image of the page: V9's images covered 94% of its sensor heap and TOAST pages as distinct pages (10,801 images across 10,474 TOAST pages). The model counts one image per new sensor and record page in service (the default study's WAL rises from 14 to 24 GB a day), and in a run that reaches the insert-vacuum threshold, outlasts the naptime and checkpoints during its load. Loads without a checkpoint only image their start (catalog pages, FK-locked apps): not a quantity of a study, so wal.fpi_total is compared on loads with checkpoints"),
    ("wal.fpi_total (V12 -61%)", "the run rule imaged new pages on freeze only in loads over 60 s (autovacuum's naptime), but the server's start sets its wake times. V12's 31 s load had visibility-map images from a TOAST table whose owner the run did not record (11,193 main-fork images across 10,479 distinct pages). V10's 24 s load had visibility-map images from p00's heap. The replay applies MEASURE 10's rule to named relations whose vacuum it can attribute: pages created before the last checkpoint ahead of the vacuum can be imaged at the vacuum under either vacuum_freeze_min_age. The unassigned TOAST evidence has its own range below"),
    ("wal.total (V12 -16%)", "the first reading's WAL records were +3.8%. The full-page-image residual accounts for the difference in total WAL. The current replay reports the unassigned legacy TOAST images separately"),
    ("wal.fpi_total (FK locks)", "the FK checks lock interned apps in their heap: 12.5 pages imaged per device of 1,000 apps, not the 38 the relation's size with its three indexes gave (rows.lookup_heap_bytes_per_row)"),
    ("maint.storage_move_downtime (C1-C6)", "-10% to -43%: the model copied and checksummed only the database; the move copies the whole data volume (database, pg_wal, cluster files)"),
    ("lat.download_week_* (1-day runs)", "+350% to +580%: the participant-week read seven days of data in a run (or study) shorter than a week"),
    ("timing outputs compared as 0%", "the validator's 64 kB floor for small values applied to every output that was not a latency, so CPU seconds and load wall times always compared as 0% error; floors now follow the output's unit"),
    ("wal.fpi_total", "full-page images are counted per relation over the load's LSN range with pg_walinspect (pg_stat_wal also counted the setup backends' late flushes); the FK checks' KEY SHARE locks on app_components add a lock record per request and app, and an image of each locked lookup page per checkpoint"),
    ("lat.download_week_all, lat.export_participant (V6 -17%)", "the CSV cost was charged per reading whatever the values: it is now a cost per reading plus one per value (cpu.csv_ns_per_value), measured by the export probe; V6 is within 7%"),
    ("lat.download_week_stream (SOAK +27%, V3 +37%)", "the pcodec decode rate was the mean over burst sizes 150-3,000 (6.7 ns per value against 3.5-3.8 at 900-1,500); it is now interpolated at the stream's burst size (cpu.pco_*_ns_per_value.n<N>)"),
    ("maint.storage_move_downtime (V2 -37%, V4-V7 -21%)", "the driver's wait for the restarted server slept 3 s and then 1 s (a bimodal 3.3 or 4.4 s start); the move now polls SELECT 1 every 0.1 s with no settle (wait_ready), and maint.move_fixed_s is fitted only on runs that record that wait (raw.move.ready_wait); V10 and V11 are within 14%"),
    ("disk.sensor.heap, disk.sensor.toast (V10 +190%, -14%)", "the run driver makes every burst's offsets as nominal period plus jitter, also for the tablet recordings, whose payload coefficients carry the tablet's own times (2.8 kB of offsets against 3.9 kB per 1,500-reading burst): the magnetometer's bursts crossed the inline limit in the run and not in the model. Runs now predict with the driver's offsets (RunConditions::synthetic_offsets); a study keeps the recording's own times"),
    ("disk.records.* (+15% to +29% after the 5.2 frame)", "the record tables now follow PROPOSAL 5.2 (bench S52_DDL, checked against eventbytes_s52 within 15%), while every run loaded the driver's older frame; runs now predict with the driver's frame (RunConditions::record_frame)"),
    ("wal.fpi_total (V10 +29%)", "two errors: the per-checkpoint rule imaged every sensor page touched before each checkpoint as the model's simulation places rows (best-fitting free space anywhere), where PostgreSQL searches onward from the map's next slot and touches fewer old pages; the share imaged is now measured (wal.fsm_reuse.heap 0.52, wal.fsm_reuse.toast 0.64, pg_walinspect image bytes over the simulated touches in C10-lz4 and C10-zstd). And the replay counted 241 forced checkpoints (statements / 60) where the driver's first session alone issues them, 120 (statements / sessions / 60, as recorded). V10's freeze images were 0 in both model and run, so freeze was not the cause stated before. With both fixed V10 read -20% (see wal.fpi_total (item 98 per checkpoint -62%, V10 +75%) for the later state)"),
    ("wal.fpi_total (item 98 per checkpoint -62%, V10 +75%)", "Neon (90d6ef01): the per-checkpoint images were about 30 times low against item 98 and the total agreed only because the freeze term carried it. Item 98 rerun by relation (model-work/cap-mq98, pg_get_wal_block_info per checkpoint interval) put the repeat images at 8.40 MB a checkpoint (150 a burst) and 2.43 MB (1,500), mostly primary-key leaf, split and upper pages of about 2.1 kB each. Three fixes: the sensor index images take their measured size (wal.fpi_index_image_bytes.zstd, from the 150 run; since 77a9714c's re-audits a stored-over-used ratio, wal.fpi_index_image_ratio.zstd, times the page's used bytes, so a 1,500-reading primary-key leaf is priced at its fill: 2,381 B against 2,735 measured, where the fixed 2,043 B was -25%) and the other indexes and heaps their ratio by relation class from the C runs' pg_walinspect (zstd index 0.28 and heap 0.16 of a page, where pg_stat_wal's whole-load ratio, mostly catalog pages, had given 0.11 for both); a run's driver records every device in one screen-on window a day, so only that share of a run's checkpoint intervals reaches the sensor indexes; and the pages the uploads reach saturate as L (1 - exp(-n / L)) rather than min(L, n). wal.fpi_pages_per_upload refits to 1.07 (C runs' residuals -6% to +8%)"),
    ("disk.sensor.heap (V10 +22%), disk.sensor.toast (V3 -97%, V11 +456%)", "the payload tail took its spread from bursts with microsecond offsets and applied it to the larger nanosecond mean, and held z flat past the 0.995 level. The spread now uses the microsecond payload as its base and z is extrapolated past 0.005 and 0.995 in normal-quantile units; V10's heap is -7.9%"),
];

/// Why an output is still outside 15% in a run, where the cause is known and no better model was found.
const OUTSIDE_WHY: &[(&str, &str)] = &[
    ("wal.fpi_total", "V9 and V12 recorded TOAST visibility-map images without the catalog identity needed to attribute the vacuums. The separate unassigned TOAST table gives the highest possible direct vacuum-image contribution from the saved images. Attributed vacuums with missing times use the expectation over autovacuum naptime. V12 also has unequal client session lengths. The replay uses their mean attendance in its sensor-index calculation because the legacy trace does not identify individual sessions. Item 98 separately reports primary-key and retry-index evidence and remaining heap and TOAST misses under the service replay."),
    ("tput.load_wall_s", "V12 measured 31.4 s against 8.8 s at the frozen first reading. The model still shares work evenly across sessions. Two of the three sessions finished near 13 s, and session 0 issued 101 forced checkpoints. The saved sorted end times do not identify which session finished last. pg_stat_statements reports statement execution at 3–17% of load wall time. The runs did not isolate encoding, round trips, protocol and COMMIT costs, so the elapsed-time residual cannot be attributed to an individual stage."),
    ("tput.load_readings_s", "readings / tput.load_wall_s: the same cause"),
    ("disk.move_volume", "This estimate includes the database, pg_wal near the end of the load and other cluster files. The copied volume follows VACUUM and REPACK, so it includes WAL from those later phases. Post-VACUUM database and WAL totals, REPACK WAL and other cluster files account for the copied bytes within roughly 10% across these runs. This supports later WAL as a contributor. The driver records copy bytes by directory when present."),
    ("cpu.insert_core_s_total", "V12 measured 14.1 core-seconds against 6.4 at the frozen first reading. The output estimates PostgreSQL cgroup CPU including protocol, autovacuum, checkpointer and WAL activity. Measured statement execution time is elapsed time and cannot separate those CPU costs. The residuals go both ways across the runs."),
    ("disk.records.upload_diagnostics", "V8 +17% (14 pages predicted against 12) and V12 +18% (39 against 33 pages): a small table where a few pages decide the ratio; the cause is not identified"),
    ("disk.sensor.toast", "These configurations are sensitive to how many burst payloads cross the inline limit. V3 uses one 30 Hz sensor, V11 uses 25 Hz and 750 readings per burst, and V7 uses zstd level 19. The runs did not save burst sizes, so the model cannot separate the codec probe’s tail estimate from its TOAST chunk packing."),
    ("maint.vacuum_after_erasure", "SOAK (31.1 ms measured) and V11 (51.6 ms) are the only runs above the 20 ms floor. A fixed term plus heap and index pages is fitted on 11 C runs with sensor data, with residuals from -26.6% to +47.8% in the fitting data. These runs do not resolve the per-page cost. Treat this sensor VACUUM estimate as an order of magnitude."),
];

/// Values this small on both sides are compared in absolute terms, by the output's unit: 20 ms for times and CPU
/// seconds, half a checkpoint, 64 kB for bytes; rates have none. (The bytes floor had applied to every key that was
/// not lat./maint., so CPU seconds and the load's wall time, all far below 64 kB, compared as 0% error.)
fn floor_for(unit: &str, key: &str) -> f64 {
    match unit {
        "seconds" | "core_seconds" => 0.02,
        "bytes" | "bytes_per_day" => 64.0 * 1024.0,
        _ if key.starts_with("wal.checkpoints") => 0.5,
        _ => 0.0,
    }
}

struct Row {
    run: String,
    /// 1-minute load average when the run's timed load began (driver reading or sampled), when known
    load: Option<f64>,
    timing: bool,
    key: String,
    pred: f64,
    lo: f64,
    hi: f64,
    meas: f64,
    err: f64,
    /// prediction and measurement both under the floor: the comparison says nothing
    masked: bool,
    unit: String,
    /// the prediction rests on vacuum evidence whose relation or time the run did not record
    uncertain: bool,
}

fn fmt(v: f64, unit: &str) -> String {
    match unit {
        "bytes" | "bytes_per_day" => chronicle_capacity_model::report::fmt_bytes(v),
        "seconds" => chronicle_capacity_model::report::fmt_secs(v),
        _ => {
            if v.abs() >= 1e4 {
                format!("{v:.3e}")
            } else {
                format!("{v:.4}")
            }
        }
    }
}

/// The Mac's load average (1 min) at a run's start, when its timed load began and at its end, from the run's
/// `conditions` (read by capdrive.py, or `_sampled` from the runaway-guard log by diag/backfill_load.py).
/// Spearman rank correlation (average ranks for ties).
fn spearman(x: &[f64], y: &[f64]) -> f64 {
    let rank = |v: &[f64]| -> Vec<f64> {
        let mut idx: Vec<usize> = (0..v.len()).collect();
        idx.sort_by(|&a, &b| v[a].partial_cmp(&v[b]).unwrap());
        let mut r = vec![0.0; v.len()];
        let mut i = 0;
        while i < idx.len() {
            let mut j = i;
            while j + 1 < idx.len() && v[idx[j + 1]] == v[idx[i]] {
                j += 1;
            }
            for k in i..=j {
                r[idx[k]] = (i + j) as f64 / 2.0;
            }
            i = j + 1;
        }
        r
    };
    let (rx, ry) = (rank(x), rank(y));
    let n = x.len() as f64;
    let (mx, my) = (rx.iter().sum::<f64>() / n, ry.iter().sum::<f64>() / n);
    let cov: f64 = rx.iter().zip(&ry).map(|(a, b)| (a - mx) * (b - my)).sum();
    let vx: f64 = rx.iter().map(|a| (a - mx).powi(2)).sum();
    let vy: f64 = ry.iter().map(|b| (b - my).powi(2)).sum();
    if vx == 0.0 || vy == 0.0 { 0.0 } else { cov / (vx * vy).sqrt() }
}

fn load_text(v: &Value) -> String {
    let c = &v["conditions"];
    let one = |k: &str| -> Option<String> {
        if let Some(a) = c[format!("loadavg_{k}")].as_array() {
            return a.first().and_then(Value::as_f64).map(|x| format!("{x:.0}"));
        }
        c[format!("loadavg_{k}_sampled")]["load"].as_array().and_then(|a| a.first()).and_then(Value::as_f64).map(|x| format!("{x:.0}*"))
    };
    let parts: Vec<String> = ["start", "load_start", "end"].iter().map(|k| one(k).unwrap_or_else(|| "–".into())).collect();
    parts.join(" / ")
}

pub fn run(runs_dir: &str, out_md: &str, out_status: &str) -> Result<(), String> {
    if runs_dir.is_empty() {
        return Err("validate --runs DIR [--out-md FILE] [--out-status FILE] [--coef FILE]".into());
    }
    let coef_path = std::env::args().collect::<Vec<_>>().windows(2).find(|w| w[0] == "--coef").map(|w| w[1].clone()).unwrap_or_else(|| "data/coefficients.toml".into());
    // calibration runs can be compared too (in-sample, for diagnosis): --prefix C
    let prefixes: Vec<String> = std::env::args().collect::<Vec<_>>().windows(2).find(|w| w[0] == "--prefix").map(|w| w[1].split(',').map(str::to_string).collect()).unwrap_or_else(|| vec!["V".into(), "SOAK".into()]);
    let coef = Coefficients::from_toml(&std::fs::read_to_string(&coef_path).map_err(|e| format!("{coef_path}: {e}"))?)?;
    // runs set aside (calib/contended: the first, contended attempt of a rerun run): --also DIR, repeatable; they are
    // listed as NAME (DIR's name)
    let argv: Vec<String> = std::env::args().collect();
    let mut dirs: Vec<(String, String)> = vec![(runs_dir.to_string(), String::new())];
    for w in argv.windows(2).filter(|w| w[0] == "--also") {
        let label = std::path::Path::new(&w[1]).file_name().map(|f| f.to_string_lossy().to_string()).unwrap_or_default();
        dirs.push((w[1].clone(), label));
    }
    let mut names: Vec<(String, String, String)> = Vec::new(); // (dir, file name, shown name)
    for (dir, label) in &dirs {
        for e in std::fs::read_dir(dir).map_err(|e| format!("{dir}: {e}"))? {
            // an unreadable entry fails the run list rather than dropping a run (Sol, 90d6ef01)
            let e = e.map_err(|e| format!("{dir}: {e}"))?;
            let n = e.file_name().to_string_lossy().to_string();
            if prefixes.iter().any(|p| n.starts_with(p.as_str())) && e.path().join("result.json").exists() {
                let shown = if label.is_empty() { n.clone() } else { format!("{n} ({label})") };
                names.push((dir.clone(), n, shown));
            }
        }
    }
    names.sort_by(|a, b| a.2.cmp(&b.2));
    let mut rows: Vec<Row> = Vec::new();
    #[allow(clippy::type_complexity)]
    let mut vac_rows: Vec<(String, &str, f64, f64, f64, String, bool)> = Vec::new();
    let mut unassigned_toast_rows = Vec::new();
    let mut run_desc: Vec<(String, String, bool, String)> = Vec::new();
    for (dir, file, name) in &names {
        let s = std::fs::read_to_string(format!("{dir}/{file}/result.json")).map_err(|e| format!("{name}: result.json: {e}"))?;
        let v: Value = chronicle_capacity_model::validation::parse_result(&s).map_err(|e| format!("{name}: {e}"))?;
        let cfg: Config = serde_json::from_value(v["config"].clone()).map_err(|e| format!("{name}: config: {e}"))?;
        run_desc.push((name.clone(), v["description"].as_str().unwrap_or("").to_string(), v["timed"].as_bool().unwrap_or(false), load_text(&v)));
        let rep = evaluate(&cfg, &coef);
        let by: BTreeMap<&str, &chronicle_capacity_model::report::Out> = rep.outputs.iter().map(|o| (o.key.as_str(), o)).collect();
        if (dir.is_empty() || dir == runs_dir) && let Some(toast) = v["unassigned_toast_fpi"].as_object() {
            for (relation, bytes) in toast {
                unassigned_toast_rows.push((name.clone(), relation.clone(), bytes.as_u64()));
            }
        }
        // the same run predicted without the vacuums its record shows (Sol, 90d6ef01: compare the replay with a
        // prediction made without observed vacuum outcomes)
        let uncertain = cfg.run.as_ref().is_some_and(|r| r.vacuum_evidence_uncertain);
        // (the runs themselves, not set-aside timing attempts; and only where the vacuums change the prediction)
        if let Some(r) = cfg.run.as_ref().filter(|r| (dir.is_empty() || dir == runs_dir) && r.vacuumed_heap.iter().chain(r.vacuumed_toast.iter()).any(|b| *b)) {
            let mut bare = cfg.clone();
            if let Some(br) = bare.run.as_mut() {
                br.vacuumed_heap = vec![false; r.vacuumed_heap.len()];
                br.vacuumed_toast = vec![false; r.vacuumed_toast.len()];
            }
            let b = evaluate(&bare, &coef);
            let g = |rep: &chronicle_capacity_model::report::Report, k: &str| rep.get(k).map(|o| o.value).unwrap_or(f64::NAN);
            let vac: Vec<String> = (0..r.vacuumed_heap.len()).flat_map(|p| {
                let at = |a: &[Option<f64>]| a.get(p).copied().flatten().map(|f| format!(" at {:.0}% of the load", 100.0 * f)).unwrap_or_else(|| " (time not recorded)".into());
                [(r.vacuumed_heap[p], format!("p{p:02} heap{}", at(&r.vacuum_at_heap))), (r.vacuumed_toast.get(p).copied().unwrap_or(false), format!("p{p:02} TOAST{}", at(&r.vacuum_at_toast)))]
            }).filter(|x| x.0).map(|x| x.1).collect();
            for k in ["wal.fpi_total", "wal.total"] {
                if let Some(m) = v["measured"][k].as_f64().filter(|_| (g(&rep, "wal.fpi_total") - g(&b, "wal.fpi_total")).abs() > 1.0) {
                    vac_rows.push((name.clone(), k, g(&rep, k), g(&b, k), m, vac.join(", "), uncertain));
                }
            }
        }
        let timed = v["timed"].as_bool().unwrap_or(false);
        let load = load_at_load_start(&v);
        let exact_repack = v["raw"]["repack"].get("size_after").is_some();
        if let Some(m) = v["measured"].as_object() {
            for (k, mv) in m {
                if !timed && chronicle_capacity_model::validation::is_timing_key(k) {
                    continue;
                }
                // a set-aside attempt (--also) repeats its run's configuration: its bytes, WAL and memory are the
                // run's; only its timings, made at another load, are compared
                if !dir.is_empty() && dir != runs_dir && !chronicle_capacity_model::validation::is_timing_key(k) {
                    continue;
                }
                // full-page images: in a load without a checkpoint they are the run's start (catalog pages the DDL
                // left without hint bits, the FK-locked interned apps) and not a quantity of a study; the output's
                // regime is a load with checkpoints (forced in C5 and V9, or timed)
                if k == "wal.fpi_total" {
                    let ck = v["run"]["checkpoints"]["done"].as_f64().unwrap_or(0.0) + v["run"]["checkpoints"]["timed"].as_f64().unwrap_or(0.0);
                    let forced = v["config"]["run"]["forced_checkpoint_every"].as_f64().unwrap_or(0.0);
                    if ck <= 0.0 && forced <= 0.0 {
                        continue;
                    }
                }
                if k == "maint.repack_free_needed" && !exact_repack {
                    continue; // a sampled peak from before the driver measured the copy exactly
                }
                // the storage move: only runs whose driver polled for readiness (before, wait_ready() slept 3 s and
                // 1 s between tries, and a du ran inside the downtime window)
                if k == "maint.storage_move_downtime" && v["raw"]["move"].get("ready_wait").is_none() {
                    continue;
                }
                // checkpoints a run forces every N statements are an input (the model computes statements / N):
                // only checkpoints by timeout or WAL size are compared
                if k == "wal.checkpoints_per_day" && v["config"]["run"]["forced_checkpoint_every"].as_f64().unwrap_or(0.0) > 0.0 {
                    continue;
                }
                if NOT_VALIDATED.iter().any(|(n, _)| n == k) {
                    continue;
                }
                let (Some(meas), Some(o)) = (mv.as_f64(), by.get(k.as_str())) else { continue };
                let unit = serde_json::to_value(o.unit).ok().and_then(|u| u.as_str().map(str::to_string)).unwrap_or_default();
                let fl = floor_for(&unit, k);
                let masked = meas.abs() < fl && o.value.abs() < fl;
                let err = if masked { 0.0 } else { (o.value - meas) / meas.abs().max(fl) };
                rows.push(Row {
                    run: name.clone(),
                    load,
                    timing: chronicle_capacity_model::validation::is_timing_key(k),
                    key: k.clone(),
                    pred: o.value,
                    lo: o.lo,
                    hi: o.hi,
                    meas,
                    err,
                    masked,
                    unit: serde_json::to_value(o.unit).ok().and_then(|u| u.as_str().map(str::to_string)).unwrap_or_default(),
                    uncertain: uncertain && (k == "wal.fpi_total" || k == "wal.total"),
                });
            }
        }
    }
    // per output: worst error across runs
    let mut per: BTreeMap<String, Vec<&Row>> = BTreeMap::new();
    for r in &rows {
        per.entry(r.key.clone()).or_default().push(r);
    }
    let mut status: BTreeMap<String, String> = BTreeMap::new();
    let mut md = String::new();
    let _ = writeln!(md, "# Capacity model validation\n");
    let _ = writeln!(md, "**Historical study reports.** The {} comparisons from the original driver use app lookups. They cannot size a whole installation using inline Android usage. See the [Android usage forecasts](#forward-usage-forecasts) and [iOS Screen Time estimates](#ios-screen-time-storage) for fresh studies.\n", rows.len());
    let mut inputs = format!("--runs {runs_dir}");
    for option in argv.windows(2).filter(|w| matches!(w[0].as_str(), "--also" | "--prefix" | "--notes")) {
        let _ = write!(inputs, " {} {}", option[0], option[1]);
    }
    let _ = writeln!(md, "Generated by `capacity-model validate {inputs}` with `{coef_path}` ({}). Do not edit by hand.\n", coef.generated);
    let _ = writeln!(md, "Each validation run loads a study through the proposed write path on its own PostgreSQL 19.0.1 + pg_tde 2.3.0 container (`driver/capdrive.py`), measures it, and is predicted by the model from the same configuration. Calibration runs (C*) produced the coefficients and are not used here. Error = (predicted - measured) / measured; the limit is {:.0}%. Values too small to compare as a ratio use an absolute floor: when the prediction and the measurement are both under it the comparison is not made (marked \"under the floor, not compared\" and left out of every count), otherwise the difference is divided by the larger of the measurement and the floor. The floors are 20 ms for seconds and core-seconds (so sub-20-ms latencies such as `lat.dashboard`, about 0.5 ms, and most single-stream reads and per-participant VACUUMs are not compared), 64 kB for bytes and half a checkpoint for checkpoint counts.\n", LIMIT * 100.0);
    let _ = writeln!(md, "**Scope.** Every run here was loaded by the same driver (driver/capdrive.py) on this Mac (Apple M3 Ultra, PostgreSQL 19.0.1 + pg_tde 2.3.0 in OrbStack), with the HAPT recordings and, from the 8 Dec evening runs, the tablet's recordings. The largest run (V11) holds about 2 GB; the default study is about 200 times larger. A \"within 15%\" here confirms the page, TOAST, index, WAL and timing arithmetic on these loads; it does not test payloads of recordings not used here (a carried phone, MEASURE-QUEUE item 5), 1 GB segment files, months of partitions, erasures in closed partitions, or the backend's request handling (not built).\n");
    let _ = writeln!(md, "**Replays.** Some predictions take a value the run itself measured (the repacked partition's size, the copy rate, the load's wall time, the rows per partition); those outputs say so in their status, and the comparison checks the formula given that value:\n");
    for (k, w) in REPLAY {
        let _ = writeln!(md, "- `{k}`: {w}");
    }
    let _ = writeln!(md);
    let _ = writeln!(md, "## Historical driver runs\n");
    let _ = writeln!(md, "Load is the Mac's 1-minute load average (32 logical cores) at the run's start / when its timed load began / at its end; `*` marks a runaway-guard sample (every 15 min) nearest that time, for runs from before the driver read it itself.\n");
    let _ = writeln!(md, "| Run | What it loads | Timed | Load |");
    let _ = writeln!(md, "|---|---|---|---|");
    for (n, d, t, l) in &run_desc {
        let tag = if HOLDOUT.contains(&n.as_str()) { " **(made as holdout, now replay)**" } else { "" };
        let _ = writeln!(md, "| {n}{tag} | {d} | {} | {l} |", if *t { "yes" } else { "no" });
    }
    let _ = writeln!(md, "\nNo coefficient is fitted on any run in this table. The fixes listed under \"Outputs fixed during validation\" were found from the residuals of V1-V9 and SOAK, so those runs are in-sample for the model's structure. {} were made as holdouts after the last change of the evening of 8 Dec, and are replays now, not holdouts: their first reading (52 of 64 comparisons within 15%; that table was not saved, only its count and the misses quoted here) led to two changes in how a run is predicted, the driver's synthetic offsets on tablet recordings (V10's sensor heap had read +190%, its TOAST -14%) and the driver's record frame (Screen Time +16% to +17%, upload diagnostics +12% to +24%). The offsets change the payload bytes behind every storage, WAL, load-time, insert-CPU and backup prediction, and the frame the record and database totals and the backups, so no output of V10 or V11 is out of sample; later changes (the per-checkpoint image share, the payload tail, block incrementals) were also made after they were read. V12 was made after the model of commit fa905549 and read once against it: 23 of 31 comparisons within 15% (validation/V12-frozen.md, kept as read; the misses: load wall time -72%, readings/s +255%, insert CPU -55%, full-page images -63%, WAL -16%, the REPACK peak -48%, storage move -21%, upload diagnostics +18%). That reading found two more driver conditions, now applied to every run: the first session, which issues the forced checkpoints, loads ceil(devices / sessions) of the devices (4 of 10 in V12: 101 checkpoints, not 84), and the driver runs REPACK (CONCURRENTLY) whatever the configuration records (V12 recorded pg_repack). With them V12 is a replay too.", HOLDOUT[..2].join(" and "));
    // the calibration runs the coefficients came from, with the same conditions
    let mut cal: Vec<String> = std::fs::read_dir(runs_dir).map_err(|e| e.to_string())?
        .map(|e| e.map(|e| e.file_name().to_string_lossy().to_string()).map_err(|e| format!("{runs_dir}: {e}")))
        .collect::<Result<Vec<_>, _>>()?.into_iter().filter(|n| n.starts_with('C')).collect();
    cal.sort();
    if !cal.is_empty() {
        let _ = writeln!(md, "\nCalibration runs (they produced the coefficients and are not compared here):\n");
        let _ = writeln!(md, "| Run | What it loads | Timed | Load |");
        let _ = writeln!(md, "|---|---|---|---|");
        for n in &cal {
            let Ok(s) = std::fs::read_to_string(format!("{runs_dir}/{n}/result.json")) else { continue };
            let v = chronicle_capacity_model::validation::parse_result(&s).map_err(|e| format!("{n}: {e}"))?;
            let _ = writeln!(md, "| {n} | {} | {} | {} |", v["description"].as_str().unwrap_or(""), if v["timed"].as_bool().unwrap_or(false) { "yes" } else { "no" }, load_text(&v));
        }
    }
    usage_comparison(&mut md)?;
    forward_usage(&mut md)?;
    let _ = writeln!(md, "## iOS Screen Time storage\n");
    let _ = writeln!(md, "Run `capacity-model report studies/default-ios.toml --fresh --json` for the iOS study. The [encrypted PG19 measurements](inputs/bench/logs/ios-screen-time.json) cover `ios_screen_time_captures` and one `client_record_ids` row per capture. The 200-device, 30-day calibration recorded 28,300,500 captures. Each relation scales its heap forks and indexes separately by row count, rounds each up to an 8 KiB page and adds one empty TOAST index page. The low and high estimates take the smaller and larger component rates across that calibration and the 2-device, 2-day run. These synthetic runs measure sensitivity to workload size. The full repeat was a replication.\n");
    let _ = writeln!(md, "`capacity-model preflight STUDY.toml FREE_BYTES` reports the high estimate for captures and their IDs as `screen_time_bytes`. Mixed studies combine both platforms’ ID rows in one table and charge its TOAST page once, to Android. The Android share is included in `inline_usage_bytes`. The range gives no upper bound on disk needs. Whole-study WAL still uses generic record assumptions. Backups and recovery peaks remain unvalidated.\n");
    let _ = writeln!(md, "The fresh report adds `wal.ios_screen_time_insert_total` for a single study of 10–200 iPhones collecting together for 30 days, with hourly uploads, 37,734 captures per eight device-days, no other active records and no extra indexes. The comparison requires encrypted zstd WAL, replica level and full-page writes. It interpolates bytes per row between the [10-device measurement](validation/ios-10x30-backup.json) and the [200-device SQL comparison](../../docs/handoff/storage-resume-2026-12-13.md#251-sql-comparison). The fixture loads one batch per day. Its insert deltas include full-page images and exclude setup, uploads and commits. The estimate uses the fixture’s checkpoint behavior and gives no occupancy or uncertainty bound. It leaves study totals and preflight unchanged. For 50–200 devices using pg_dump with restic in this fixture, `wal.ios_screen_time_backup_total` estimates cumulative WAL for one encrypted backup and verification by interpolating bytes per device between the [50-device](validation/ios-50x30-backup.json) and [200-device](validation/ios-200x30-backup.json) measurements. The [80-device forecast](validation/ios-80x30-backup.md) missed by 0.86%. The [original 100-device miss](validation/ios-100x30-backup.md) prompted this revision and remains a miss. This figure does not predict peak disk space or repeated backups.\n");
    // notes written beside the runs (machine state, restarts, which runs the timing fit used): --notes FILE
    if let Some(p) = std::env::args().collect::<Vec<_>>().windows(2).find(|w| w[0] == "--notes").map(|w| w[1].clone()) {
        let notes = std::fs::read_to_string(&p).map_err(|e| format!("{p}: {e}"))?;
        let _ = writeln!(md, "\n{}", notes.trim_end());
    }
    let _ = writeln!(md, "\n## Summary by output\n");
    let _ = writeln!(md, "| Output | Runs | Worst error | Within {:.0}% |", LIMIT * 100.0);
    let _ = writeln!(md, "|---|---:|---:|---|");
    let mut within = 0;
    let mut over = Vec::new();
    let mut floor_only: Vec<String> = Vec::new();
    let contended = |r: &Row| r.timing && r.load.is_some_and(|l| l > CONTENDED_LOAD);
    for (k, all) in &per {
        // timings: the uncontended runs decide; the contended ones are shown apart (below)
        let unc: Vec<&Row> = all.iter().copied().filter(|r| !contended(r)).collect();
        let rs_all: Vec<&Row> = if unc.is_empty() { all.clone() } else { unc };
        // a run whose prediction and measurement are both under the floor compares nothing; an output with no
        // other run is not validated
        let masked: Vec<&str> = rs_all.iter().filter(|r| r.masked).map(|r| r.run.as_str()).collect();
        let rs: Vec<&Row> = rs_all.iter().copied().filter(|r| !r.masked).collect();
        if rs.is_empty() {
            let _ = writeln!(md, "| `{k}` | 0 of {} | – | not validated |", rs_all.len());
            let fl = floor_for(&rs_all[0].unit, k);
            status.insert(k.clone(), format!("not validated: in every run ({}) the prediction and the measurement are both under the comparison floor ({})", masked.join(", "), fmt(fl, &rs_all[0].unit)));
            floor_only.push(k.clone());
            continue;
        }
        let masked_note = if masked.is_empty() { String::new() } else { format!("; under the floor, not compared: {}", masked.join(", ")) };
        let worst = rs.iter().map(|r| r.err).fold(0.0f64, |a, e| if e.abs() > a.abs() { e } else { a });
        let ok = rs.iter().all(|r| r.err.abs() <= LIMIT) && !rs.iter().all(|r| contended(r));
        let names: Vec<&str> = rs.iter().map(|r| r.run.as_str()).collect();
        let _ = writeln!(md, "| `{k}` | {} | {:+.1}% | {} |", rs.len(), 100.0 * worst, if ok { "yes" } else { "**no**" });
        if ok {
            within += 1;
            let replay = REPLAY.iter().find(|(o, _)| o == k).map(|(_, w)| format!("; replay: the prediction takes {w} from the run itself")).unwrap_or_default()
                + &INHERITED.iter().find(|(o, _)| o == k).map(|(_, w)| format!("; computed from replayed outputs: {w}")).unwrap_or_default()
                + &PROJECTED.iter().find(|(o, _)| o == k).map(|(_, w)| format!("; the measured side is a projection: {w}")).unwrap_or_default();
            status.insert(k.clone(), format!("validated: within {:.0}% in {} runs ({}), worst {:+.1}%{masked_note}{replay}", LIMIT * 100.0, rs.len(), names.join(", "), 100.0 * worst));
        } else {
            over.push(k.clone());
            let bad: Vec<String> = rs.iter().filter(|r| r.err.abs() > LIMIT).map(|r| format!("{} {:+.0}%", r.run, 100.0 * r.err)).collect();
            let why = OUTSIDE_WHY.iter().find(|(o, _)| o == k).map(|(_, w)| format!(" ({w})")).unwrap_or_default();
            let replay = REPLAY.iter().find(|(o, _)| o == k).map(|(_, w)| format!("; replay: the prediction takes {w} from the run itself")).unwrap_or_default()
                + &INHERITED.iter().find(|(o, _)| o == k).map(|(_, w)| format!("; computed from replayed outputs: {w}")).unwrap_or_default()
                + &PROJECTED.iter().find(|(o, _)| o == k).map(|(_, w)| format!("; the measured side is a projection: {w}")).unwrap_or_default();
            status.insert(k.clone(), format!("outside {:.0}%: {}{why}{masked_note}{replay}", LIMIT * 100.0, bad.join(", ")));
        }
    }
    let _ = writeln!(md, "\n{within} outputs within {:.0}% in every run compared; {} outside: {}. Not validated because every run fell under the comparison floor: {}.\n", LIMIT * 100.0, over.len(), if over.is_empty() { "none".into() } else { over.join(", ") }, if floor_only.is_empty() { "none".into() } else { floor_only.join(", ") });
    {
        // four buckets (Sol, 77a9714c): predictions from the configuration alone; outputs computed from replayed ones;
        // replays (the prediction takes a value the run measured); projections (the measured side is computed)
        let cmp: Vec<&Row> = rows.iter().filter(|r| !r.masked).collect();
        let in_list = |l: &[(&str, &str)], k: &str| l.iter().any(|(o, _)| *o == k);
        let bucket = |r: &Row| if in_list(REPLAY, &r.key) { 2 } else if in_list(PROJECTED, &r.key) { 3 } else if in_list(INHERITED, &r.key) { 1 } else { 0 };
        let count = |b: usize| (cmp.iter().filter(|r| bucket(r) == b).count(), cmp.iter().filter(|r| bucket(r) == b && r.err.abs() <= LIMIT).count());
        let (cfg_n, cfg_ok) = count(0);
        let (inh_n, inh_ok) = count(1);
        let (rep_n, rep_ok) = count(2);
        let (pro_n, pro_ok) = count(3);
        let _ = writeln!(md, "Of the {} comparisons above the floors, {cfg_n} predict from the run's configuration alone ({cfg_ok} within {:.0}%); {inh_n} are computed from replayed outputs ({inh_ok} within); {rep_n} take a value the run measured (replays, marked so in the per-run tables; {rep_ok} within); and {pro_n} compare with a measured side that is itself a projection ({pro_ok} within). The first group describes how the prediction was made. A strict holdout also requires that the run was unused during model development. These runs informed development, with V12's original holdout reading preserved separately.\n",
            cmp.len(), LIMIT * 100.0);
    }
    if !vac_rows.is_empty() {
        let _ = writeln!(md, "## Full-page images with and without the vacuums a run recorded\n");
        let _ = writeln!(md, "The replay uses vacuums attributable to named sensor partitions. The second prediction removes those vacuums. A run is marked uncertain if the record omits vacuum times or contains unassigned TOAST evidence. For an attributed vacuum with no recorded time, the model uses the expectation over autovacuum's naptime.\n");
        let _ = writeln!(md, "| Run | Output | Attributed vacuums | With them | Without | Measured | Error with / without |");
        let _ = writeln!(md, "|---|---|---|---:|---:|---:|---|");
        for (run, k, with, without, m, vac, unc) in &vac_rows {
            let u = "bytes";
            let _ = writeln!(md, "| {run}{} | `{k}` | {vac} | {} | {} | {} | {:+.1}% / {:+.1}% |", if *unc { " (uncertain)" } else { "" }, fmt(*with, u), fmt(*without, u), fmt(*m, u), 100.0 * (with - m) / m, 100.0 * (without - m) / m);
        }
        let _ = writeln!(md);
    }
    if !unassigned_toast_rows.is_empty() {
        let _ = writeln!(md, "## Unassigned TOAST vacuum evidence\n");
        let _ = writeln!(md, "The legacy WAL records visibility-map images for these TOAST relations. The replay leaves their partition assignment open because the saved result lacks catalog identity. The possible direct vacuum-image contribution runs from zero to all captured image bytes for that TOAST relation, which also include other activity such as inserts. This range covers image bytes in full-page images and total WAL.\n");
        let _ = writeln!(md, "| Run | Unassigned TOAST relation | Possible direct vacuum-image bytes |");
        let _ = writeln!(md, "|---|---|---:|");
        for (run, relation, bytes) in &unassigned_toast_rows {
            let range = bytes.map(|b| format!("0–{}", fmt(b as f64, "bytes"))).unwrap_or_else(|| "Image size unavailable".into());
            let _ = writeln!(md, "| {run} | `{relation}` | {range} |");
        }
        let _ = writeln!(md);
    }
    if !over.is_empty() {
        let _ = writeln!(md, "## Outside {:.0}%\n", LIMIT * 100.0);
        for k in &over {
            let _ = writeln!(md, "- `{k}`: {}", status.get(k).cloned().unwrap_or_default());
        }
        let _ = writeln!(md);
    }
    // timings: uncontended against contended runs, and whether the error tracks the load
    let timing_keys: Vec<&String> = per.keys().filter(|k| chronicle_capacity_model::validation::is_timing_key(k)).collect();
    if !timing_keys.is_empty() {
        let _ = writeln!(md, "## Timing outputs: uncontended and contended runs\n");
        let _ = writeln!(md, "A run is contended when the Mac's 1-minute load average was above {CONTENDED_LOAD:.0} (two per logical core) when its timed load began, when it ended or when the run ended (the highest of these is the load shown); only uncontended runs decide \"within {:.0}%\" above. Each contended validation run was rerun once; a rerun that was contended again is kept and labelled with its load.\n", LIMIT * 100.0);
        let _ = writeln!(md, "| Output | Uncontended: runs, error range | Contended: runs (load), error range |");
        let _ = writeln!(md, "|---|---|---|");
        let span = |rs: &[&Row]| -> String {
            if rs.is_empty() {
                return "–".into();
            }
            let lo = rs.iter().map(|r| r.err).fold(f64::INFINITY, f64::min);
            let hi = rs.iter().map(|r| r.err).fold(f64::NEG_INFINITY, f64::max);
            format!("{:+.1}% to {:+.1}%", 100.0 * lo, 100.0 * hi)
        };
        for k in &timing_keys {
            let rs = &per[*k];
            let u: Vec<&Row> = rs.iter().copied().filter(|r| !contended(r)).collect();
            let c: Vec<&Row> = rs.iter().copied().filter(|r| contended(r)).collect();
            let un: Vec<String> = u.iter().map(|r| r.run.clone()).collect();
            let cn: Vec<String> = c.iter().map(|r| format!("{} ({:.0})", r.run, r.load.unwrap_or(0.0))).collect();
            let _ = writeln!(md, "| `{k}` | {}: {} | {}: {} |", un.join(", "), span(&u), if cn.is_empty() { "none".into() } else { cn.join(", ") }, span(&c));
        }
        let with_load: Vec<&Row> = rows.iter().filter(|r| r.timing && r.load.is_some()).collect();
        let _ = writeln!(md);
        if with_load.len() >= 6 {
            let x: Vec<f64> = with_load.iter().map(|r| r.load.unwrap()).collect();
            let y: Vec<f64> = with_load.iter().map(|r| r.err).collect();
            let rho = spearman(&x, &y);
            let ya: Vec<f64> = with_load.iter().map(|r| r.err.abs()).collect();
            let rho_abs = spearman(&x, &ya);
            let verdict = |r: f64| if r.abs() >= 0.5 { "tracks the load" } else if r.abs() >= 0.3 { "tracks the load weakly" } else { "does not track the load" };
            let _ = writeln!(md, "Across all {} timing comparisons that carry a load reading, the Spearman rank correlation of the error with the load is {rho:+.2} (signed error; negative means the measured time grows with the load) and {rho_abs:+.2} for the error's size: the timing error {}.", with_load.len(), verdict(rho_abs));
            for k in &timing_keys {
                let rs: Vec<&Row> = per[*k].iter().copied().filter(|r| r.load.is_some()).collect();
                if rs.len() >= 5 {
                    let x: Vec<f64> = rs.iter().map(|r| r.load.unwrap()).collect();
                    let y: Vec<f64> = rs.iter().map(|r| r.err).collect();
                    let r = spearman(&x, &y);
                    let _ = writeln!(md, "- `{k}`: {r:+.2} over {} runs ({})", rs.len(), verdict(r));
                }
            }
            let _ = writeln!(md);
        } else {
            let _ = writeln!(md, "Only {} timing comparisons carry a load reading, too few to say whether the error tracks the load.\n", with_load.len());
        }
    }
    // the holdout runs on their own
    let hold: Vec<&Row> = rows.iter().filter(|r| HOLDOUT.iter().any(|h| r.run == *h) && !r.masked).collect();
    if !hold.is_empty() {
        let ok = hold.iter().filter(|r| r.err.abs() <= LIMIT).count();
        let _ = writeln!(md, "## V10, V11 and V12 (made as holdouts, now replays)\n");
        let _ = writeln!(md, "{} comparisons above the floors on {}: {ok} within {:.0}%, {} outside.\n", hold.len(), HOLDOUT.join(" and "), LIMIT * 100.0, hold.len() - ok);
        let _ = writeln!(md, "| Run | Load | Output | Predicted | Measured | Error |");
        let _ = writeln!(md, "|---|---:|---|---|---|---:|");
        for r in &hold {
            let b = if r.err.abs() > LIMIT { "**" } else { "" };
            let _ = writeln!(md, "| {} | {} | `{}`{} | {} | {} | {b}{:+.1}%{b} |", r.run, r.load.map(|l| format!("{l:.0}")).unwrap_or_else(|| "–".into()), r.key, marker_for(r), fmt(r.pred, &r.unit), fmt(r.meas, &r.unit), 100.0 * r.err);
        }
        let _ = writeln!(md);
    }
    let _ = writeln!(md, "## Outputs fixed during validation\n");
    let _ = writeln!(md, "| Output | Error before, and the change |");
    let _ = writeln!(md, "|---|---|");
    for (k, why) in FIXED {
        let _ = writeln!(md, "| `{k}` | {why} |");
    }
    let _ = writeln!(md);
    let _ = writeln!(md, "## Not validated\n");
    let _ = writeln!(md, "| Output | Reason |");
    let _ = writeln!(md, "|---|---|");
    for (k, why) in NOT_VALIDATED {
        if !status.contains_key(*k) {
            status.insert(k.to_string(), format!("not validated: {why}"));
            let _ = writeln!(md, "| `{k}` | {why} |");
        }
    }
    let _ = writeln!(md, "\n## Every comparison\n");
    let _ = writeln!(md, "| Run | Load | Output | Predicted (range) | Measured | Error |");
    let _ = writeln!(md, "|---|---:|---|---|---|---:|");
    for r in &rows {
        // a comparison under the floor on both sides is not made: marked, not shown as 0%
        let e = if r.masked { "under the floor, not compared".to_string() } else {
            let b = if r.err.abs() > LIMIT { "**" } else { "" };
            format!("{b}{:+.1}%{b}", 100.0 * r.err)
        };
        let _ = writeln!(md, "| {} | {} | `{}`{} | {} ({} .. {}) | {} | {e} |", r.run, r.load.map(|l| format!("{l:.0}")).unwrap_or_else(|| "–".into()), r.key, marker_for(r), fmt(r.pred, &r.unit), fmt(r.lo, &r.unit), fmt(r.hi, &r.unit), fmt(r.meas, &r.unit));
    }
    let _ = writeln!(md, "\n## MEASURE-QUEUE.md items and what each settles in the model\n");
    let _ = writeln!(md, "From data/measure-queue.toml (`capacity-model queue`). When an item's result lands in bench/RESULTS.md, RESULTS-linux.md or the battery agent's tablet data, the listed inputs change default or the listed coefficients are regenerated (`capacity-model gen-coefficients`), and this file is regenerated.\n");
    md.push_str(&chronicle_capacity_model::queue::markdown());
    std::fs::write(out_md, md).map_err(|e| e.to_string())?;
    #[derive(serde::Serialize)]
    struct F {
        status: BTreeMap<String, String>,
    }
    let t = toml::to_string_pretty(&F { status }).map_err(|e| e.to_string())?;
    std::fs::write(out_status, format!("# Generated by `capacity-model validate`; do not edit by hand.\n{t}")).map_err(|e| e.to_string())?;
    eprintln!("wrote {out_md} and {out_status}: {} comparisons, {within} outputs within, {} outside", rows.len(), over.len());
    Ok(())
}

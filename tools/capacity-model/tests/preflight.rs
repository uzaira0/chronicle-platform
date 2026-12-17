#![cfg(feature = "cli")]

use chronicle_capacity_model::model::evaluate_fresh;
use chronicle_capacity_model::{Coefficients, Config};
use std::process::{Command, Output};

fn preflight(study: &str, free: u64) -> Output {
    Command::new(env!("CARGO_BIN_EXE_capacity-model"))
        .args(["preflight", study, &free.to_string()])
        .output()
        .unwrap()
}

#[test]
fn shared_disk_keeps_recovery_space_and_reserve() {
    let path = "studies/default-ios.toml";
    let cfg = Config::from_toml(include_str!("../studies/default-ios.toml")).unwrap();
    let report = evaluate_fresh(&cfg, &Coefficients::builtin()).unwrap();
    let high = |key| report.get(key).unwrap().hi;
    let peak = high("disk.data_disk_used")
        + high("backup.all_locations")
        + report.get("disk.monitoring").map_or(0.0, |o| o.hi)
        + (high("disk.move_volume") + high("backup.full_copy"));
    let required = peak.ceil() as u64 + (30 << 30);
    let short = preflight(path, required - 1);
    assert!(!short.status.success());
    let result: serde_json::Value = serde_json::from_slice(&short.stdout).unwrap();
    assert_eq!(result["shortfall_bytes"], 1);
    assert!(preflight(path, required).status.success());
}

#[test]
fn fresh_preflight_uses_inline_calibration() {
    let output = preflight("studies/default.toml", u64::MAX);
    assert!(output.status.success());
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(result["historical_usage_lookups"], false);
    assert!(result["inline_usage_bytes"].as_u64().unwrap() > 600_000_000);
    assert!(
        result["basis"]
            .as_str()
            .unwrap()
            .contains("usage_holdout.json")
    );
}

#[test]
fn usage_rates_against_saved_fresh_installs() {
    let coef = Coefficients::builtin();
    let mut cfg = Config::default();
    cfg.sensors.clear();
    cfg.events.retain(|e| e.layout == "android_usage_events");
    for json in [
        include_str!("../inputs/bench/logs/usage-10x30.json"),
        include_str!("../inputs/bench/logs/usage-100x90.json"),
        include_str!("../inputs/bench/logs/usage-200x30.json"),
    ] {
        let capture: serde_json::Value = serde_json::from_str(json).unwrap();
        let profile = &capture["profile"];
        cfg.study.android_devices = profile["devices"].as_u64().unwrap() as u32;
        cfg.study.collection_days = profile["days"].as_f64().unwrap();
        cfg.events[0].rows_per_device_day = profile["events_per_day"].as_f64().unwrap();
        let report = evaluate_fresh(&cfg, &coef).unwrap();
        let get = |key: &str| report.get(key).unwrap().value;
        assert_eq!(get("disk.lookups"), 0.0);
        assert_eq!(
            get("rows.records.android_usage_events"),
            capture["rows"].as_f64().unwrap()
        );
        let mut sum = 0.0;
        for key in ["android_usage_events", "client_record_ids"] {
            let measured = capture[key]["table_bytes"].as_f64().unwrap()
                + capture[key]["index_bytes"].as_f64().unwrap();
            let projected = get(&format!("disk.records.{key}"));
            assert!((projected / measured - 1.0).abs() < 0.15);
            sum += projected;
        }
        assert_eq!(sum, get("disk.records.total"));
        assert_eq!(sum, get("disk.records.android"));
        assert_eq!(get("disk.database"), get("disk.restore_drill_scratch"));
        let error = sum / capture["total_bytes"].as_f64().unwrap() - 1.0;
        println!(
            "{} rows: {sum} projected, {error:+.4} relative error",
            capture["rows"]
        );
        assert!(error.abs() < 0.15);
        assert!(report.checks[0].text.contains("unvalidated"));
    }
}

#[test]
fn screen_time_sizes_and_frozen_ten_device_forecast() {
    let coef = Coefficients::builtin();
    let mut cfg = Config::from_toml(include_str!("../studies/default-ios.toml")).unwrap();
    cfg.events
        .retain(|e| e.layout == "ios_screen_time_captures");
    for (devices, days, captures, ids) in [
        (200, 30., 7_765_434_368., 7_212_949_504.),
        (2, 2., 5_193_728., 4_825_088.),
        (10, 30., 388_292_608., 360_660_992.),
    ] {
        cfg.study.ios_devices = devices;
        cfg.study.collection_days = days;
        let r = evaluate_fresh(&cfg, &coef).unwrap();
        let get = |key| r.get(key).unwrap();
        assert_eq!(get("disk.records.ios_screen_time_captures").value, captures);
        assert_eq!(get("disk.records.client_record_ids").value, ids);
        assert_eq!(get("disk.records.ios").value, captures + ids);
        assert_eq!(
            get("rows.records.client_record_ids").value,
            f64::from(devices) * days * 4716.75
        );
        let total = get("disk.records.total");
        assert_eq!(total.value, captures + ids);
        if devices == 10 {
            assert_eq!((total.lo, total.hi), (706_330_624., 754_728_960.));
            let run: serde_json::Value =
                serde_json::from_str(include_str!("../validation/ios-10x30-backup.json")).unwrap();
            let sql = &run["sql"];
            for key in ["rows", "export_rows_verified", "client_record_ids_rows"] {
                assert_eq!(sql[key], 1_415_025);
            }
            let mut observed = 0.;
            for table in ["ios_screen_time_captures", "client_record_ids"] {
                let bytes = sql[table]["total_bytes"].as_f64().unwrap();
                let estimate = r.get(&format!("disk.records.{table}")).unwrap();
                assert!((estimate.lo..=estimate.hi).contains(&bytes));
                observed += bytes;
            }
            assert_eq!(observed, sql["payload_bytes"].as_f64().unwrap());
            assert!((total.value / observed - 1.).abs() < 0.15);
        }
        if devices == 2 {
            assert!(total.lo <= 9_510_912. && total.hi >= 9_510_912.);
        }
        assert!(
            r.checks
                .iter()
                .any(|c| c.text.contains("Screen Time") && c.text.contains("WAL"))
        );
    }
}

#[test]
fn mixed_original_ids_share_one_toast_index() {
    let mut cfg = Config::default();
    cfg.sensors.clear();
    cfg.events.truncate(2);
    cfg.study.android_devices = 10;
    cfg.study.ios_devices = 200;
    cfg.study.collection_days = 30.;
    cfg.events[0].rows_per_device_day = 197.;
    let coef = Coefficients::builtin();
    for _ in 0..2 {
        let r = evaluate_fresh(&cfg, &coef).unwrap();
        let get = |key| r.get(key).unwrap().value;
        assert_eq!(
            get("disk.records.client_record_ids"),
            14_876_672. + 7_212_949_504. - 8192.
        );
        assert_eq!(
            get("disk.records.total"),
            get("disk.records.android") + get("disk.records.ios")
        );
        assert_eq!(
            get("disk.records.total"),
            16_769_024. + 14_876_672. + 14_978_383_872. - 8192.
        );
        assert_eq!(get("rows.records.client_record_ids"), 28_300_500. + 59_100.);
        assert_eq!(
            get("disk.records.android_usage_ids") + get("disk.records.ios_screen_time_ids"),
            get("disk.records.client_record_ids")
        );
        cfg.events.reverse();
    }
    cfg.events[1].on = false;
    let android = evaluate_fresh(&cfg, &coef).unwrap();
    assert_eq!(
        android.get("disk.records.client_record_ids").unwrap().value,
        14_876_672.
    );
    cfg.events[1].on = true;
    cfg.events[1].rows_per_device_day = f64::NAN;
    assert!(evaluate_fresh(&cfg, &coef).is_err());
    cfg.events[1].rows_per_device_day = 4716.75;
    cfg.events.push(cfg.events[1].clone());
    assert!(evaluate_fresh(&cfg, &coef).is_err());
}

#[test]
fn ios_cli_reports_fresh_storage() {
    let path = "studies/default-ios.toml";
    let result = preflight(path, u64::MAX);
    assert!(result.status.success());
    let v: serde_json::Value = serde_json::from_slice(&result.stdout).unwrap();
    assert!(v["inline_usage_bytes"].is_null());
    assert_eq!(v["screen_time_bytes"], 15_094_120_448_u64);
    assert!(
        v["basis"]
            .as_str()
            .unwrap()
            .contains("ios-screen-time.json")
    );
    let text = Command::new(env!("CARGO_BIN_EXE_capacity-model"))
        .args(["report", path, "--fresh"])
        .output()
        .unwrap();
    assert!(text.status.success());
    let report = String::from_utf8(text.stdout).unwrap();
    assert!(report.contains("Whole-study Screen Time WAL is unsupported"));
    assert!(report.contains("cumulative WAL for Screen Time and original ID inserts"));
}

#[test]
fn fresh_projection_rejects_rewrite_that_leaves_a_plaintext_toast_index() {
    let mut cfg = Config::default();
    cfg.maintenance.repack_tool = chronicle_capacity_model::input::RepackTool::RepackConcurrently;
    let coef = Coefficients::builtin();
    let error = evaluate_fresh(&cfg, &coef).expect_err("unsafe PG19 rewrite");
    assert!(error.contains("TOAST index"));
    assert!(
        chronicle_capacity_model::evaluate(&cfg, &coef)
            .get("disk.repack_reserve")
            .is_some()
    );
}

const IOS_BACKUP_WAL: &str = "wal.ios_screen_time_backup_total";
const IOS_INSERT_WAL: &str = "wal.ios_screen_time_insert_total";

#[test]
fn screen_time_insert_wal_is_an_independent_fixture_comparison() {
    let mut cfg = Config::from_toml(include_str!("../studies/default-ios.toml")).unwrap();
    let coef = Coefficients::builtin();
    let ten: serde_json::Value =
        serde_json::from_str(include_str!("../validation/ios-10x30-backup.json")).unwrap();
    let fifty: serde_json::Value =
        serde_json::from_str(include_str!("../validation/ios-50x30-backup.json")).unwrap();
    let eighty: serde_json::Value =
        serde_json::from_str(include_str!("../validation/ios-80x30-backup.json")).unwrap();
    assert_eq!(eighty["sql"]["export_rows_verified"], 11_320_200);
    assert_eq!(eighty["backup"]["both_passwords_verified"], true);
    let hundred: serde_json::Value =
        serde_json::from_str(include_str!("../validation/ios-100x30-backup.json")).unwrap();
    assert_eq!(hundred["sql"]["export_rows_verified"], 14_150_250);
    assert_eq!(hundred["backup"]["both_passwords_verified"], true);
    let predicted = hundred["forecast"]["inline_wal_bytes"].as_f64().unwrap();
    let actual = hundred["sql"]["inline_wal_bytes"].as_f64().unwrap();
    assert!((predicted / actual - 1.).abs() <= 0.15);
    let large: serde_json::Value =
        serde_json::from_str(include_str!("../validation/ios-200x30-backup.json")).unwrap();
    assert_eq!(fifty["sql"]["export_rows_verified"], 7_075_125);
    assert_eq!(fifty["backup"]["both_passwords_verified"], true);
    let observed = fifty["sql"]["inline_wal_bytes"].as_f64().unwrap();
    let forecast = fifty["forecast"]["inline_wal_bytes"].as_f64().unwrap();
    assert!((forecast / observed - 1.).abs() <= 0.15);
    for (devices, bytes) in [
        (10, ten["sql"]["inline_wal_bytes"].as_f64().unwrap()),
        (11, 1_330_085_014.), // fractional device-day rows are truncated once across the study
        (50, forecast),
        (80, eighty["forecast"]["inline_wal_bytes"].as_f64().unwrap()),
        (100, predicted),
        (200, large["sql"]["inline_wal_bytes"].as_f64().unwrap()),
    ] {
        cfg.study.ios_devices = devices;
        let r = evaluate_fresh(&cfg, &coef).unwrap();
        let key = "backup_and_verification_generated_wal_bytes";
        let backup = r.get(IOS_BACKUP_WAL).map(|entry| entry.value);
        match devices {
            10 | 11 => assert_eq!(backup, None),
            50 => assert_eq!(backup, fifty["backup"][key].as_f64()),
            80 => assert_eq!(backup, eighty["forecast"][key].as_f64()),
            200 => assert_eq!(backup, large["backup"][key].as_f64()),
            100 => assert!((backup.unwrap() / hundred["backup"][key].as_f64().unwrap() - 1.).abs() < 0.15),
            _ => unreachable!(),
        }
        for key in ["wal.records_total", "wal.per_day", "wal.total", "wal.fpi_per_day",
                    "wal.fpi_total", "wal.checkpoints_per_day", "disk.pg_wal", "disk.data_disk_used",
                    "disk.data_disk_free", "disk.data_disk_free_after_reserve", "disk.move_volume",
                    "maint.storage_move_downtime"] {
            assert!(r.get(key).unwrap().label.contains("Screen Time write volume unsupported"));
        }
        let comparison = r.get(IOS_INSERT_WAL).expect("fresh insert WAL comparison");
        assert_eq!(
            (comparison.value, comparison.lo, comparison.hi),
            (bytes, bytes, bytes)
        );
    }
    assert!(
        chronicle_capacity_model::evaluate(&cfg, &coef)
            .get(IOS_INSERT_WAL)
            .is_none()
    );
    let mut other = cfg.clone();
    other.backup.engine = chronicle_capacity_model::input::BackupEngine::Pgbackrest;
    let report = evaluate_fresh(&other, &coef).unwrap();
    assert!(report.get(IOS_BACKUP_WAL).is_none());
    assert!(report.get(IOS_INSERT_WAL).is_some());
    let mut eligible = evaluate_fresh(&cfg, &coef).unwrap();
    eligible.outputs.retain(|o| o.key != IOS_INSERT_WAL && o.key != IOS_BACKUP_WAL);
    // With no extra study days, rolling enrollment leaves ordinary model outputs unchanged.
    cfg.study.enrollment = chronicle_capacity_model::input::Enrollment::Rolling;
    let rolling = evaluate_fresh(&cfg, &coef).unwrap();
    assert_eq!(
        serde_json::to_value(eligible).unwrap(),
        serde_json::to_value(rolling).unwrap()
    );
}

#[test]
fn screen_time_insert_wal_stays_within_the_measured_workload() {
    use chronicle_capacity_model::input::{Platform, WalCompression};
    let base = Config::from_toml(include_str!("../studies/default-ios.toml")).unwrap();
    let coef = Coefficients::builtin();
    let exclusions: &[fn(&mut Config)] = &[
        |c| c.study.ios_devices = 9,
        |c| c.study.ios_devices = 201,
        |c| c.study.android_devices = 1,
        |c| c.study.concurrent_studies = 2,
        |c| c.study.collection_days = 29.,
        |c| c.events[1].on = false,
        |c| c.events[1].rows_per_device_day = 4717.,
        |c| c.events[2].platform = Platform::Any,
        |c| c.upload.ios_interval_min = 30.,
        |c| c.postgres.wal_compression = WalCompression::Off,
        |c| c.postgres.full_page_writes = false,
        |c| c.postgres.wal_encrypt = false,
        |c| c.postgres.wal_level = "logical".into(),
        |c| c.schema.record_extra_indexes = 1,
    ];
    for (i, modify) in exclusions.iter().enumerate() {
        let mut cfg = base.clone();
        modify(&mut cfg);
        assert!(
            evaluate_fresh(&cfg, &coef)
                .unwrap()
                .get(IOS_INSERT_WAL)
                .is_none(),
            "case {i}"
        );
    }
}

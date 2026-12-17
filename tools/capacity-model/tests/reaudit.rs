//! Cases from Sol's re-audit of 0151accd, each failing on the code before 3c1c2df4's successor:
//! the PROPOSAL 12 REPACK guard, the run driver's forced-checkpoint count, pg_wal held by a run's slot, the
//! request split with both limits, S1 keeping a fifth value, and Screen Time with its capture fields set.

use chronicle_capacity_model::input::{BackupEngine, SensorLayout, SensorMode};
use chronicle_capacity_model::report::Report;
use chronicle_capacity_model::{Coefficients, Config, evaluate};

fn out(r: &Report, k: &str) -> f64 {
    r.get(k).unwrap_or_else(|| panic!("no output {k}")).value
}

fn default_study() -> Config {
    Config::from_toml(include_str!("../studies/default.toml")).unwrap()
}

#[test]
fn historical_usage_does_not_validate_inline_release_capacity() {
    let coef = Coefficients::builtin();
    let mut cfg = default_study();
    for study in [&cfg, &run_config("V12")] {
        let report = evaluate(study, &coef);
        let first = &report.checks[0];
        assert_eq!(first.level, "warn");
        assert!(first.text.contains("lookup") && first.text.contains("inline") && first.text.contains("unsupported"));
        assert!(report.to_text().contains(&first.text));
    }
    cfg.events.retain(|event| event.layout != "android_usage_events");
    assert!(!evaluate(&cfg, &coef).checks.iter().any(|c| c.text.contains("inline")));
}

fn run_config(name: &str) -> Config {
    let path = format!("{}/inputs/calib/runs/{name}/result.json", env!("CARGO_MANIFEST_DIR"));
    let v = chronicle_capacity_model::validation::parse_result(&std::fs::read_to_string(&path).unwrap()).unwrap();
    serde_json::from_value(v["config"].clone()).unwrap()
}

fn measured(name: &str, path: &[&str]) -> f64 {
    let p = format!("{}/inputs/calib/runs/{name}/result.json", env!("CARGO_MANIFEST_DIR"));
    let mut v = chronicle_capacity_model::validation::parse_result(&std::fs::read_to_string(&p).unwrap()).unwrap();
    for k in path {
        v = v[*k].clone();
    }
    v.as_f64().unwrap_or_else(|| panic!("{name}: no {path:?}"))
}

#[test]
fn repack_guard_follows_the_proposal() {
    // PROPOSAL 12: free disk >= about 2.7 x the partition on the data disk, and 1.8 x at each backup location under
    // pgBackRest; the default study's largest partition is a whole month (about 440 GB), so the data disk (1 TB,
    // about 543 GB free at the end) does not meet it, while the ordinary fit check still passes
    // option C (pgBackRest with its WAL archive) and monthly partitions, so the largest partition is the whole
    // month; the default study is weekly A + B since 9 Dec
    let mut c_cfg = default_study();
    c_cfg.backup.engine = BackupEngine::Pgbackrest;
    c_cfg.backup.wal_archive = true;
    c_cfg.schema.partition = chronicle_capacity_model::input::Partition::Month;
    let r = evaluate(&c_cfg, &Coefficients::builtin());
    let part = out(&r, "disk.sensor.total");
    let data = out(&r, "maint.repack_guard_data_disk");
    let backup = out(&r, "maint.repack_guard_backup");
    assert!(data / part > 2.4 && data / part < 3.1, "data-disk guard {:.2} x the sensor table", data / part);
    assert!(backup / part > 1.5 && backup / part < 2.1, "backup guard {:.2} x the sensor table", backup / part);
    let texts: Vec<(&str, &str)> = r.checks.iter().map(|c| (c.level.as_str(), c.text.as_str())).collect();
    assert!(texts.iter().any(|(l, t)| *l == "warn" && t.starts_with("REPACK guard (PROPOSAL 12) not met on the data disk")), "{texts:#?}");
    assert!(texts.iter().any(|(l, t)| *l == "ok" && t.starts_with("Data disk:")), "{texts:#?}");
    assert!(texts.iter().any(|(_, t)| t.contains("at the backup location")), "{texts:#?}");
    // the guards are policy: their provenance is the rule alone, so neither is shown as measured or assumed (Neon,
    // 77a9714c: the measured factors behind the rounding had been attached)
    for k in ["maint.repack_guard_data_disk", "maint.repack_guard_backup"] {
        let prov = &r.outputs.iter().find(|o| o.key == k).unwrap().prov;
        assert!(prov.iter().all(|p| p.starts_with("rule:")), "{k}: {prov:?}");
    }
    // REPACK (CONCURRENTLY) holds a replication slot whatever the archive: without one its WAL, up to
    // max_slot_wal_keep_size, is added to the data-disk guard (Neon, 77a9714c)
    let mut rc = default_study();
    rc.backup.engine = BackupEngine::PgdumpRestic;
    rc.maintenance.repack_tool = chronicle_capacity_model::input::RepackTool::RepackConcurrently;
    let rr = evaluate(&rc, &Coefficients::builtin());
    let mut pr = rc.clone();
    pr.maintenance.repack_tool = chronicle_capacity_model::input::RepackTool::PgRepack;
    let rp = evaluate(&pr, &Coefficients::builtin());
    let slot = out(&rr, "maint.repack_guard_data_disk") - out(&rp, "maint.repack_guard_data_disk");
    assert!(slot > 0.0 && slot <= rc.postgres.max_slot_wal_keep_size_mb * 1048576.0 * 1.0001, "slot WAL in the guard: {slot}");
    // without a WAL archive (A + B, or pgBackRest with the archive off) the guard is the rewrite's extra disk,
    // PROPOSAL 12's 0.9 x, and the default data disk meets it
    for (engine, archive) in [(BackupEngine::PgdumpRestic, true), (BackupEngine::PgdumpPartitioned, true), (BackupEngine::Pgbackrest, false)] {
        let mut cfg = c_cfg.clone();
        cfg.backup.engine = engine;
        cfg.backup.wal_archive = archive;
        let r = evaluate(&cfg, &Coefficients::builtin());
        let data = out(&r, "maint.repack_guard_data_disk");
        assert!(data / part > 0.85 && data / part < 0.98, "{engine:?} archive {archive}: data-disk guard {:.2} x the sensor table", data / part);
        assert!(!r.outputs.iter().any(|o| o.key == "maint.repack_guard_backup"), "{engine:?}: no backup guard without a WAL archive");
        let texts: Vec<(&str, &str)> = r.checks.iter().map(|c| (c.level.as_str(), c.text.as_str())).collect();
        assert!(texts.iter().any(|(l, t)| *l == "ok" && t.starts_with("REPACK guard (PROPOSAL 12) met on the data disk")), "{engine:?}: {texts:#?}");
    }
    // the guard is a policy on the partition before the rewrite: a higher erasure trigger (Sol: 10% -> 25% had taken
    // the guard from 2.705 to 2.254 x) does not lower it
    let mut hi = c_cfg.clone();
    hi.maintenance.repack_dead_share = 0.25;
    let r2 = evaluate(&hi, &Coefficients::builtin());
    assert_eq!(out(&r2, "maint.repack_guard_data_disk"), data, "data-disk guard moved with the erasure trigger");
    assert_eq!(out(&r2, "maint.repack_guard_backup"), backup, "backup guard moved with the erasure trigger");
}

#[test]
fn forced_checkpoints_come_from_the_first_session_only() {
    // V10: two sessions, CHECKPOINT after every 60 of the first session's uploads; the run recorded 120, not
    // floor(14508 / 60) = 241
    let cfg = run_config("V10");
    let r = evaluate(&cfg, &Coefficients::builtin());
    let days = cfg.study.collection_days;
    let ck = out(&r, "wal.checkpoints_per_day") * days;
    let done = measured("V10", &["run", "checkpoints", "done"]);
    assert!((ck - done).abs() <= 2.0, "model {ck:.0} checkpoints, run {done:.0}");
}

#[test]
fn a_run_slot_keeps_pg_wal_past_min_wal_size() {
    // V11 kept 620.8 MB of pg_wal with min_wal_size 512 MiB: the slot holds every segment the load wrote
    let r = evaluate(&run_config("V11"), &Coefficients::builtin());
    let model = out(&r, "disk.pg_wal");
    let meas = measured("V11", &["measured", "disk.pg_wal"]);
    assert!(model > 512.0 * 1024.0 * 1024.0 * 1.05, "pg_wal {model:.3e} B capped at min_wal_size");
    assert!(((model - meas) / meas).abs() < 0.1, "pg_wal {model:.3e} B against {meas:.3e} B");
}

#[test]
fn requests_pack_whole_bursts_under_both_limits() {
    // a byte limit of 2.5 bursts' message: two bursts a request, so an interval of six bursts takes three requests
    // (the aggregate bytes would have given ceil(6 / 2.5) = 3 as well; seven bursts give 4 against ceil(2.8) = 3)
    let mut cfg = default_study();
    cfg.sensors.retain(|s| s.name == "accelerometer");
    let c = Coefficients::builtin();
    let r = evaluate(&cfg, &c);
    let per_upload = out(&r, "upload.sensor_requests_per_upload");
    assert_eq!(per_upload, 1.0, "one 30 s sensor every 30 s fits one request at the defaults");
    // one burst's message: the sensor's upload bytes before deflate, over its bursts
    let bursts = out(&r, "bursts_per_device_day");
    let wire = out(&r, "net.sensor_upload_per_device_day") / bursts;
    let ratio_probe = {
        let mut x = cfg.clone();
        x.upload.max_request_bytes = u64::MAX / 4;
        out(&evaluate(&x, &c), "upload.sensor_requests_per_upload")
    };
    assert_eq!(ratio_probe, 1.0);
    // seven bursts an interval: the sensor collects 30 s every 30 s and uploads every 3.5 minutes
    cfg.upload.android_interval_min = 3.5;
    let r = evaluate(&cfg, &c);
    let msg = {
        // find the per-burst message size from where the split changes: 7 bursts fit one request when the limit is
        // above 7 messages
        let mut lo = wire;
        let mut hi = wire * 100.0;
        for _ in 0..60 {
            let mid = (lo + hi) / 2.0;
            let mut x = cfg.clone();
            x.upload.max_request_bytes = (7.0 * mid) as u64;
            if out(&evaluate(&x, &c), "upload.sensor_requests_per_upload") > 1.0 { lo = mid } else { hi = mid }
        }
        hi
    };
    // the bursts an interval of the collection window: one item a request counts them (6.95, since the window's
    // intervals do not all hold seven); the fractional burst is an expectation, so b bursts with 6 < b <= 7 at two a
    // request take 3 + (b - 6) requests, where the aggregate bytes give ceil(b / 2.5) = 3
    let b = {
        let mut x = cfg.clone();
        x.upload.max_items_per_request = 1;
        x.upload.max_request_bytes = u64::MAX / 4;
        out(&evaluate(&x, &c), "upload.sensor_requests_per_upload")
    };
    assert!(b > 6.0 && b <= 7.0, "about seven bursts an interval: {b}");
    let mut x = cfg.clone();
    x.upload.max_request_bytes = (2.5 * msg) as u64;
    let n = out(&evaluate(&x, &c), "upload.sensor_requests_per_upload");
    assert!((n - (3.0 + (b - 6.0))).abs() < 1e-9, "{b} bursts at two a request take {} requests, not ceil(b / 2.5) = 3: {n}", 3.0 + (b - 6.0));
    let _ = r;
}

#[test]
fn s1_keeps_the_fifth_value() {
    // the default rotation vector has five values; S1 gives it a fifth real column instead of dropping one
    let mut five = default_study();
    five.schema.sensor_layout = SensorLayout::S1;
    five.sensors.retain(|s| s.name == "rotation_vector" || s.name == "accelerometer");
    assert!(five.sensors.iter().any(|s| s.values == 5 && s.mode == SensorMode::Schedule), "default rotation vector has five values");
    let mut four = five.clone();
    for s in four.sensors.iter_mut() {
        s.values = s.values.min(4);
    }
    let c = Coefficients::builtin();
    let (h5, h4) = (out(&evaluate(&five, &c), "disk.sensor.heap"), out(&evaluate(&four, &c), "disk.sensor.heap"));
    assert!(h5 > h4, "S1 heap with five values {h5:.4e} B, with four {h4:.4e} B");
}

#[test]
fn screen_time_is_priced_with_its_capture_fields_set() {
    // RESULTS.md "Screen Time with capture_sequence set": 174.31 B of heap per row (229.13 B in all with them NULL,
    // 260.53 B set); the model's row is within 10% of the populated total and carries the set fields' 24 B over the NULL row
    let mut cfg = default_study();
    cfg.study.ios_devices = 50;
    let r = evaluate(&cfg, &Coefficients::builtin());
    let rows = out(&r, "rows.records.ios_screen_time_captures");
    let total = out(&r, "disk.records.ios_screen_time_captures") / rows;
    // the two set columns alone are 24 B a row (8 + 16, RESULTS.md); the NULL-priced row came out about 31 B lower
    assert!(total > 229.13 + 24.0, "Screen Time {total:.1} B per row: not above the NULL row's 229.1 B by the 24 B the set capture fields take");
    assert!((total - 260.53).abs() / 260.53 < 0.10, "Screen Time {total:.1} B per row against 260.5 measured");
}

#[test]
fn requests_pack_mixed_bursts_in_send_order() {
    use chronicle_capacity_model::model::pack_requests;
    // Sol's re-audit of db279ed1: bursts of 6, 6, 6 and 2 units under a limit of 10 need three requests; their mean
    // size (5) had given two
    let three = pack_requests(&[(3.0, 6.0), (1.0, 2.0)], 1000.0, 10.0);
    assert_eq!(three, 3.0);
    // the item limit alone: 7 bursts at 3 a request
    assert_eq!(pack_requests(&[(7.0, 1.0)], 3.0, f64::INFINITY), 3.0);
    // a burst above the byte limit goes alone
    assert_eq!(pack_requests(&[(2.0, 50.0)], 10.0, 10.0), 2.0);
    // a fractional burst count: half the time a fourth small burst, which still fits the third request
    assert_eq!(pack_requests(&[(3.0, 6.0), (0.5, 2.0)], 1000.0, 10.0), 3.0);
    assert_eq!(pack_requests(&[(2.0, 6.0), (0.5, 6.0)], 1000.0, 10.0), 2.5);
    // two optional bursts that only overflow together (Sol, 77a9714c): 1 + 0.25
    assert!((pack_requests(&[(1.0, 5.0), (0.5, 5.0), (0.5, 5.0)], 1000.0, 10.0) - 1.25).abs() < 1e-12);
    assert_eq!(pack_requests(&[(0.5, 1.0); 17], 1.0, 10.0), 8.5);
}

#[test]
fn all_day_request_expectation_uses_original_interval_probabilities() {
    let mut cfg = default_study();
    cfg.study.screen_on_only = false;
    cfg.upload.max_items_per_request = 2;
    let intervals = 1440.0 / cfg.upload.android_interval_min;
    cfg.sensors.truncate(3);
    for s in &mut cfg.sensors {
        s.mode = SensorMode::OnChange;
        s.bursts_per_day = intervals / 2.0;
        s.readings_per_day = s.bursts_per_day;
    }
    let r = evaluate(&cfg, &Coefficients::builtin());
    // Among eight equally likely intervals, three carry one burst, three carry two, and one carries three.
    let daily = out(&r, "upload.sensor_requests_per_device_day");
    let nonempty = out(&r, "upload.sensor_requests_per_upload");
    assert!((daily - intervals).abs() < 1e-9, "{daily} requests in {intervals} intervals");
    assert!((nonempty - 8.0 / 7.0).abs() < 1e-9, "{nonempty} requests per sending interval");
}

#[test]
fn an_ios_only_study_has_no_sensor_figures() {
    // studies/default-ios.toml: no Android devices, so no readings; readings_per_device_day is still a rate per
    // Android device-day (Neon and Sol, 90d6ef01: 49.2 kB and 247 MB "per reading", 8.87 repacks of an empty
    // table, an infinite headroom and 364 core-s a day of sensor export reads)
    let cfg = Config::from_toml(include_str!("../studies/default-ios.toml")).unwrap();
    let r = evaluate(&cfg, &Coefficients::builtin());
    let has = |k: &str| r.outputs.iter().any(|o| o.key == k);
    assert_eq!(out(&r, "readings_total"), 0.0);
    for k in ["disk.sensor.per_reading", "wal.per_reading", "tput.insert_capacity_readings_s", "tput.headroom", "lat.download_week_stream", "lat.download_week_all", "lat.export_participant", "lat.export_study"] {
        assert!(!has(k), "{k} has no meaning without readings");
    }
    assert_eq!(out(&r, "maint.repacks_in_study"), 0.0, "an empty sensor table is never repacked");
    assert!(out(&r, "cpu.read_core_s_per_day") < 60.0, "reads are the dashboard only: {}", out(&r, "cpu.read_core_s_per_day"));
    for o in &r.outputs {
        assert!(o.value.is_finite() && o.lo.is_finite() && o.hi.is_finite(), "{} = {} ({}..{})", o.key, o.value, o.lo, o.hi);
    }
    assert!(!r.checks.iter().any(|c| c.text.contains("inf")), "no check prints an infinite figure");
    assert_eq!(out(&r, "disk.records.android"), 0.0, "the Android families' empty tables are not Android data");
    assert!(out(&r, "disk.records.empty") > 0.0);
    // no sensor work at all (Sol, 77a9714c): no REPACK guard, repack or copy-space check for empty sensor storage,
    // and no sensor page in the per-checkpoint images
    for k in ["maint.repack_guard_data_disk", "maint.repack_guard_backup", "maint.repack_partition", "maint.repack_free_needed", "maint.vacuum_after_erasure"] {
        assert!(!has(k), "{k} for an empty sensor table");
    }
    assert!(!r.checks.iter().any(|c| c.text.contains("REPACK")), "no REPACK check without sensor rows");
    for k in ["internal.fpi.sensor_heap", "internal.fpi.sensor_toast"] {
        assert_eq!(out(&r, k), 0.0, "{k}");
    }
    assert!(r.outputs.iter().find(|o| o.key == "disk.sensor.total").unwrap().label.contains("schema overhead"));
    // the per-checkpoint index images are the record and upload pages alone: the same study with its sensor
    // indexes' share removed gives the same figure
    let mut a = cfg.clone();
    a.sensors.iter_mut().for_each(|s| s.on = false);
    assert_eq!(out(&r, "internal.fpi.indexes_and_streams"), out(&evaluate(&a, &Coefficients::builtin()), "internal.fpi.indexes_and_streams"));
}

#[test]
fn restore_reports_only_the_selected_engine_and_priced_step() {
    let coeff = Coefficients::builtin();
    let mut cfg = default_study();
    let key = "maint.restore_time";
    let report = evaluate(&cfg, &coeff);
    let o = report.get(key).unwrap();
    assert!(o.label.contains("local PostgreSQL import"), "{}", o.label);
    assert!(o.prov.iter().any(|p| p.contains("pg_restore")));
    assert!(!o.prov.iter().any(|p| p.contains("pgBackRest")));
    cfg.host.data_disk_write_mb_s = 5.0;
    assert!(out(&evaluate(&cfg, &coeff), key) > o.value);

    cfg.backup.engine = BackupEngine::Pgbackrest;
    let report = evaluate(&cfg, &coeff);
    let o = report.get(key).unwrap();
    assert!(o.label.contains("WAL replay"), "{}", o.label);
    assert!(o.prov.iter().any(|p| p.contains("pgBackRest file-copy rate")));
    assert!(!o.prov.iter().any(|p| p.contains("pg_restore")));
}

#[test]
fn wal_reporting_labels_the_index_fits_and_withdraws_the_scan_claim() {
    let cfg = default_study();
    let r = evaluate(&cfg, &Coefficients::builtin());
    for key in ["wal.total", "wal.fpi_total"] {
        let prov = r.get(key).unwrap().prov.join(" ");
        assert!(prov.contains("primary-key index image"));
        assert!(prov.contains("retry index image"));
        assert!(!prov.contains("two thirds"));
    }
}

#[test]
fn forced_checkpoint_streams_use_android_session_attendance() {
    let json = serde_json::json!({
        "config": {
            "study": {"android_devices": 3, "ios_devices": 1},
            "run": {"load_wall_s": 10.0, "clients": 2, "statements": 220.0, "forced_checkpoint_every": 2},
        },
        "raw": {"load_sessions": {"ends_by_session_s": [3.0, 9.0], "ends_s": [3.0, 9.0]}},
    });
    let parsed = chronicle_capacity_model::validation::parse_result(&json.to_string()).unwrap();
    // Session 0 owns Android devices 0 and 2. Session 1 owns Android 1 and iOS 3.
    assert_eq!(parsed["config"]["run"]["android_session_active_share"].as_f64(), Some(0.5));
    let mut cfg: Config = serde_json::from_value(parsed["config"].clone()).unwrap();
    let c = Coefficients::builtin();
    let key = "internal.fpi.sensor_index_insertion_images";
    let with_attendance = out(&evaluate(&cfg, &c), key);
    cfg.run.as_mut().unwrap().android_session_active_share = None;
    assert!(out(&evaluate(&cfg, &c), key) > with_attendance);

    let mut legacy = json;
    legacy["raw"]["load_sessions"].as_object_mut().unwrap().remove("ends_by_session_s");
    let parsed = chronicle_capacity_model::validation::parse_result(&legacy.to_string()).unwrap();
    assert!(parsed["config"]["run"].get("android_session_active_share").is_none());
}

/// Neon (77a9714c): the sensor indexes' leaf count already sums the primary key's and the retry index's leaves, and
/// the insertion and late terms multiplied it by the index count again, so in a short study with more streams than
/// leaves the images a checkpoint interval counted exceeded the pages the indexes have. Each interval's sensor-index
/// images stay within the open partition's index pages, and the retry index at most doubles them.
#[test]
fn touched_index_pages_never_exceed_the_indexes() {
    for days in [1.0, 3.0, 7.0, 30.0] {
        let mut c = default_study();
        c.study.android_devices = 200;
        c.study.ios_devices = 0;
        c.study.collection_days = days;
        c.upload.late_share = 0.2;
        c.schema.retry_index = true;
        let r = evaluate(&c, &Coefficients::builtin());
        let rounds = out(&r, "wal.checkpoints_per_day") * days;
        let per_iv = out(&r, "internal.fpi.sensor_index_images") / rounds;
        let parts = (days / 7.0).ceil().max(1.0);
        let pages = out(&r, "disk.sensor.indexes") / 8192.0 / parts;
        assert!(per_iv <= pages, "{days} days: {per_iv:.0} index images an interval for {pages:.0} index pages in a partition");
        let mut one = c.clone();
        one.schema.retry_index = false;
        let r1 = evaluate(&one, &Coefficients::builtin());
        let per1 = out(&r1, "internal.fpi.sensor_index_images") / rounds;
        assert!(per_iv <= 2.0 * per1 * 1.05, "{days} days: {per_iv:.0} images with the retry index against {per1:.0} without");
    }
}

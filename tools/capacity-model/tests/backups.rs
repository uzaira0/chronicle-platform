//! pgBackRest's repository when relations grow by more than one 1 GiB segment file a day.
//!
//! Neon's re-audit of 0151accd: an incremental counted only the last segment of each growing relation (x mod 1 GiB),
//! so a relation that grows 14 GB a day (the default study's sensor TOAST) added under 1 GiB per incremental. The
//! bench's 30-day pgBackRest exercise stays under 1 GiB in all, so `backup30_engines` cannot see it; this test crosses
//! the segment size. An incremental holds the day's growth and the pages an insert-triggered vacuum modified after their
//! backup (`model::vacuum_rewrite`). With block incremental (repo-block=y, the proposal's setting) it copies those
//! blocks plus the index and map pages measured per device-day, never more than the whole-segment copy; without it,
//! every changed 1 GiB segment whole (Neon's re-audit of db279ed1: block mode had come out larger than whole-file).

use chronicle_capacity_model::{Coefficients, Config, evaluate};

fn out(r: &chronicle_capacity_model::report::Report, k: &str) -> f64 {
    r.get(k).unwrap_or_else(|| panic!("no output {k}")).value
}

#[test]
fn incrementals_carry_every_new_segment() {
    let mut cfg = Config::from_toml(include_str!("../studies/default-pgbackrest.toml")).unwrap();
    assert!(cfg.backup.block_incremental, "the default study follows the proposal's repo-block=y");
    cfg.backup.block_incremental = false;
    assert_eq!(cfg.backup.engine, chronicle_capacity_model::input::BackupEngine::Pgbackrest);
    assert_eq!((cfg.study.collection_days, cfg.backup.full_every_days, cfg.backup.retention_full), (30.0, 7.0, 2));
    let r = evaluate(&cfg, &Coefficients::builtin());
    let sensor_per_day = out(&r, "disk.sensor.total") / 30.0;
    // the premise: the sensor table grows by many segments a day
    assert!(sensor_per_day > 4.0 * 1024f64.powi(3), "sensor table grows {sensor_per_day:.3e} B a day");
    // after the last backup (day 30) and its expire, the repository keeps the fulls of days 22 and 29 and the
    // incrementals of days 23-28 and 30; each incremental holds at least the day's new sensor bytes, all of them in
    // the one open partition (a 30-day study starting on the 1st)
    let full_30 = out(&r, "backup.full_copy");
    let fulls = full_30 * (22.0 + 29.0) / 30.0;
    let floor = fulls + 7.0 * sensor_per_day;
    let after = out(&r, "backup.per_location_after_expire");
    assert!(after >= 0.98 * floor, "after expire {after:.4e} B, below two fulls and seven days of new sensor data {floor:.4e} B");
    // and no incremental above the database: without block incremental a changed file is copied whole, and the
    // open partition's TOAST, vacuumed at the server's 0.2 (Neon, 90d6ef01), changes back to its older segments
    // (RESULTS.md, the one-full chain: repo1's daily copy grew with the open partition, 60 to 461 MB)
    let wal = out(&r, "wal.per_day");
    let db = out(&r, "disk.database");
    assert!(after <= fulls + 7.0 * db + 9.0 * wal, "after expire {after:.4e} B");
}

#[test]
fn incrementals_scale_with_the_data() {
    // twice the devices, twice the daily growth: the incremental part of the repository doubles (it did not when it
    // was capped at one segment per relation)
    let base = Config::from_toml(include_str!("../studies/default-pgbackrest.toml")).unwrap();
    let mut big = base.clone();
    big.study.android_devices *= 2;
    let c = Coefficients::builtin();
    let incr = |cfg: &Config| {
        let r = evaluate(cfg, &c);
        out(&r, "backup.per_location_after_expire") - out(&r, "backup.full_copy") * (22.0 + 29.0) / 30.0 - 9.0 * out(&r, "wal.per_day")
    };
    let (a, b) = (incr(&base), incr(&big));
    assert!(b / a > 1.8 && b / a < 2.2, "incremental part {a:.3e} B at 200 devices, {b:.3e} B at 400");
}

#[test]
fn block_incrementals_never_exceed_whole_segments() {
    // repo-block=y copies the changed blocks of a file, so it cannot hold more than copying each changed file whole;
    // both hold at least the day's growth. At db279ed1 block mode multiplied the default study's 14 GB a day of
    // TOAST growth by a 1.72 ratio fitted on a 30 MB a day run and came out 68 GB above whole-file mode after expire
    let cfg = Config::from_toml(include_str!("../studies/default-pgbackrest.toml")).unwrap();
    assert!(cfg.backup.block_incremental);
    let c = Coefficients::builtin();
    let r = evaluate(&cfg, &c);
    let mut whole_cfg = cfg.clone();
    whole_cfg.backup.block_incremental = false;
    let rw = evaluate(&whole_cfg, &c);
    let fulls = out(&r, "backup.full_copy") * (22.0 + 29.0) / 30.0;
    let growth = 7.0 * out(&r, "disk.database") / 30.0;
    let (block, whole) = (out(&r, "backup.per_location_after_expire"), out(&rw, "backup.per_location_after_expire"));
    assert!(block <= whole, "block {block:.4e} B above whole-segment {whole:.4e} B");
    assert!(block >= 0.97 * (fulls + growth), "block {block:.4e} B below two fulls and seven days' growth {:.4e} B", fulls + growth);
    assert!(out(&r, "backup.per_location") <= out(&rw, "backup.per_location"), "peak");
    // the rewrite follows the insert-vacuum scale factor that applies to each relation. The sensor TOAST, most of
    // the default study's bytes, takes its own reloption (toast.*, PROPOSAL 5.1: 0.02); without it PostgreSQL uses
    // the server's 0.2, the TOAST is vacuumed less often and more pages are backed up before their vacuum
    let mut sf = cfg.clone();
    sf.postgres.toast_vacuum_insert_scale_factor = 0.2;
    let b2 = out(&evaluate(&sf, &c), "backup.per_location_after_expire");
    assert!(b2 > block + 0.05 * growth, "TOAST at 0.2: {b2:.4e} B against {block:.4e} B at its reloption 0.02");
    // the residual is measured per device-day and small next to the growth at study scale
    let k = c.entry("backup.block_incr_residual_per_device_day").expect("coefficient").value;
    assert!(k > 0.0 && k * 200.0 * 7.0 < 0.01 * growth, "residual {k:.3e} B per device-day");
}

#[test]
fn vacuum_rewrite_matches_its_two_regimes() {
    use chronicle_capacity_model::model::vacuum_rewrite;
    // several vacuums a day: half the bytes between two vacuums
    assert_eq!(vacuum_rewrite(2.0, 10.0), 1.0);
    // one vacuum every four days of growth: all but the last day's half
    assert!((vacuum_rewrite(40.0, 10.0) - (10.0 - 100.0 / 80.0)).abs() < 1e-12);
    // continuous at t = g and never above the growth
    assert!((vacuum_rewrite(10.0, 10.0) - 5.0).abs() < 1e-12);
    assert!(vacuum_rewrite(1e12, 10.0) < 10.0);
    assert_eq!(vacuum_rewrite(5.0, 0.0), 0.0);
}

#[test]
fn a_partition_closing_on_an_incremental_day_keeps_its_last_writes() {
    // Sol's re-audit of db279ed1: weekly partitions from phase 0 close on days 7, 14, 21 and 28; the fulls are on
    // days 1, 8, 15, 22 and 29, so day 28's incremental crosses a boundary. The closed partition's last day of writes
    // is still in it and must be copied, in both modes: the retained incrementals hold at least seven days' growth
    for block in [true, false] {
        let mut cfg = Config::from_toml(include_str!("../studies/default-pgbackrest.toml")).unwrap();
        cfg.schema.partition = chronicle_capacity_model::input::Partition::Week;
        cfg.study.partition_phase_days = 0.0;
        cfg.backup.block_incremental = block;
        let r = evaluate(&cfg, &Coefficients::builtin());
        let fulls = out(&r, "backup.full_copy") * (22.0 + 29.0) / 30.0;
        let growth = 7.0 * out(&r, "disk.sensor.total") / 30.0;
        let after = out(&r, "backup.per_location_after_expire");
        assert!(after >= 0.99 * (fulls + growth), "block {block}: after expire {after:.4e} B below two fulls and seven days of sensor growth {:.4e} B", fulls + growth);
    }
}

#[test]
fn a_block_incremental_holds_at_least_the_days_growth() {
    // Neon (90d6ef01): the residual's low end is negative (-752 kB a device-day, one chain's mean), and with it a
    // 200-iPhone study writing 1,000 Screen Time rows a device-day (about 52 MB a day) had negative incrementals.
    // At the residual's low end the repository after expire still holds two fulls and seven days of growth.
    let mut cfg = Config::from_toml(include_str!("../studies/default-ios.toml")).unwrap();
    for e in cfg.events.iter_mut().filter(|e| e.layout == "ios_screen_time_captures") {
        e.rows_per_device_day = 1000.0;
    }
    assert!(cfg.backup.block_incremental);
    let base = Coefficients::builtin();
    let lo = base.entry("backup.block_incr_residual_per_device_day").expect("coefficient").lo;
    assert!(lo < 0.0, "the premise: a negative low end ({lo})");
    let c = Coefficients::from_vec(base.all().cloned().map(|mut k| {
        if k.key == "backup.block_incr_residual_per_device_day" {
            (k.value, k.hi) = (lo, lo);
        }
        k
    }).collect(), "residual at its low end");
    let r = evaluate(&cfg, &c);
    let growth = 7.0 * out(&r, "disk.database") / 30.0;
    let fulls = out(&r, "backup.full_copy") * (22.0 + 29.0) / 30.0;
    let after = out(&r, "backup.per_location_after_expire");
    assert!(after >= 0.99 * (fulls + growth), "after expire {after:.4e} B below two fulls and seven days' growth {:.4e} B", fulls + growth);
}

#[test]
fn freeze_images_follow_the_checkpoint_and_vacuum_order() {
    use chronicle_capacity_model::model::freeze_imaged_share;
    // vacuums far apart next to the checkpoints: nearly every page waits for a checkpoint before its vacuum
    assert!(freeze_imaged_share(1e12, 1e6, 0.2, 1e8, true) > 0.99);
    // vacuums far more often than checkpoints: few pages see a checkpoint before their vacuum, but the pages after
    // the last vacuum are imaged by the close's VACUUM (FREEZE)
    let s = freeze_imaged_share(1e9, 1e5, 0.0, 1e8, true);
    assert!(s > 0.0 && s < 0.01, "{s}");
    // one regime each side of T = g: 1 - g / 2T at T = 4g, T / 2g at T = g / 4 (no growth term, a long relation)
    assert!((freeze_imaged_share(1e15, 4.0, 0.0, 1.0, true) - 0.875).abs() < 1e-6);
    assert!((freeze_imaged_share(1e15, 0.25, 0.0, 1.0, true) - 0.125).abs() < 1e-6);
    assert_eq!(freeze_imaged_share(0.0, 1.0, 0.2, 1.0, true), 0.0);
    // a relation below its insert-vacuum threshold all study (a few hundred record rows) is imaged only by a close
    // vacuum, which an unpartitioned record table does not have (Sol, 77a9714c)
    assert_eq!(freeze_imaged_share(1e6, 1e7, 0.02, 1e5, false), 0.0);
    assert_eq!(freeze_imaged_share(1e6, 1e7, 0.02, 1e5, true), 1.0);
    assert_eq!(freeze_imaged_share(750.0, 1000.0, 0.0, 100.0, false), 0.0);
    assert_eq!(freeze_imaged_share(750.0, 1000.0, 0.0, 100.0, true), 1.0);
}

#[test]
fn only_a_scheduled_partition_close_adds_freeze_images() {
    use chronicle_capacity_model::input::{Partition, SensorLayout};
    let coeff = Coefficients::builtin();
    let mut cfg = Config::default();
    cfg.study.collection_days = 3.0;
    cfg.study.android_devices = 1;
    cfg.study.screen_on_only = false;
    cfg.events.clear();
    cfg.sensors.truncate(1);
    cfg.sensors[0].every_s = 86_400.0;
    let key = "internal.fpi.freeze";
    let inside_one_week = out(&evaluate(&cfg, &coeff), key);
    cfg.schema.partition = Partition::None;
    assert_eq!(inside_one_week, out(&evaluate(&cfg, &coeff), key));

    cfg.schema.partition = Partition::Week;
    cfg.study.partition_phase_days = 6.0;
    assert!(out(&evaluate(&cfg, &coeff), key) > inside_one_week);

    cfg.schema.sensor_layout = SensorLayout::S4;
    let unpartitioned = out(&evaluate(&cfg, &coeff), key);
    cfg.schema.partition = Partition::None;
    assert_eq!(unpartitioned, out(&evaluate(&cfg, &coeff), key));
}

#[test]
fn restic_prices_closed_and_open_motion_from_the_utc_calendar() {
    let coeff = Coefficients::builtin();
    let mut cfg = Config::default();
    cfg.study.android_devices = 4;
    cfg.study.collection_days = 2.0;
    cfg.study.start_utc = Some("2027-01-02T00:00:00Z".parse().unwrap());
    cfg.study.erasures_per_month = 0.0;
    cfg.events.clear();
    cfg.sensors.truncate(6);

    let closed_rate = coeff.entry("backup.item115_motion_closed_repo_bytes_per_reading").unwrap().value;
    let open_rate = coeff.entry("backup.item115_motion_open_repo_bytes_per_reading").unwrap().value;
    // Saturday's nightly has 3 hours open. Sunday's closes Saturday and has the next 3 hours open.
    // Monday's nightly catches the end of collection with one full day open.
    let expected = (closed_rate + 1.25 * open_rate) * 4.0 * 6.0 * 960.0 * 1500.0;
    let r = evaluate(&cfg, &coeff);
    let actual = out(&r, "backup.per_location");
    assert!((actual / expected - 1.0).abs() < 1e-9, "{actual} B vs {expected} B");

    cfg.study.start_utc = Some("2027-01-04T00:00:00Z".parse().unwrap());
    cfg.backup.keep_days = 1;
    cfg.backup.keep_weeks = 0;
    cfg.backup.keep_months = 0;
    let r = evaluate(&cfg, &coeff);
    let one_day = open_rate * 4.0 * 6.0 * 960.0 * 1500.0;
    assert!((out(&r, "backup.per_location") / one_day - 3.125).abs() < 1e-9);
    assert!((out(&r, "backup.per_location_after_expire") / one_day - 2.0).abs() < 1e-9);

    cfg.study.screen_on_only = false;
    let r = evaluate(&cfg, &coeff);
    let item115 = |p: &String| p.contains("item 115 prices");
    assert!(!r.get("backup.per_location").unwrap().prov.iter().any(item115));
}

#[test]
fn restic_uses_the_v23_record_archive_only_for_the_matching_android_study() {
    let coeff = Coefficients::builtin();
    let mut cfg = Config::default();
    let key = "backup.per_location";
    let source = |r: &chronicle_capacity_model::report::Report| {
        r.get(key).unwrap().prov.iter().any(|p| p.contains("V23 record archive had 635"))
    };
    assert!(source(&evaluate(&cfg, &coeff)));
    cfg.study.ios_devices = 10;
    assert!(!source(&evaluate(&cfg, &coeff)));
    cfg.study.ios_devices = 0;
    cfg.events[0].rows_per_device_day *= 2.0;
    assert!(!source(&evaluate(&cfg, &coeff)));
}

#[test]
fn a_monthly_boundary_inside_an_incremental_keeps_both_partitions_writes() {
    // Neon (90d6ef01): a month partition closes at day 30.44, so day 31's incremental holds 0.44 days written to the
    // closing partition and 0.56 to the new one. A 35-day study with fulls on days 1, 8, 15, 22 and 29 keeps the
    // fulls of 22 and 29 and the incrementals of days 23-28 and 30-35: twelve days of growth, in both modes
    for block in [true, false] {
        let mut cfg = Config::from_toml(include_str!("../studies/default-pgbackrest.toml")).unwrap();
        cfg.study.collection_days = 35.0;
        cfg.study.partition_phase_days = 0.0;
        cfg.backup.block_incremental = block;
        let r = evaluate(&cfg, &Coefficients::builtin());
        let fulls = out(&r, "backup.full_copy") * (22.0 + 29.0) / 35.0;
        let growth = 12.0 * out(&r, "disk.sensor.total") / 35.0;
        let after = out(&r, "backup.per_location_after_expire");
        assert!(after >= 0.99 * (fulls + growth), "block {block}: after expire {after:.4e} B below two fulls and twelve days of sensor growth {:.4e} B", fulls + growth);
    }
}

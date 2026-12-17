//! The storage-options page's numbers, computed at build time (user, 9 Dec: the page reads precomputed results and
//! runs no model). Every choice the page offers is a fixed list here; `run` evaluates the model on every combination
//! and `write` stores the results for the page to look up:
//!
//! - `grid-meta.json`: choices, output units and sources, and the page's other model figures;
//! - `grid-<layout>.bin`: little-endian float32 triples and uint16 label/source variants, followed by the three
//!   free-space triples in float64 to preserve precision when changing disk sizes;
//! - `grid-<layout>-checks.json`: output ordering and the CLI's ordered check lines for the 16 disk pairs;
//! - `grid-bars.bin`: sensor bytes, record bytes and readings per layout and combination.
//!
//! Disk sizes affect only free space and status. Each study runs once, then the model's own checks run at each
//! disk pair. Keeping their formatted text preserves rounding, wording and order exactly.

use crate::input::{
    BackupEngine, Codec, Config, Enrollment, Partition, Sensor, SensorLayout, SensorMode,
};
use crate::report::{Check, Out, Report};
use crate::{Coefficients, evaluate};
use chrono::{Datelike, NaiveDate};
use serde::Serialize;
use std::collections::HashMap;

pub const ANDROID: [u32; 4] = [0, 50, 200, 1000];
pub const IOS: [u32; 2] = [0, 200];
pub const COLLECTION: [f64; 5] = [7.0, 30.0, 91.0, 182.0, 365.0];
/// Rolling enrolment: days from the first device's start to the last device's end (`study_days`); devices join over
/// the span less one collection length. Offered where the span is longer than the collection.
pub const SPANS: [f64; 2] = [182.0, 365.0];
/// Screen-on hours, or None for sensors all day.
pub const SCREEN: [Option<f64>; 2] = [Some(8.0), None];
pub const SENSOR_SETS: [&str; 4] = ["decided", "today", "accel30", "none"];
pub const ENGINES: [BackupEngine; 4] = [
    BackupEngine::PgdumpRestic,
    BackupEngine::Pgbackrest,
    BackupEngine::PgdumpPartitioned,
    BackupEngine::PgdumpFull,
];
pub const DATA_DISK_GB: [f64; 4] = [500.0, 1000.0, 2000.0, 4000.0];
/// Outputs shifted by a change in disk size. The second and third values of each triple are the CLI's range.
pub const FREE_SPACE: [(&str, &str); 3] = [
    ("disk.data_disk_free", "data"),
    ("disk.data_disk_free_after_reserve", "data"),
    ("backup.disk_free", "backup"),
];
/// Each backup location's disk (both locations the same size).
pub const BACKUP_DISK_GB: [f64; 4] = [2000.0, 4000.0, 8000.0, 16000.0];

/// The page's layouts: id, sensor layout, codec, partitioning.
pub const LAYOUTS: [(&str, SensorLayout, Codec, Partition); 6] = [
    ("slim", SensorLayout::S1, Codec::Pcodec, Partition::None),
    ("arr", SensorLayout::S2a, Codec::Pcodec, Partition::None),
    ("raw", SensorLayout::S3a, Codec::Pcodec, Partition::None),
    (
        "zstd",
        SensorLayout::S4,
        Codec::Zstd19Plain,
        Partition::None,
    ),
    ("pco", SensorLayout::S5, Codec::Pcodec, Partition::Week),
    ("day", SensorLayout::S6b, Codec::Pcodec, Partition::None),
];

/// (Android, iOS) pairs, a study with no devices left out.
pub fn devices() -> Vec<(u32, u32)> {
    ANDROID
        .iter()
        .flat_map(|a| IOS.iter().map(move |i| (*a, *i)))
        .filter(|(a, i)| a + i > 0)
        .collect()
}

/// (collection days, rolling span or None for together).
pub fn calendar() -> Vec<(f64, Option<f64>)> {
    COLLECTION
        .iter()
        .flat_map(|c| {
            std::iter::once((*c, None)).chain(
                SPANS
                    .iter()
                    .filter(move |s| **s > *c)
                    .map(move |s| (*c, Some(*s))),
            )
        })
        .collect()
}

/// Combinations per layout, in the order of `index`.
pub fn per_layout() -> usize {
    devices().len() * calendar().len() * SCREEN.len() * SENSOR_SETS.len() * ENGINES.len()
}

/// Position of a combination within a layout's file.
pub fn index(dev: usize, cal: usize, screen: usize, sensors: usize, engine: usize) -> usize {
    (((dev * calendar().len() + cal) * SCREEN.len() + screen) * SENSOR_SETS.len() + sensors)
        * ENGINES.len()
        + engine
}

fn sensors_of(set: &str) -> Vec<Sensor> {
    let mut s = Config::default().sensors;
    match set {
        "decided" => {}
        // today's app settings: every motion sensor at 5 Hz, a 30 s burst every 300 s (PROPOSAL 3.2)
        "today" => {
            for x in s.iter_mut().filter(|x| x.mode == SensorMode::Schedule) {
                x.hz = 5.0;
                x.burst_s = 30.0;
                x.every_s = 300.0;
            }
        }
        // PROPOSAL 3.2's 30 Hz case: the accelerometer at 30 Hz back to back, the other motion sensors as today
        "accel30" => {
            s = Config::from_toml(include_str!("../studies/accel30-allday.toml"))
                .expect("accel30-allday.toml")
                .sensors
        }
        "none" => {
            for x in s.iter_mut() {
                x.on = false;
            }
        }
        _ => unreachable!("sensor set {set}"),
    }
    s
}

/// The configuration of one combination: the default study with the page's choices applied.
pub fn config(
    layout: usize,
    dev: usize,
    cal: usize,
    screen: usize,
    sensors: usize,
    engine: usize,
) -> Config {
    let mut c = Config::from_toml(include_str!("../studies/default.toml")).expect("default.toml");
    let (a, i) = devices()[dev];
    c.study.android_devices = a;
    c.study.ios_devices = i;
    let (days, span) = calendar()[cal];
    c.study.collection_days = days;
    c.study.enrollment = if span.is_some() {
        Enrollment::Rolling
    } else {
        Enrollment::Together
    };
    c.study.study_days = span.unwrap_or(0.0);
    c.study.partition_phase_days = 0.0;
    match SCREEN[screen] {
        Some(h) => {
            c.study.screen_on_only = true;
            c.study.screen_on_hours = h;
        }
        None => c.study.screen_on_only = false,
    }
    c.sensors = sensors_of(SENSOR_SETS[sensors]);
    c.backup.engine = ENGINES[engine];
    let (_, sl, codec, part) = LAYOUTS[layout];
    c.schema.sensor_layout = sl;
    c.schema.codec = codec;
    c.schema.partition = part;
    c
}

/// A combination's outputs with the disk sizes applied the way the model applies them (free = disk - used), and its
/// check lines for those sizes from the model's own `checks`.
pub fn with_disks(
    cfg: &Config,
    rep: &Report,
    data_gb: f64,
    backup_gb: f64,
) -> (Config, Vec<Out>, Vec<Check>) {
    const GB: f64 = 1e9;
    let mut c = cfg.clone();
    c.host.data_disk_gb = data_gb;
    c.host.backup_disk_gb = backup_gb;
    c.host.second_backup_disk_gb = backup_gb;
    let get = |k: &str| {
        rep.outputs
            .iter()
            .find(|o| o.key == k)
            .map(|o| (o.value, o.lo, o.hi))
    };
    let mut outs = rep.outputs.clone();
    for o in &mut outs {
        let data = match FREE_SPACE.iter().find(|(key, _)| *key == o.key) {
            Some((_, disk)) => *disk == "data",
            None => continue,
        };
        let (disk, old_disk) = if data {
            (data_gb, cfg.host.data_disk_gb)
        } else {
            (backup_gb, cfg.host.backup_disk_gb)
        };
        let delta = (disk - old_disk) * GB;
        o.lo += delta;
        o.hi += delta;
        let used = get(if data {
            "disk.data_disk_used"
        } else {
            "backup.per_location"
        })
        .unwrap()
        .0;
        let reserve = if o.key == "disk.data_disk_free_after_reserve" {
            get("disk.repack_reserve").map_or(0.0, |r| r.0)
        } else {
            0.0
        };
        o.value = disk * GB - used - reserve;
    }
    let checks = crate::model::checks(&c, &outs);
    (c, outs, checks)
}

/// A check line in CLI order. Values can be fixed, depend on one disk, or depend on both.
struct CheckChoices {
    axis: u8,
    values: Vec<Check>,
}

/// One layout's rows and their checks.
#[derive(Default)]
pub struct LayoutTable {
    rows: Vec<Vec<Out>>,
    checks: Vec<Vec<CheckChoices>>,
}

impl LayoutTable {
    pub fn append(&mut self, mut part: Self) {
        self.rows.append(&mut part.rows);
        self.checks.append(&mut part.checks);
    }
}

/// Every combination of one layout, combinations `from..to`.
pub fn run(layout: usize, from: usize, to: usize, coef: &Coefficients) -> LayoutTable {
    let mut t = LayoutTable::default();
    let (nd, nc, ns, nx, ne) = (
        devices().len(),
        calendar().len(),
        SCREEN.len(),
        SENSOR_SETS.len(),
        ENGINES.len(),
    );
    let mut i = 0;
    for dev in 0..nd {
        for cal in 0..nc {
            for screen in 0..ns {
                for sensors in 0..nx {
                    for engine in 0..ne {
                        if i >= from && i < to {
                            debug_assert_eq!(i, index(dev, cal, screen, sensors, engine));
                            let cfg = config(layout, dev, cal, screen, sensors, engine);
                            let rep = evaluate(&cfg, coef);
                            push(&mut t, &cfg, &rep);
                        }
                        i += 1;
                    }
                }
            }
        }
    }
    t
}

fn push(t: &mut LayoutTable, cfg: &Config, rep: &Report) {
    let per_disk: Vec<Vec<Check>> = DATA_DISK_GB
        .iter()
        .flat_map(|d| BACKUP_DISK_GB.iter().map(move |b| (*d, *b)))
        .map(|(d, b)| with_disks(cfg, rep, d, b).2)
        .collect();
    let n = per_disk[0].len();
    let nb = BACKUP_DISK_GB.len();
    assert!(
        per_disk.iter().all(|c| c.len() == n),
        "the disk choices change which checks there are"
    );
    t.checks.push(
        (0..n)
            .map(|j| {
                let line = |i: usize| &per_disk[i][j];
                let same = |a: usize, b: usize| {
                    line(a).level == line(b).level && line(a).text == line(b).text
                };
                let all = 0..per_disk.len();
                let (axis, values) = if all.clone().all(|i| same(i, 0)) {
                    (0, vec![line(0).clone()])
                } else if all.clone().all(|i| same(i, i / nb * nb)) {
                    (1, all.step_by(nb).map(|i| line(i).clone()).collect())
                } else if all.clone().all(|i| same(i, i % nb)) {
                    (2, (0..nb).map(|i| line(i).clone()).collect())
                } else {
                    (3, all.map(|i| line(i).clone()).collect())
                };
                CheckChoices { axis, values }
            })
            .collect(),
    );
    t.rows.push(
        rep.outputs
            .iter()
            .filter(|o| !o.key.starts_with("internal."))
            .cloned()
            .collect(),
    );
}

#[derive(Serialize)]
struct KeyMeta<'a> {
    key: &'a str,
    unit: crate::report::Unit,
    section: &'a str,
    validation: &'a str,
}

/// Writes the page's files from every layout's table. Returns (file, bytes) written.
pub fn write(
    dir: &str,
    tables: &[LayoutTable],
    extra: serde_json::Value,
) -> std::io::Result<Vec<(String, usize)>> {
    std::fs::create_dir_all(dir)?;
    let mut keys = Vec::new();
    let mut pos = HashMap::new();
    for o in tables.iter().flat_map(|t| t.rows.iter().flatten()) {
        let i = *pos.entry(o.key.as_str()).or_insert_with(|| {
            keys.push(KeyMeta {
                key: &o.key,
                unit: o.unit,
                section: &o.section,
                validation: &o.validation,
            });
            keys.len() - 1
        });
        assert_eq!(
            (keys[i].unit, keys[i].section, keys[i].validation),
            (o.unit, o.section.as_str(), o.validation.as_str()),
            "metadata for {}",
            o.key
        );
    }
    let nk = keys.len();
    let mut written = Vec::new();
    let mut bars = Vec::new();
    let mut put = |name: String, bytes: &[u8]| -> std::io::Result<()> {
        std::fs::write(format!("{dir}/{name}"), bytes)?;
        written.push((name, bytes.len()));
        Ok(())
    };
    for (li, t) in tables.iter().enumerate() {
        let n = t.rows.len();
        let mut floats = vec![f32::NAN; n * nk * 3];
        let mut variants = vec![u16::MAX; n * nk];
        let mut free = Vec::with_capacity(n * FREE_SPACE.len() * 24);
        let mut variant_ids = vec![HashMap::new(); nk];
        let mut variant_tables = vec![Vec::new(); nk];
        let mut order_ids = HashMap::new();
        let mut orders = Vec::new();
        let mut row_orders = Vec::with_capacity(n);
        for (ci, row) in t.rows.iter().enumerate() {
            let mut order = Vec::with_capacity(row.len());
            for o in row {
                let ki = pos[o.key.as_str()];
                order.push(ki);
                let slot = ci * nk + ki;
                floats[slot * 3..slot * 3 + 3].copy_from_slice(&[
                    o.value as f32,
                    o.lo as f32,
                    o.hi as f32,
                ]);
                let variant = (o.label.as_str(), o.prov.as_slice());
                variants[slot] = *variant_ids[ki].entry(variant).or_insert_with(|| {
                    let next = u16::try_from(variant_tables[ki].len()).unwrap();
                    assert_ne!(next, u16::MAX);
                    variant_tables[ki].push(variant);
                    next
                });
            }
            let next = orders.len();
            let oi = *order_ids.entry(order.clone()).or_insert(next);
            if oi == next {
                orders.push(order);
            }
            row_orders.push(oi);
            for (key, _) in FREE_SPACE {
                let o = row
                    .iter()
                    .find(|o| o.key == key)
                    .expect("a separate disk has a free-space output");
                for v in [o.value, o.lo, o.hi] {
                    free.extend_from_slice(&v.to_le_bytes());
                }
            }
            for k in ["disk.sensor.total", "disk.records.total", "readings_total"] {
                let x = row.iter().find(|o| o.key == k).map_or(0.0, |o| o.value) as f32;
                bars.extend_from_slice(&x.to_le_bytes());
            }
        }
        let mut binary = Vec::with_capacity(n * nk * 14 + free.len());
        for f in floats {
            binary.extend_from_slice(&f.to_le_bytes());
        }
        for v in variants {
            binary.extend_from_slice(&v.to_le_bytes());
        }
        binary.extend(free);
        let mut lines = Vec::new();
        let mut line_ids = HashMap::new();
        let checks: Vec<Vec<(u8, Vec<usize>)>> = t
            .checks
            .iter()
            .map(|row| {
                row.iter()
                    .map(|line| {
                        let ids = line
                            .values
                            .iter()
                            .map(|c| {
                                let pair = (c.level.as_str(), c.text.as_str());
                                *line_ids.entry(pair).or_insert_with(|| {
                                    lines.push(pair);
                                    lines.len() - 1
                                })
                            })
                            .collect();
                        (line.axis, ids)
                    })
                    .collect()
            })
            .collect();

        let layout = LAYOUTS[li].0;
        put(format!("grid-{layout}.bin"), &binary)?;
        let json = serde_json::json!({
            "variants": variant_tables, "lines": lines, "checks": checks, "orders": orders, "row_orders": row_orders,
        });
        put(
            format!("grid-{layout}-checks.json"),
            &serde_json::to_vec(&json)?,
        )?;
    }
    put("grid-bars.bin".into(), &bars)?;
    let defaults =
        Config::from_toml(include_str!("../studies/default.toml")).expect("default.toml");
    let meta = serde_json::json!({
        "choices": {
            "android": ANDROID, "ios": IOS, "devices": devices(), "collection_days": COLLECTION, "spans": SPANS,
            "calendar": calendar(), "screen_on_hours": SCREEN, "sensor_sets": SENSOR_SETS,
            "sensor_set_sensors": SENSOR_SETS.iter().map(|s| sensors_of(s)).collect::<Vec<_>>(),
            "engines": ENGINES, "layouts": LAYOUTS.iter().map(|l| l.0).collect::<Vec<_>>(),
            "data_disk_gb": DATA_DISK_GB, "backup_disk_gb": BACKUP_DISK_GB, "per_layout": per_layout(),
        },
        "defaults": {
            "android": defaults.study.android_devices, "ios": defaults.study.ios_devices,
            "collection_days": defaults.study.collection_days, "screen_on_hours": defaults.study.screen_on_hours,
            "engine": defaults.backup.engine, "layout": "pco", "sensor_set": "decided",
            "data_disk_gb": defaults.host.data_disk_gb, "backup_disk_gb": defaults.host.backup_disk_gb,
        },
        "free_space": FREE_SPACE,
        "keys": keys,
        "extra": extra,
    });
    put("grid-meta.json".into(), &serde_json::to_vec(&meta)?)?;
    Ok(written)
}

/// Reference-study peak for each midnight start in the illustrative calendar year.
fn backup_calendar(default: &Config, coef: &Coefficients) -> serde_json::Value {
    let start = crate::backup_calendar::illustrative_start_utc();
    let year = start.year();
    let first = NaiveDate::from_ymd_opt(year, 1, 1).unwrap();
    let mut cfg = default.clone();
    let erasures = [default.study.erasures_per_month, 0.0];
    let mut worst = [(start, f64::NEG_INFINITY); 2];
    let mut dates = 0;
    for date in first.iter_days().take_while(|date| date.year() == year) {
        let first_upload = date.and_hms_opt(0, 0, 0).unwrap().and_utc();
        cfg.study.start_utc = Some(first_upload);
        for (rate, bound) in erasures.into_iter().zip(&mut worst) {
            cfg.study.erasures_per_month = rate;
            let peak = evaluate(&cfg, coef)
                .get("backup.per_location")
                .expect("backup peak")
                .value;
            if peak > bound.1 {
                *bound = (first_upload, peak);
            }
        }
        dates += 1;
    }
    serde_json::json!({
        "start": start, "dates": dates, "erasures_per_month": erasures[0],
        "worst_start": worst[0].0, "worst_peak_bytes": worst[0].1,
        "no_erasures_peak_bytes": worst[1].1,
    })
}

/// The page's other model figures, which used to be computed in the browser: each layout's bytes per reading for one
/// 3-value accelerometer at 5 and 50 Hz (the layout cards), the key-cost bars, RESULTS.md's measured rows, the range
/// note and the server settings no estimate depends on.
pub fn page_extra(coef: &Coefficients) -> serde_json::Value {
    let per_reading = |li: usize, hz: f64| {
        let mut c = Config::default();
        c.study.android_devices = 200;
        c.study.collection_days = 30.0;
        c.study.screen_on_only = true;
        c.study.screen_on_hours = 8.0;
        let mut s = c.sensors[0].clone();
        s.hz = hz;
        s.burst_s = 30.0;
        s.every_s = 30.0;
        c.sensors = vec![s];
        c.events = vec![];
        let (_, sl, codec, part) = LAYOUTS[li];
        c.schema.sensor_layout = sl;
        c.schema.codec = codec;
        c.schema.partition = part;
        evaluate(&c, coef)
            .outputs
            .iter()
            .find(|o| o.key == "disk.sensor.per_reading")
            .map_or(f64::NAN, |o| o.value)
    };
    let cards: Vec<(f64, f64)> = (0..LAYOUTS.len())
        .map(|li| (per_reading(li, 5.0), per_reading(li, 50.0)))
        .collect();
    // key cost per stored reading: each key kind, shared by 1, 150 or 600 readings (the page's choices), on 1 to 6 indexes
    let kinds = ["4", "8", "16v4", "16v7", "37"];
    let shares = [1.0, 150.0, 600.0];
    let key_cost: Vec<Vec<Vec<f64>>> = kinds
        .iter()
        .map(|k| {
            shares
                .iter()
                .map(|s| {
                    (1..=6)
                        .map(|n| crate::model::key_cost(k, *s, n, coef))
                        .collect()
                })
                .collect()
        })
        .collect();
    let default = Config::from_toml(include_str!("../studies/default.toml")).expect("default.toml");
    let phase_backup: Vec<_> = [0.0, 3.0, 6.0]
        .iter()
        .map(|phase| {
            let mut cfg = default.clone();
            cfg.study.partition_phase_days = *phase;
            (
                *phase,
                evaluate(&cfg, coef)
                    .get("backup.per_location")
                    .expect("backup peak")
                    .value,
            )
        })
        .collect();
    assert!(default.events.iter().all(|e| e.on));
    serde_json::json!({
        "coefficients_generated": coef.generated,
        "events": default.events,
        "phase_backup": phase_backup,
        "backup_calendar": backup_calendar(&default, coef),
        "layout_cards": cards,
        "key_cost": {"kinds": kinds, "shares": shares, "cost": key_cost},
        "results_checks": serde_json::from_str::<serde_json::Value>(&crate::model::results_checks_json()).unwrap_or_default(),
        "range": crate::report::RANGE_NOTE,
        "server_only": crate::input::SERVER_ONLY.iter().map(|(k, w)| serde_json::json!([k, w])).collect::<Vec<_>>(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_choices_count_as_agreed() {
        // (a) of 9 Dec: 7 device pairs, 12 calendars, 2 screen settings, 4 sensor sets, 4 engines, 6 layouts
        assert_eq!(
            (
                devices().len(),
                calendar().len(),
                per_layout() * LAYOUTS.len()
            ),
            (7, 12, 16_128)
        );
        // the rolling span is offered only where it is longer than the collection
        assert!(calendar().iter().all(|(c, s)| s.is_none_or(|s| s > *c)));
        let i = index(6, 11, 1, 3, 3);
        assert_eq!(i, per_layout() - 1);
    }

    #[test]
    fn the_default_combination_is_the_default_study() {
        // the page's start: 200 Android, 1 month together, screen-on 8 h, the decided sensors, A + B, weekly pcodec
        let dev = devices().iter().position(|d| *d == (200, 0)).unwrap();
        let cal = calendar().iter().position(|c| *c == (30.0, None)).unwrap();
        let cfg = config(4, dev, cal, 0, 0, 0);
        let def = Config::from_toml(include_str!("../studies/default.toml")).unwrap();
        let c = Coefficients::builtin();
        assert_eq!(
            serde_json::to_value(evaluate(&cfg, &c)).unwrap(),
            serde_json::to_value(evaluate(&def, &c)).unwrap()
        );
    }

    #[test]
    fn disk_outputs_and_checks_follow_the_model() {
        // the page's disk choices change no model run: free space and the checks from with_disks equal a model run
        // made at those sizes
        let c = Coefficients::builtin();
        let cfg = config(4, 3, 3, 0, 0, 1);
        let rep = evaluate(&cfg, &c);
        for (d, b) in DATA_DISK_GB
            .iter()
            .flat_map(|d| BACKUP_DISK_GB.iter().map(move |b| (*d, *b)))
        {
            let (c2, outs, checks) = with_disks(&cfg, &rep, d, b);
            let direct = evaluate(&c2, &c);
            for k in [
                "disk.data_disk_free",
                "disk.data_disk_free_after_reserve",
                "backup.disk_free",
            ] {
                let a = outs.iter().find(|o| o.key == k).unwrap();
                let x = direct.outputs.iter().find(|o| o.key == k).unwrap();
                assert!(
                    (a.value - x.value).abs() <= 1e-6 * x.value.abs().max(1.0)
                        && (a.lo - x.lo).abs() <= 1e-6 * x.lo.abs().max(1.0)
                        && (a.hi - x.hi).abs() <= 1e-6 * x.hi.abs().max(1.0),
                    "{k} at {d}/{b}"
                );
            }
            let t = |v: &[Check]| {
                v.iter()
                    .map(|c| (c.level.clone(), c.text.clone()))
                    .collect::<Vec<_>>()
            };
            assert_eq!(t(&checks), t(&direct.checks), "checks at {d}/{b}");
        }
    }
}

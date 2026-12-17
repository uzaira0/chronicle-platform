//! gen-coefficients: writes data/coefficients.toml from the benchmark logs, RESULTS.md and the calibration runs.
//!
//! Inputs (nothing is typed in by hand; assumptions are listed in `assumptions()` with their reasons):
//! - `<bench>/logs/sensor_results.jsonl`, `key_results.jsonl`, `event_results.jsonl`: the runs behind RESULTS.md;
//! - `<bench>/RESULTS.md`: checked to contain each measured figure taken from the logs (the provenance tag names
//!   its section);
//! - `<calib>/payload.jsonl`: payload, wire and stream-day bytes per profile, rate and burst size;
//! - `<calib>/probe-*.json`: Rust codec, DEFLATE and export probes;
//! - `<calib>/runs/C*/result.json`: calibration runs of the run driver (`driver/capdrive.py`).

use chronicle_capacity_model::coeff::{Coef, CoefFile};
use serde_json::Value;
use std::collections::BTreeMap;

pub(crate) struct G {
    out: Vec<Coef>,
    results_md: String,
}

/// Lines of a probe's JSONL output. Every file read here is a required calibration input: an absent or unreadable
/// file, or a line that cannot be read, stops the generator (it no longer yields no rows).
fn jsonl(path: &str) -> Vec<Value> {
    let s = std::fs::read_to_string(path).unwrap_or_else(|e| panic!("required calibration input {path}: {e}"));
    s.lines()
        .filter(|l| !l.trim().is_empty())
        .enumerate()
        .map(|(i, l)| chronicle_capacity_model::validation::parse_result(l).unwrap_or_else(|e| panic!("{path} line {}: {e}", i + 1)))
        .collect()
}

fn f(v: &Value, path: &[&str]) -> Option<f64> {
    let mut x = v;
    for p in path {
        x = x.get(*p)?;
    }
    x.as_f64()
}

/// Least squares y = a + b x; returns (a, b, relative residuals).
fn linfit(pts: &[(f64, f64)]) -> (f64, f64, Vec<f64>) {
    let n = pts.len() as f64;
    let sx: f64 = pts.iter().map(|p| p.0).sum();
    let sy: f64 = pts.iter().map(|p| p.1).sum();
    let sxx: f64 = pts.iter().map(|p| p.0 * p.0).sum();
    let sxy: f64 = pts.iter().map(|p| p.0 * p.1).sum();
    let b = (n * sxy - sx * sy) / (n * sxx - sx * sx);
    let a = (sy - b * sx) / n;
    let r = pts.iter().map(|p| (p.1 - (a + b * p.0)) / p.1).collect();
    (a, b, r)
}

impl G {
    fn push(&mut self, key: impl Into<String>, value: f64, lo: f64, hi: f64, unit: &str, source: impl Into<String>) {
        let (lo, hi) = (lo.min(value), hi.max(value));
        let key_s: String = key.into();
        self.out.push(Coef {
            key: key_s.clone(),
            value,
            lo,
            hi,
            unit: unit.into(),
            source: source.into(),
            // the MEASURE-QUEUE item numbers come from data/measure-queue.toml, the one map
            queue: chronicle_capacity_model::queue::for_coefficient(&key_s),
            note: String::new(),
        });
    }

    /// A figure from the logs that RESULTS.md also prints (checked as text, formatted as RESULTS does).
    fn check_results(&self, shown: &str, section: &str) -> String {
        if self.results_md.contains(shown) {
            format!("measured:RESULTS.md {section} ({shown})")
        } else {
            format!("measured:bench log, {section} (RESULTS.md does not show {shown})")
        }
    }

    fn payload(&mut self, calib: &str) {
        let rows = jsonl(&format!("{calib}/payload.jsonl"));
        let mut cells: BTreeMap<(String, i64), Vec<&Value>> = BTreeMap::new();
        let mut days: BTreeMap<(String, i64), Vec<&Value>> = BTreeMap::new();
        for r in &rows {
            let prof = r["profile"].as_str().unwrap_or("").to_string();
            let hz = r["hz"].as_i64().unwrap_or(0);
            if r.get("n").is_some() {
                cells.entry((prof, hz)).or_default().push(r);
            } else {
                days.entry((prof, hz)).or_default().push(r);
            }
        }
        // where each profile's values come from, for the provenance lines
        let origin = |prof: &str| -> &'static str {
            match prof {
                "hapt_acc" => "UCI HAPT accelerometer (Galaxy S II at the waist, 50 Hz)",
                "hapt_gyro" => "UCI HAPT gyroscope (Galaxy S II at the waist, 50 Hz)",
                "wisdm" => "WISDM v1.1 accelerometer (~20 Hz)",
                "synthetic" => "synthetic 16-bit accelerometer",
                p if p.starts_with("tablet_") => "SM-X210 tablet lying still, 50 Hz (battery-30hz-20261208 m6_50_plain export)",
                _ => "?",
            }
        };
        let tag = |what: &str, prof: &str, hz: i64, n: usize| {
            format!("fit:inputs/calib/payload.jsonl {prof} {hz} Hz, {what}, {n} burst sizes (calib_payload.py, bench_lib codecs; {})", origin(prof))
        };
        for ((prof, hz), v) in &cells {
            let k = format!("{}.{hz}", prof);
            // the profile's value count (rotation vector: 5)
            let width = v.iter().filter_map(|r| r["values"].as_f64()).next().unwrap_or(3.0);
            if *hz == 50 || prof == "wisdm" {
                self.push(format!("profile.{prof}.values"), width, width, width, "values", format!("measured:inputs/calib/payload.jsonl {prof} ({})", origin(prof)));
            }
            // pcodec: per value array (mean of every value array: x, y, z and any further ones) and the offsets arrays
            // in microseconds (`off`) and nanoseconds (`off_ns`), bytes per burst at each calibrated burst size
            let val: Vec<(f64, f64)> = v.iter().map(|r| {
                let n = r["n"].as_f64().unwrap();
                let p = r["pco_bytes_per_burst"].as_object().unwrap();
                let vs: Vec<f64> = p.iter().filter(|(a, _)| !a.starts_with("off")).filter_map(|(_, b)| b.as_f64()).collect();
                (n, vs.iter().sum::<f64>() / vs.len() as f64)
            }).collect();
            let off: Vec<(f64, f64)> = v.iter().map(|r| (r["n"].as_f64().unwrap(), r["pco_bytes_per_burst"]["off"].as_f64().unwrap())).collect();
            let off_ns: Vec<(f64, f64)> = v.iter().filter_map(|r| Some((r["n"].as_f64().unwrap(), r["pco_bytes_per_burst"]["off_ns"].as_f64()?))).collect();
            for (name, pts) in [("value", &val), ("off", &off), ("off_ns", &off_ns)] {
                for (n, bytes) in pts.iter() {
                    self.push(format!("payload.pcodec.{k}.{name}.n{}", *n as i64), *bytes, *bytes, *bytes, "B/array/burst",
                        format!("measured:inputs/calib/payload.jsonl {prof} {hz} Hz, {n} readings per burst, pcodec {name} array (calib_payload.py, bench_lib codecs; {})", origin(prof)));
                }
            }
            for (field, key) in [("zstd19_plain_bytes_per_burst", "zstd19_plain"), ("zstd3_shuffle_bytes_per_burst", "zstd3_shuffle"), ("raw_bytes_per_burst", "raw")] {
                let pts: Vec<(f64, f64)> = v.iter().map(|r| (r["n"].as_f64().unwrap(), r[field].as_f64().unwrap())).collect();
                let t = tag(key, prof, *hz, pts.len());
                // the range of each term is its spread when each burst size is left out in turn (the relative
                // residual band applied to both terms reached 0 B/reading at the small sizes, Neon's audit)
                let Some(crate_runs::LineFit { a, b, a_range: (alo, ahi), b_range: (blo, bhi), .. }) = crate_runs::line_fit(&pts) else { continue };
                self.push(format!("payload.{key}.{k}.a"), a, alo.min(a), ahi.max(a), "B/burst", format!("{t}; range: leave one burst size out"));
                self.push(format!("payload.{key}.{k}.b"), b, blo.min(b), bhi.max(b), "B/reading", format!("{t}; range: leave one burst size out"));
            }
            for (pre, field, what) in [("wire", "wire", "protobuf wire size (the runs' message: delta_us, 3 values; hand-encoded)"),
                                       ("wire_ns", "wire_ns", "protobuf wire size (PROPOSAL 10.2 now: capture_seq, burst_start seconds + nanos, build, delta_ns, every value; hand-encoded)")] {
                let wpts: Vec<(f64, f64)> = v.iter().filter_map(|r| Some((r["n"].as_f64().unwrap(), r[format!("{field}_bytes_per_burst")].as_f64()?))).collect();
                if wpts.len() < 2 {
                    continue;
                }
                let (a, b, _) = linfit(&wpts);
                let t = tag(what, prof, *hz, wpts.len());
                self.push(format!("{pre}.{k}.a"), a, a, a, "B/burst", t.clone());
                self.push(format!("{pre}.{k}.b"), b, b, b, "B/reading", t);
                let ratios: Vec<f64> = v.iter().filter(|r| r["n"].as_f64().unwrap() >= 150.0)
                    .filter_map(|r| Some(r[format!("{field}_deflate_bytes_per_burst")].as_f64()? / r[format!("{field}_bytes_per_burst")].as_f64()?)).collect();
                let m = ratios.iter().sum::<f64>() / ratios.len().max(1) as f64;
                let (lo, hi) = ratios.iter().fold((m, m), |x, r| (x.0.min(*r), x.1.max(*r)));
                self.push(format!("{pre}.{k}.deflate_ratio"), m, lo, hi, "ratio", tag("DEFLATE level 6 of 15-minute requests", prof, *hz, ratios.len()));
            }
            // stream-day pcodec: offsets per reading from the burst fit at the largest n; the rest is per value
            let ob = linfit(&off).1;
            let ob_ns = if off_ns.len() >= 2 { linfit(&off_ns).1 } else { ob };
            if let Some(dv) = days.get(&(prof.clone(), *hz)) {
                let per: Vec<f64> = dv.iter().map(|r| (r["pco_day_bytes"].as_f64().unwrap() / r["stream_day_readings"].as_f64().unwrap() - ob) / width).collect();
                let m = per.iter().sum::<f64>() / per.len() as f64;
                let (lo, hi) = per.iter().fold((m, m), |x, r| (x.0.min(*r), x.1.max(*r)));
                let t = format!("fit:inputs/calib/payload.jsonl {prof} {hz} Hz stream-day pcodec, {} day lengths ({})", per.len(), origin(prof));
                self.push(format!("payload.pcodec_day.{k}.per_value"), m, lo, hi, "B/value", t.clone());
                self.push(format!("payload.pcodec_day.{k}.per_offset"), ob, ob, ob, "B/reading", t.clone());
                self.push(format!("payload.pcodec_day.{k}.per_offset_ns"), ob_ns, ob_ns, ob_ns, "B/reading", format!("{t}; nanosecond offsets"));
            }
        }
    }

    fn bench(&mut self, bench: &str) {
        // stored bytes of a sensor index page's full-page image over the page's used bytes (zstd, pg_tde WAL
        // encryption), from item 98's 150-reading run with page fill (model-work/cap-mq98, cap_mq98_byrel.py --blocks,
        // 9 Dec): the primary key's images over the load's checkpoint intervals 3 to n-1, used bytes read from each
        // restored image's pd_lower and pd_upper (pg_get_wal_block_info). The model prices an image as this ratio
        // times the used bytes its leaf fill gives (Sol and Neon, 77a9714c: one price per image from the 150 run,
        // 2,043 B, underpriced the 1,500 run's 2,735 B, whose images are fuller insertion leaves). The 1,500-reading
        // run is kept out of the center fit and checks it (tests/results.rs mq98_wal_at_the_study_checkpoint_rate).
        // It sets the range's high end, and the 150 run's lowest interval sets the low end.
        let ratio_of = |name: &str| -> (f64, Vec<f64>) {
            let p = format!("{bench}/logs/{name}");
            let v = std::fs::read_to_string(&p).unwrap_or_else(|e| panic!("required calibration input {p}: {e}"));
            let v = chronicle_capacity_model::validation::parse_result(&v).unwrap_or_else(|e| panic!("{p}: {e}"));
            let ivs = v["runs"][0]["load_intervals"]["all"].as_array().cloned().unwrap_or_else(|| panic!("{p}: no intervals"));
            assert!(ivs.len() > 4, "{p}: {} intervals", ivs.len());
            let (mut st, mut us) = (0.0, 0.0);
            let per: Vec<f64> = ivs[2..ivs.len() - 1].iter().filter_map(|x| {
                let pk: Vec<&Value> = x["fill"].as_array()?.iter().filter(|b| b["kind"].as_str() == Some("i") && b["rel"].as_str().is_some_and(|r| r.ends_with("_pkey") && !r.starts_with("pg_"))).collect();
                let (s1, u1) = pk.iter().fold((0.0, 0.0), |a, b| (a.0 + b["fpi_stored_bytes"].as_f64().unwrap_or(0.0), a.1 + b["used_bytes"].as_f64().unwrap_or(0.0)));
                st += s1;
                us += u1;
                (u1 > 0.0).then(|| s1 / u1)
            }).collect();
            assert!(us > 0.0, "{p}: no primary-key images with page fill");
            (st / us, per)
        };
        // the retry index (stream_id, capture_seq) images only in the service-cadence run, the one run with it: its
        // stored over used bytes, fitted there, so that run's sensor-index bytes are in sample for this part
        {
            let p = format!("{bench}/logs/mq98_ckpt.byrel.b1500.blk.service.json");
            let v = std::fs::read_to_string(&p).unwrap_or_else(|e| panic!("required calibration input {p}: {e}"));
            let v = chronicle_capacity_model::validation::parse_result(&v).unwrap_or_else(|e| panic!("{p}: {e}"));
            let ivs = v["runs"][0]["load_intervals"]["all"].as_array().cloned().unwrap_or_else(|| panic!("{p}: no intervals"));
            let mut per = Vec::new();
            let (mut st, mut us) = (0.0, 0.0);
            for x in &ivs[2..ivs.len() - 1] {
                let (mut s1, mut u1) = (0.0, 0.0);
                for b in x["fill"].as_array().into_iter().flatten() {
                    let rel = b["rel"].as_str().unwrap_or("");
                    if b["kind"].as_str() == Some("i") && rel.contains("bursts") && !rel.ends_with("_pkey") && !rel.starts_with("pg_") {
                        s1 += b["fpi_stored_bytes"].as_f64().unwrap_or(0.0);
                        u1 += b["used_bytes"].as_f64().unwrap_or(0.0);
                    }
                }
                st += s1;
                us += u1;
                if u1 > 0.0 {
                    per.push(s1 / u1);
                }
            }
            assert!(us > 0.0, "{p}: no retry-index images with page fill");
            let lo = per.iter().cloned().fold(st / us, f64::min);
            let hi = per.iter().cloned().fold(st / us, f64::max);
            self.push("wal.fpi_retry_index_image_ratio.zstd", st / us, lo, hi, "ratio", format!(
                "fit:model-work/cap-mq98/logs/mq98_ckpt.byrel.b1500.blk.service.json (inputs/bench/logs), the service-cadence run, the only one with the retry index: its images' stored bytes over their pages' used bytes, {} checkpoint intervals (range: the intervals')", per.len()));
        }
        let (r150, per) = ratio_of("mq98_ckpt.byrel.blk.json");
        let (r1500, _) = ratio_of("mq98_ckpt.byrel.b1500.blk.json");
        let lo = per.iter().cloned().fold(r150, f64::min);
        let hi = per.iter().cloned().fold(r150, f64::max).max(r1500);
        self.push("wal.fpi_index_image_ratio.zstd", r150, lo, hi, "ratio", format!(
            "fit:inputs/bench/logs/mq98_ckpt.byrel.blk.json, center from primary-key stored image bytes over restored page used bytes at 150 readings per burst, {} checkpoint intervals (low: lowest 150-reading interval, high: inputs/bench/logs/mq98_ckpt.byrel.b1500.blk.json, {r1500:.3}; the latter checks the center and sets the upper endpoint)", per.len()));
        let sensor = jsonl(&format!("{bench}/logs/sensor_results.jsonl"));
        let by = |name: &str| sensor.iter().rev().find(|r| r["name"].as_str() == Some(name)).cloned();
        for (name, key) in [("S2a", "layout.S2a.per_reading"), ("S3a", "layout.S3a.per_reading")] {
            if let Some(r) = by(name) {
                let v = f(&r, &["per_reading", "total"]).unwrap();
                let shown = format!("**{v:.2}**");
                let src = self.check_results(&shown, &format!("Step 2 table, {name} total"));
                self.push(key, v, v, v, "B/reading", format!("{src}; other setup: WISDM ~20 Hz, 150 per burst"));
            }
        }
        self.item115(bench);
        // restic (A + B): the repository after `restic forget --keep-daily 15 --keep-weekly 5 --keep-monthly 4 --prune`
        // against option A's retained files for the same sets, on day 30. MEASURE 5 (run_optA.py, the proposal's
        // pipeline: each pg_dump stream piped once into age and into restic) is the value; item 41's run
        // (run_backup30.py, staged files) gives the other end of the range. Earlier days are not used: until the
        // retention turns over, daily sets that share an unchanged prefix deduplicate (0.5-0.9 x on days 15-29),
        // which a study's end does not have; on day 30 the ratio was 0.981 and 1.091 (restic compression 1.00007,
        // the -Fc dumps are already compressed).
        let ratio_day30 = |file: &str| -> Option<(f64, f64, f64)> {
            let rows = jsonl(&format!("{bench}/logs/{file}"));
            let r = rows.iter().filter(|r| f(r, &["day"]).is_some()).max_by(|a, b| f(a, &["day"]).unwrap_or(0.0).total_cmp(&f(b, &["day"]).unwrap_or(0.0)))?;
            Some((f(r, &["day"])?, f(r, &["restic_repo_bytes"])?, f(r, &["a_retained_bytes"])?))
        };
        if let (Some((d5, repo5, a5)), Some((d41, repo41, a41))) = (ratio_day30("optA_results.jsonl"), ratio_day30("backup30_results.jsonl")) {
            let (v, other) = (repo5 / a5, repo41 / a41);
            let src = self.check_results(&fmt_thousands(repo5), "\"Reviews (8 Dec): MEASURE 5\", restic repository on day 30");
            self.push("backup.restic_vs_retained", v, v.min(other), v.max(other), "repo/retained dump bytes", format!(
                "{src}; bench/logs/optA_results.jsonl restic_repo_bytes / a_retained_bytes on day {d5:.0} (MEASURE 5, the proposal's pipeline); range to bench/logs/backup30_results.jsonl's day {d41:.0} ({other:.3}, item 41's staged files, {}); earlier days left out: before the retention turns over, daily sets deduplicate (0.5-0.9 x)",
                fmt_thousands(repo41)));
        }
        // pgBackRest block incremental (repo-block=y) in Percona's set-up over 30 days (pg_tde, both repositories
        // aes-256-cbc, full on days 1, 8, 15, 22, 29), 10 devices, PostgreSQL's default autovacuum settings
        // (autovacuum_vacuum_insert_scale_factor 0.2). An incremental copies the day's new pages and the pages an
        // insert-triggered vacuum modified after their first backup (it sets their visibility bits and freezes
        // them): with a vacuum every T bytes of growth (1,000 rows + scale factor x the relation) and G bytes of
        // growth a day, T / 2 a day when T <= G, else G - G^2 / (2 T) (model.rs, vacuum_rewrite). What is left,
        // index pages and visibility-map pages, is taken per device-day: repo2's backup growth on each incremental
        // day less the day's database growth and that rewrite, the open partition's size from the database's
        // growth since the partition started (the day the open-partition dump fell: a_daily_bytes). The erasure
        // day and the day after are left out (the model counts an erasure's copy separately). Range: the mean per
        // full-to-full chain.
        let bp = jsonl(&format!("{bench}/logs/backup30_percona_results.jsonl"));
        let rows: Vec<&Value> = bp.iter().filter(|r| f(r, &["day"]).is_some()).collect();
        let devices = bp.iter().find_map(|r| f(r, &["devices"])).unwrap_or(0.0);
        let erased: Vec<f64> = rows.iter().filter(|r| f(r, &["erased_rows"]).unwrap_or(0.0) > 0.0).filter_map(|r| f(r, &["day"])).collect();
        let db_of = |i: usize| f(rows[i], &["db_bytes"]).unwrap_or(0.0);
        // the empty database: day 1's size less a day's growth
        let mut part_base = if rows.len() > 2 { 2.0 * db_of(0) - db_of(1) } else { 0.0 };
        let (mut chains, mut chain): (Vec<(f64, f64)>, (f64, f64)) = (Vec::new(), (0.0, 0.0));
        let (mut sum, mut n, mut rw_sum, mut g_sum) = (0.0, 0usize, 0.0, 0.0);
        for i in 1..rows.len() {
            let (a, b) = (rows[i - 1], rows[i]);
            let day = f(b, &["day"]).unwrap_or(0.0);
            // a new partition opened: the open partition's dump fell below the day before's
            if f(b, &["a_daily_bytes"]).unwrap_or(0.0) < f(a, &["a_daily_bytes"]).unwrap_or(0.0) {
                part_base = db_of(i - 1);
            }
            if b["c_type"].as_str() == Some("full") {
                if chain.1 > 0.0 { chains.push(chain); }
                chain = (0.0, 0.0);
                continue;
            }
            if erased.iter().any(|e| day == *e || day == *e + 1.0) { continue; }
            let (Some(i1), Some(i0), Some(bursts)) = (f(b, &["c_backup_bytes_repo2"]), f(a, &["c_backup_bytes_repo2"]), f(b, &["bursts"])) else { continue };
            let g = db_of(i) - db_of(i - 1);
            let open = (db_of(i - 1) - part_base).max(0.0) + g / 2.0;
            let rw = chronicle_capacity_model::model::vacuum_rewrite(0.2 * open + 1000.0 * g / bursts.max(1.0), g);
            let res = (i1 - i0) - g - rw;
            sum += res;
            rw_sum += rw;
            g_sum += g;
            n += 1;
            chain = (chain.0 + res, chain.1 + 1.0);
        }
        if chain.1 > 0.0 { chains.push(chain); }
        if n > 0 && devices > 0.0 && !chains.is_empty() {
            let v = sum / n as f64 / devices;
            let per: Vec<f64> = chains.iter().map(|c| c.0 / c.1 / devices).collect();
            // a residual through the model (measured backups less the model's growth and rewrite terms), so "fit:",
            // not "measured:" (Sol, 90d6ef01); the model floors an incremental at the day's growth, so the negative
            // low end of the chains does not take an incremental below it
            let src = self.check_results("47,288,735", "\"Reviews (8 Dec): option C at 30 days in Percona's set-up\", repo2 block=y median incremental").replacen("measured:", "fit:", 1);
            self.push("backup.block_incr_residual_per_device_day", v, per.iter().cloned().fold(v, f64::min), per.iter().cloned().fold(v, f64::max), "B/device-day", format!(
                "{src}; bench/logs/backup30_percona_results.jsonl: repo2 (repo-block=y) backup growth less the day's database growth and the vacuum rewrite (scale factor 0.2; the rewrite was {:.2} of the growth), over {} incremental days of {devices:.0} devices (erasure day {} and the day after left out); range: the {} full-to-full chains (the model floors an incremental at the day's growth)",
                rw_sum / g_sum.max(1.0), n, erased.iter().map(|e| format!("{e:.0}")).collect::<Vec<_>>().join(", "), per.len()));
        }
        // the pg_repack client on a closed 3.67 GB partition after 1, 5, 20 and 40 erasures (RESULTS.md items 38, 39):
        // size before, seconds, peak extra disk (GiB), WAL (GiB), size after
        let md = self.results_md.clone();
        let mut rp: Vec<(f64, f64, f64, f64, f64)> = Vec::new();
        if let Some(i) = md.find("| erased now (total) | share of partition in fixture |") {
            for line in md[i..].lines().skip(2).take_while(|l| l.starts_with('|')) {
                let c: Vec<&str> = line.split('|').map(str::trim).collect();
                // | erased | share | rows | dead | free | before / after VACUUM | scan | pg_repack s | extra | WAL | after |
                let num = |t: &str| t.split_whitespace().next().and_then(|x| x.replace(',', "").parse::<f64>().ok());
                if let (Some(before), Some(secs), Some(extra), Some(wal), Some(after)) = (num(c[6]), num(c[8]), num(c[9]), num(c[10]), num(c[11])) {
                    rp.push((before, secs, extra * 1073741824.0, wal * 1073741824.0, after));
                }
            }
        }
        if rp.len() >= 3 {
            let src = |what: &str| format!("measured:RESULTS.md items 38, 39 (pg_repack 1.5.3 client on sc_month_2026_09_01, {} runs; {what})", rp.len());
            let med = |mut v: Vec<f64>| { v.sort_by(|a, b| a.total_cmp(b)); (v[v.len() / 2], v[0], v[v.len() - 1]) };
            let (m, lo, hi) = med(rp.iter().map(|r| r.2 / r.4).collect());
            self.push("maint.pg_repack_extra_per_byte", m, lo, hi, "B/B copied", src("peak extra disk / size after"));
            let (m, lo, hi) = med(rp.iter().map(|r| r.3 / r.4).collect());
            // the coordinator's 6.0 GB repack (RESULTS.md item 5 line) wrote WAL equal to its copy: the range's low end
            self.push("maint.pg_repack_wal_per_byte", m, lo.min(1.0), hi, "WAL B/B copied", src("WAL / size after; the 6.0 GB partition's repack in the coordinator's item 5 wrote 1.0x"));
            // time per byte of the copy (size after): a line against size gives a negative intercept on four runs
            // within 1.6x of each other, so the fixed part is below what they resolve; the 6.0 GB repack (30.6 s for
            // 5,961 MiB) is the range's low end
            let (m, lo, hi) = med(rp.iter().map(|r| r.1 / r.4).collect());
            self.push("maint.pg_repack_s_per_byte", m, lo.min(30.6 / (5961.0 * 1048576.0)), hi, "s/B copied", src("wall time / size after; the coordinator's 6.0 GB repack, 30.6 s, is the low end"));
        }
        // codec CPU of the other codecs, relative to pcodec, from RESULTS.md's "Encode/decode CPU" table (Python
        // bindings, one core, WISDM at 150 per burst, seconds per million readings). The model's pcodec rates are the
        // Rust probe's; the other codecs are charged pcodec's Rust rate times these measured ratios.
        if let Some(i) = md.find("| codec | WISDM B/rdg | synthetic B/rdg | encode s/M (WISDM) | decode s/M (WISDM) |") {
            let mut rows: Vec<(String, f64, f64)> = Vec::new();
            for line in md[i..].lines().skip(2).take_while(|l| l.starts_with('|')) {
                let c: Vec<&str> = line.split('|').map(str::trim).collect();
                let (Ok(e), Ok(d)) = (c[4].parse::<f64>(), c[5].parse::<f64>()) else { continue };
                rows.push((c[1].replace("**", ""), e, d));
            }
            let find = |tag: &str| rows.iter().find(|r| r.0.contains(tag)).map(|r| (r.1, r.2));
            // PostgreSQL's own lz4 pass over a raw-planes payload (STORAGE EXTENDED or MAIN): S3c (MAIN, lz4 inline)
            // stores the raw payload compressed; its total less S4c's non-payload bytes (S4c total - pcodec's payload,
            // the same row and key), over the raw payload. pcodec and zstd output does not compress further.
            let pay = |tag: &str| -> Option<f64> {
                let line = md[i..].lines().skip(2).take_while(|l| l.starts_with('|')).find(|l| l.contains(tag))?;
                line.split('|').nth(2)?.trim().trim_matches('*').parse::<f64>().ok()
            };
            let total = |layout: &str| -> Option<f64> {
                let line = md.lines().find(|l| l.starts_with(&format!("| {layout} |")))?;
                line.split('|').nth(5)?.trim().trim_matches('*').parse::<f64>().ok()
            };
            if let (Some(raw), Some(pco), Some(s3c), Some(s4c)) = (pay("(S3)"), pay("(S4c)"), total("S3c"), total("S4c")) {
                let r = (s3c - (s4c - pco)) / raw;
                self.push("payload.pg_lz4_ratio.raw", r, r.min(1.0), 1.0, "stored / raw payload bytes", format!(
                    "measured:RESULTS.md sensor table S3c (STORAGE MAIN, lz4) {s3c} B/reading less S4c's row and key bytes ({s4c} - pcodec payload {pco}), over the raw payload {raw} B/reading (WISDM, 150 per burst); range up to no saving"));
            }
            if let Some((pe, pd)) = find("(S4c)") {
                for (codec, tag) in [("raw", "(S3)"), ("zstd3_shuffle", "(S4a)"), ("zstd19_plain", "(S4d)")] {
                    if let Some((e, d)) = find(tag) {
                        let src = |w: &str, a: f64, b: f64| format!("measured:RESULTS.md \"Encode/decode CPU\" table, {tag} {a} s/M against pcodec (S4c) {b} s/M {w} (Python bindings, one core, WISDM, 150 per burst)");
                        self.push(format!("cpu.codec_ratio.{codec}.encode"), e / pe, e / pe, e / pe, "x pcodec", src("encode", e, pe));
                        self.push(format!("cpu.codec_ratio.{codec}.decode"), d / pd, d / pd, d / pd, "x pcodec", src("decode", d, pd));
                    }
                }
            }
        }
        let keys = jsonl(&format!("{bench}/logs/key_results.jsonl"));
        let kd = |name: &str| keys.iter().rev().find(|r| r["name"].as_str() == Some(name)).and_then(|r| f(r, &["after_load", "pk", "avg_leaf_density"]));
        let asc: Vec<f64> = ["K1", "K3"].iter().filter_map(|k| kd(k)).map(|d| d / 100.0).collect();
        if !asc.is_empty() {
            let m = asc.iter().sum::<f64>() / asc.len() as f64;
            self.push("btree.leaf_fill.ascending", m, asc.iter().cloned().fold(1.0, f64::min), asc.iter().cloned().fold(0.0, f64::max), "fraction",
                "measured:bench/logs/key_results.jsonl K1, K3 avg_leaf_density (ascending keys; PG BTREE_DEFAULT_FILLFACTOR 90)");
        }
        let rnd: Vec<f64> = ["K2", "K4"].iter().filter_map(|k| kd(k)).map(|d| d / 100.0).collect();
        if !rnd.is_empty() {
            let m = rnd.iter().sum::<f64>() / rnd.len() as f64;
            self.push("btree.leaf_fill.random", m, rnd.iter().cloned().fold(1.0, f64::min), rnd.iter().cloned().fold(0.0, f64::max), "fraction",
                "measured:bench/logs/key_results.jsonl K2, K4 avg_leaf_density (uuid v4)");
        }
        // record tables in a dump (E1 usage events with lookups, I1 Screen Time with lookups)
        let ev = jsonl(&format!("{bench}/logs/event_results.jsonl"));
        let ratios: Vec<f64> = ["E1", "I1", "E3"].iter().filter_map(|n| ev.iter().rev().find(|r| r["name"].as_str() == Some(*n)))
            .map(|r| f(r, &["dump", "dump_bytes"]).unwrap() / f(r, &["sizes", "total"]).unwrap()).collect();
        if !ratios.is_empty() {
            let m = ratios.iter().sum::<f64>() / ratios.len() as f64;
            let (lo, hi) = ratios.iter().fold((m, m), |x, r| (x.0.min(*r), x.1.max(*r)));
            self.push("dump.records_ratio", m, lo, hi, "dump/table bytes",
                format!("measured:bench/logs/event_results.jsonl pg_dump -Fc bytes / table bytes, {} layouts (E1, I1, E3 when present); other setup: synthetic rows", ratios.len()));
        }
    }

    fn item115(&mut self, bench: &str) {
        let rows = jsonl(&format!("{bench}/logs/mq115-4-devices.jsonl"));
        let positive = |value: &Value, field: &str| value.as_u64().filter(|n| *n > 0)
            .unwrap_or_else(|| panic!("item 115: missing positive {field}"));
        for (component, kind) in [("closed", "closed"), ("open-day4", "open")] {
            let mut samples = rows.iter().filter(|r| r["component"] == component && r["snapshot_kind"] == "first-full");
            let sample = samples.next().unwrap_or_else(|| panic!("item 115 {component}: missing first full snapshot"));
            assert!(samples.next().is_none(), "item 115 {component}: multiple first full snapshots");
            let readings = positive(&sample["counts"]["readings"], "readings");
            let repo = positive(&sample["repo_bytes_added"], "repository growth");
            let stream = positive(&sample["stream_bytes"], "stream bytes");
            let ratio = repo as f64 / readings as f64;
            self.push(format!("backup.item115_motion_{kind}_repo_bytes_per_reading"), ratio, ratio, ratio, "B/reading", format!(
                "measured:inputs/bench/logs/mq115-4-devices.jsonl, {component} first full partition snapshot added {repo} B to the newly initialized repository for {readings} readings. The pg_dump -Fc stream was {stream} B. Single sample at four devices, six motion streams and 1500 readings per burst. Repeated snapshot reuse is unquantified by this coefficient."));
        }
        let samples: Vec<_> = rows.iter().filter(|r| r["component"] == "records-v23" && r["snapshot_kind"] == "first-full").collect();
        let [first, repeat] = samples.as_slice() else { panic!("item 115: expected two V23 record captures") };
        let [(repo, days, stream, packed), (repo_repeat, days_repeat, stream_repeat, packed_repeat)] = [first, repeat].map(|r| {
            assert!(r["restore_sha256_match"] == true && r["table_fingerprints_match"] == 10 && r["encrypted_relations"] == 28 && r["repository_check"] == true,
                "item 115 {}: incomplete record verification", r["capture"]);
            (
                positive(&r["repo_bytes_added"], "record repository growth"),
                positive(&r["device_days"], "record device-days"),
                positive(&r["stream_bytes"], "record stream bytes"),
                positive(&r["restic_data_added_packed"], "record packed bytes"),
            )
        });
        let first_rate = repo as f64 / days as f64;
        let repeat_rate = repo_repeat as f64 / days_repeat as f64;
        let center = (repo + repo_repeat) as f64 / (days + days_repeat) as f64;
        self.push("backup.item115_android_record_repo_bytes_per_device_day", center, first_rate.min(repeat_rate), first_rate.max(repeat_rate), "B/device-day", format!(
            "measured:inputs/bench/logs/mq115-4-devices.jsonl, two fresh V23 Android record captures added {repo} and {repo_repeat} repository file bytes over {days} and {days_repeat} device-days. The pg_dump -Fc streams were {stream} and {stream_repeat} B and restic packed sizes were {packed} and {packed_repeat} B. Both captures restored with matching archive and table fingerprints and 28 encrypted relations. Range spans two captures of the same workload."));
    }

    fn probes(&mut self, calib: &str) {
        let probes: Vec<Value> = std::fs::read_dir(calib).map(|d| d.map(|e| e.unwrap_or_else(|err| panic!("{calib}: {err}")))
            .filter(|e| e.file_name().to_string_lossy().starts_with("probe-codec"))
            .flat_map(|e| jsonl(&e.path().to_string_lossy())).collect()).unwrap_or_else(|e| panic!("required calibration inputs {calib}: {e}"));
        assert!(!probes.is_empty(), "required calibration inputs {calib}/probe-codec*.jsonl: none");
        {
            for (field, key) in [("encode_ns_per_value", "cpu.pco_encode_ns_per_value"), ("decode_ns_per_value", "cpu.pco_decode_ns_per_value")] {
                let med: Vec<f64> = probes.iter().filter_map(|p| f(p, &[field, "median"])).collect();
                let m = med.iter().sum::<f64>() / med.len() as f64;
                let lo = probes.iter().filter_map(|p| f(p, &[field, "min"])).fold(f64::MAX, f64::min);
                let hi = probes.iter().filter_map(|p| f(p, &[field, "max"])).fold(0.0, f64::max);
                self.push(key, m, lo, hi, "ns/value", format!("measured:inputs/calib/probe-codec*.jsonl, Rust pco 1.1.0, one core, {} burst sizes and profiles (mean; the model uses the per-size keys)", med.len()));
                // per burst size: the per-value cost falls with n (decode about 6.7 ns at 150 against 3.5-3.8 at 900-1,500)
                let mut by_n: BTreeMap<i64, Vec<(f64, f64, f64)>> = BTreeMap::new();
                for p in &probes {
                    if let (Some(n), Some(md), Some(lo), Some(hi)) = (f(p, &["n"]), f(p, &[field, "median"]), f(p, &[field, "min"]), f(p, &[field, "max"])) {
                        by_n.entry(n as i64).or_default().push((md, lo, hi));
                    }
                }
                for (n, v) in by_n {
                    let mut mds: Vec<f64> = v.iter().map(|x| x.0).collect();
                    mds.sort_by(|a, b| a.partial_cmp(b).unwrap());
                    let m = mds[mds.len() / 2];
                    let lo = v.iter().map(|x| x.1).fold(f64::MAX, f64::min);
                    let hi = v.iter().map(|x| x.2).fold(0.0, f64::max);
                    self.push(format!("{key}.n{n}"), m, lo, hi, "ns/value",
                        format!("measured:inputs/calib/probe-codec*.jsonl, Rust pco 1.1.0, one core, bursts of {n} readings, median of {} probes (profiles and rates)", v.len()));
                }
            }
        }
        // spread of burst payload sizes: cv = sd / mean = k n^beta per profile (log-log fit over burst sizes and rates)
        let mut by_prof: BTreeMap<String, Vec<(f64, f64)>> = BTreeMap::new();
        // sizes only (no timing): calib/bytes-codec.jsonl from run-probe-bytes.sh, plus the timed probes
        // (bytes-codec-tablet.jsonl: the tablet profiles' per-burst sizes from calib_payload.py)
        let bytes_files: Vec<Value> = std::fs::read_dir(calib).map(|d| d.map(|e| e.unwrap_or_else(|err| panic!("{calib}: {err}")))
            .filter(|e| { let n = e.file_name().to_string_lossy().to_string(); n.starts_with("bytes-codec") && n.ends_with(".jsonl") })
            .flat_map(|e| jsonl(&e.path().to_string_lossy())).collect()).unwrap_or_else(|e| panic!("required calibration inputs {calib}: {e}"));
        let sized: Vec<Value> = probes.iter().cloned().chain(bytes_files).collect();
        for p in sized.iter().filter(|p| f(p, &["n"]).is_some_and(|n| n >= 150.0)) {
            if let (Some(prof), Some(n), Some(m), Some(sd)) = (p["profile"].as_str(), f(p, &["n"]), f(p, &["bytes_per_burst"]), f(p, &["bytes_sd"]))
                && m > 0.0 && sd > 0.0 {
                    by_prof.entry(prof.to_string()).or_default().push((n.ln(), (sd / m).ln()));
                }
        }
        for (prof, pts) in &by_prof {
            let (a, b, res) = linfit(pts);
            let (rmin, rmax) = res.iter().fold((0.0f64, 0.0f64), |m, r| (m.0.min(*r), m.1.max(*r)));
            let k = a.exp();
            let src = format!("fit:inputs/calib/probe-codec.jsonl {prof}, per-burst pcodec payload sd/mean against burst size (n >= 150, 5-50 Hz), {} probes (log-log; residuals of log cv {rmin:+.2}..{rmax:+.2})", pts.len());
            // the residual band of log cv, applied to k
            self.push(format!("payload.cv.{prof}.k"), k, k * (-(res.iter().map(|r| r.abs()).fold(0.0, f64::max))).exp(), k * res.iter().map(|r| r.abs()).fold(0.0, f64::max).exp(), "cv at n = 1", src.clone());
            self.push(format!("payload.cv.{prof}.beta"), b, b, b, "exponent", src);
        }
        // the shape of the burst payload-size distribution: standardized quantiles z = (q / mean - 1) / cv per probe
        // (bytes_q), the median over a profile's probes with n >= 150 at each level
        let mut zs: BTreeMap<(String, usize), Vec<f64>> = BTreeMap::new();
        for p in sized.iter().filter(|p| f(p, &["n"]).is_some_and(|n| n >= 150.0)) {
            let (Some(prof), Some(m), Some(sd), Some(q)) = (p["profile"].as_str(), f(p, &["bytes_per_burst"]), f(p, &["bytes_sd"]), p["bytes_q"].as_array()) else { continue };
            let cv = sd / m;
            if q.len() != chronicle_capacity_model::model::SHAPE_LEVELS.len() || cv <= 0.0 {
                continue;
            }
            for (i, v) in q.iter().enumerate() {
                if let Some(x) = v.as_f64() {
                    zs.entry((prof.to_string(), i)).or_default().push((x - 1.0) / cv);
                }
            }
        }
        for ((prof, i), mut v) in zs {
            v.sort_by(|a, b| a.partial_cmp(b).unwrap());
            let m = v[v.len() / 2];
            let u = chronicle_capacity_model::model::SHAPE_LEVELS[i];
            self.push(format!("payload.shape.{prof}.u{}", (u * 1000.0).round() as i64), m, v[0], v[v.len() - 1], "sd from the mean",
                format!("measured:inputs/calib/bytes-codec.jsonl {prof}: quantile {u} of per-burst pcodec bytes, (q / mean - 1) / cv, median of {} probes (n >= 150, 5-50 Hz)", v.len()));
        }
        // the other codecs' spread against pcodec's, on the same bursts (RESULTS.md Step 2's dataset, WISDM at 150
        // per burst, encoded as the bench encoded S4c, S4d and zstd-3 shuffled; driver/diag/codec_spread.py):
        // the ratio of their cv to pcodec's and their own standardized quantiles (zstd's tail is bounded: a burst of
        // floats does not compress to more than its plain bytes)
        {
            let t = std::fs::read_to_string(format!("{calib}/codec-spread.json")).unwrap_or_else(|e| panic!("required calibration input {calib}/codec-spread.json: {e}"));
            let v: Value = serde_json::from_str(&t).unwrap_or_else(|e| panic!("codec-spread.json: {e}"));
            let bursts = f(&v, &["bursts"]).unwrap_or(0.0);
            for codec in ["zstd19_plain", "zstd3_shuffle", "raw"] {
                let src = format!("measured:inputs/calib/codec-spread.json {codec} against pcodec over {bursts:.0} bursts of RESULTS.md Step 2's dataset (WISDM, 150 per burst; other profiles and burst sizes not measured)");
                if let Some(r) = f(&v, &[codec, "cv_vs_pcodec"]) {
                    self.push(format!("payload.codec_cv_ratio.{codec}"), r, r, r, "ratio", src.clone());
                }
                if let Some(z) = v[codec]["z"].as_array() {
                    for (i, x) in z.iter().enumerate() {
                        let (Some(x), Some(u)) = (x.as_f64(), chronicle_capacity_model::model::SHAPE_LEVELS.get(i)) else { continue };
                        self.push(format!("payload.codec_shape.{codec}.u{}", (u * 1000.0).round() as i64), x, x, x, "sd from the mean", src.clone());
                    }
                }
            }
        }
        let d = jsonl(&format!("{calib}/probe-deflate.jsonl"));
        if let Some(p) = d.last() {
            self.push("cpu.inflate_ns_per_byte", f(p, &["inflate_ns_per_compressed_byte", "median"]).unwrap(),
                f(p, &["inflate_ns_per_compressed_byte", "min"]).unwrap(), f(p, &["inflate_ns_per_compressed_byte", "max"]).unwrap(),
                "ns/compressed byte", "measured:inputs/calib/probe-deflate.jsonl, Rust flate2, one core");
        }
    }

    /// Coefficients from the calibration runs of the run driver.
    fn runs(&mut self, calib: &str) -> Result<(), String> {
        let runs = read_calibration_runs(&format!("{calib}/runs"))?;
        let restore_dir = format!("{calib}/restore-verified");
        let restores = read_calibration_runs(&restore_dir)?;
        crate_runs::fit_restore(self, &runs, &restores, &restore_dir)?;
        crate_runs::fit_all(self, &runs, calib);
        Ok(())
    }

    /// Numbers that are not measured here, each with its reason. They carry `assumed:` and wide ranges.
    fn assumptions(&mut self) {
        let have: std::collections::BTreeSet<String> = self.out.iter().map(|c| c.key.clone()).collect();
        let a = |g: &mut G, k: &str, v: f64, lo: f64, hi: f64, unit: &str, why: &str| {
            if !have.contains(k) {
                g.push(k, v, lo, hi, unit, format!("assumed:{why}"));
            }
        };
        a(self, "rows.lookup_heap_bytes_per_row", 100.0, 90.0, 170.0, "B/row", "heap tuple of an interned app by pglayout: 24 B header, stream_id and id 12 B, the driver's synthetic package, activity class and label about 60 B, 4 B line pointer (81 rows a page; the runs imaged 12.5 pages per device of 1,000 apps); real package and activity names are longer, up to the range's top");
        a(self, "rows.lookup_bytes_per_row", 250.0, 150.0, 400.0, "B/row", "row of stream_id, id and three captured strings plus a unique index on them; no measurement of the proposed lookups");
        a(self, "net.record_wire_bytes", 60.0, 40.0, 120.0, "B/record", "protobuf record message of PROPOSAL 10.2 (16 B id, time, zone, offset, family fields); not built");
        a(self, "net.record_deflate_ratio", 0.5, 0.3, 0.8, "ratio", "DEFLATE of repeated small records; not measured");
        a(self, "mon.bytes_per_sample", 1.0, 0.5, 1.5, "B/sample", "VictoriaMetrics sizing guide: about 1 byte or less per sample");
        a(self, "backup.wal_archive_ratio", 1.0, 0.9, 1.0, "archive/WAL", "archived WAL bytes / WAL written: bench/pgbackrest.conf sets compress-type=none, so a segment is stored at its size whether pg_tde's archive path hands it over encrypted or decrypted (Percona's set-up); item 41's day 30 (bench/logs/backup30_results.jsonl) holds 705 MB of archive for about 8 days of WAL");
        a(self, "dump.lookup_bytes_per_row", 30.0, 10.0, 80.0, "B/row", "compressed COPY text of an interned app row (ids and three strings)");
        a(self, "backup.pgbackrest_ratio", 1.0, 0.95, 1.05, "repo/db bytes", "the study database's files are copied as they are: compress-type=none in bench/pgbackrest.conf, and pg_tde pages do not compress (research/storage-industry-standard.md); the bench agent's smoke (MQ43) replaces it");
        a(self, "maint.sort_temp_factor", 1.0, 0.7, 1.3, "temp/index bytes", "an index build spills its tuples once");
        a(self, "maint.wal_replay_bytes_per_s", 200e6, 50e6, 500e6, "B/s", "WAL replay rate; not measured");
        a(self, "ram.heavy_query_work_mems", 3.0, 2.0, 4.0, "work_mem", "work_mem allocations per heavy query (a sort and a hash join, hash at hash_mem_multiplier 2: PGTune's sizing rule); no heavy query was measured at its limit");
        a(self, "ram.monitoring_typical_share", 0.5, 0.25, 1.0, "share of limits", "monitoring containers' typical use as a share of their limits; the overlay was not run here");
    }
}

#[path = "gen_runs.rs"]
mod crate_runs;

fn read_calibration_runs(dir: &str) -> Result<Vec<Value>, String> {
    let mut runs = Vec::new();
    // A fit must report an unreadable run instead of silently losing its measurements.
    for entry in std::fs::read_dir(dir).map_err(|e| format!("{dir}: {e}"))? {
        let entry = entry.map_err(|e| format!("{dir}: {e}"))?;
        if !entry.file_name().to_string_lossy().starts_with('C') {
            continue;
        }
        let path = entry.path().join("result.json");
        let text = std::fs::read_to_string(&path).map_err(|e| format!("{}: {e}", path.display()))?;
        let run = chronicle_capacity_model::validation::parse_result(&text)
            .map_err(|e| format!("{}: {e}", path.display()))?;
        if run["name"].as_str().is_none() {
            return Err(format!("{}: missing run name", path.display()));
        }
        runs.push(run);
    }
    runs.sort_by(|a, b| a["name"].as_str().cmp(&b["name"].as_str()));
    Ok(runs)
}

fn mq98_freeze_overlap(run: &Value, freeze_phase_fpi: u64) -> Result<String, String> {
    // The capture groups each phase by relation class and fork. The repeat rows sum the later images
    // of blocks already imaged in an earlier interval or phase. PostgreSQL's numeric sums were serialized as strings.
    let totals = |name: &str| -> Result<(u64, u64), String> {
        let rows: Vec<(String, String, u8, u64, String, String)> = serde::Deserialize::deserialize(&run["blocks"][name])
            .map_err(|e| format!("blocks.{name}: {e}"))?;
        let (mut heap_blocks, mut fpi_bytes) = (0, 0);
        for (phase, class, fork, distinct, _, bytes) in rows {
            if phase == "vacuum_freeze" {
                if class == "sensor heap" && fork == 0 {
                    heap_blocks += distinct;
                }
                fpi_bytes += bytes.parse::<u64>().map_err(|e| format!("blocks.{name}: image bytes {bytes}: {e}"))?;
            }
        }
        Ok((heap_blocks, fpi_bytes))
    };
    let (phase_heap_blocks, phase_bytes) = totals("per_phase")?;
    let (repeat_heap_blocks, repeat_fpi_bytes) = totals("repeat")?;
    let heap_pages = run["after_vacuum_freeze"]["heap_pages"].as_u64().ok_or("no after_vacuum_freeze.heap_pages")?;
    if heap_pages == 0 || phase_bytes != freeze_phase_fpi || repeat_fpi_bytes > phase_bytes || repeat_heap_blocks > phase_heap_blocks || phase_heap_blocks > heap_pages {
        return Err("freeze overlap counters disagree with the inspected phase".into());
    }
    Ok(format!("freeze_overlap = {{ heap_pages = {heap_pages}, phase_heap_blocks = {phase_heap_blocks}, repeat_heap_blocks = {repeat_heap_blocks}, repeat_fpi_bytes = {repeat_fpi_bytes} }}\n"))
}

#[test]
fn mq98_freeze_overlap_matches_saved_captures() {
    let checks = include_str!("../../data/results-checks.toml");
    for trace in [
        include_str!("../../inputs/bench/logs/mq98_ckpt.byrel.blk.json"),
        include_str!("../../inputs/bench/logs/mq98_ckpt.byrel.b1500.blk.json"),
    ] {
        let trace = chronicle_capacity_model::validation::parse_result(trace).unwrap();
        let run = &trace["runs"][0];
        let phase_fpi = run["vacuum_freeze"]["walinspect"]["fpi_stored_bytes"].as_u64().unwrap();
        let overlap = mq98_freeze_overlap(run, phase_fpi).unwrap();
        assert!(checks.lines().any(|line| line == overlap.trim_end()), "{overlap}");
        assert!(mq98_freeze_overlap(run, phase_fpi + 1).is_err());
    }
}

#[test]
fn item115_coefficients_use_first_full_repository_growth() {
    let mut g = G { out: Vec::new(), results_md: String::new() };
    g.item115(concat!(env!("CARGO_MANIFEST_DIR"), "/inputs/bench"));
    assert_eq!(g.out.len(), 3);
    let builtins = chronicle_capacity_model::Coefficients::builtin();
    for (coef, (kind, repo, readings, stream)) in g.out.iter().zip([
        ("closed", 1_709_540_115.0, 241_920_000.0, 1_709_312_430),
        ("open", 978_020_154.0, 138_240_000.0, 977_870_986),
    ]) {
        assert_eq!(coef.key, format!("backup.item115_motion_{kind}_repo_bytes_per_reading"));
        assert_eq!([coef.value, coef.lo, coef.hi], [repo / readings; 3]);
        assert!(coef.source.contains(&format!("stream was {stream} B")));
        let builtin = builtins.entry(&coef.key).unwrap_or_else(|| panic!("missing generated coefficient {}", coef.key));
        assert_eq!([builtin.value, builtin.lo, builtin.hi], [coef.value, coef.lo, coef.hi]);
        assert_eq!(builtin.source, coef.source);
    }
    let records = &g.out[2];
    assert_eq!(records.key, "backup.item115_android_record_repo_bytes_per_device_day");
    assert_eq!([records.value, records.lo, records.hi], [7_123_666.0 / 96.0, 3_561_741.0 / 48.0, 3_561_925.0 / 48.0]);
    assert!(records.source.contains("streams were 3573632 and 3573602 B and restic packed sizes were 3561040 and 3560909 B"));
    let builtin = builtins.entry(&records.key).unwrap_or_else(|| panic!("missing generated coefficient {}", records.key));
    assert_eq!([builtin.value, builtin.lo, builtin.hi], [records.value, records.lo, records.hi]);
    assert_eq!(builtin.source, records.source);
}

/// RESULTS.md Step 2's sensor table (bytes per reading: heap, TOAST, indexes, total, WAL, dump) for the layouts the
/// model covers, written to data/results-checks.toml for the unit tests (tests/results.rs).
fn results_checks(results_md: &str, bench: &str, out: &str) -> Result<(), String> {
    let mut rows = Vec::new();
    let mut inside = false;
    for line in results_md.lines() {
        if line.starts_with("<!-- TABLE sensor") {
            inside = true;
            continue;
        }
        if line.starts_with("<!-- /TABLE sensor") {
            break;
        }
        if !inside || !line.starts_with("| S") {
            continue;
        }
        let cells: Vec<&str> = line.split('|').map(|c| c.trim()).collect();
        let name = cells[1];
        if !["S1", "S2a", "S3a", "S4c", "S4d", "S5", "S6b"].contains(&name) {
            continue;
        }
        let num = |i: usize| cells[i].trim_matches('*').replace(',', "").parse::<f64>().map_err(|e| format!("RESULTS.md {name} column {i}: {e}"));
        rows.push(format!(
            "[[check]]\nlayout = \"{name}\"\nheap = {}\ntoast = {}\nindexes = {}\ntotal = {}\nwal = {}\ndump = {}\nsource = \"RESULTS.md Step 2 sensor table, row {name} (bytes per reading)\"\n",
            num(2)?, num(3)?, num(4)?, num(5)?, num(6)?, num(8)?
        ));
    }
    if rows.len() != 7 {
        return Err(format!("RESULTS.md sensor table: found {} of the rows S1, S2a, S3a, S4c, S4d, S5, S6b", rows.len()));
    }
    // RESULTS.md "S5final (PROPOSAL.md 5.1's final burst row) ...", gap 1's table: the S5final rows at about 1,500 per
    // burst (HAPT and the tablet's own bursts), nanosecond offsets
    let mut fin = Vec::new();
    let mut in_sec = false;
    for line in results_md.lines() {
        if line.starts_with("### S5final") {
            in_sec = true;
            continue;
        }
        if in_sec && line.starts_with("**Gap 2") {
            break;
        }
        if !in_sec || !line.starts_with('|') {
            continue;
        }
        let cells: Vec<&str> = line.split('|').map(|c| c.trim()).collect();
        if cells.len() < 8 || cells[2] != "S5final" || cells[1].contains("per burst") {
            continue;
        }
        let num = |t: &str| t.trim_matches('*').replace(',', "").parse::<f64>().map_err(|e| format!("RESULTS.md S5final {}: {t}: {e}", cells[1]));
        let bursts = num(cells[4].split_whitespace().next().unwrap_or(""))?;
        fin.push(format!(
            "[[s5final]]\nsource = \"{}\"\nreadings = {}\nbursts = {}\npayload = {}\ntotal = {}\nref = \"RESULTS.md S5final gap 1 table, {} S5final (bytes per reading)\"\n",
            cells[1], num(cells[3])?, bursts, num(cells[5])?, num(cells[6])?, cells[1]
        ));
    }
    if fin.len() < 8 {
        return Err(format!("RESULTS.md S5final table: found {} S5final rows, expected HAPT acc and gyro and the tablet's sensors", fin.len()));
    }
    rows.extend(fin);
    // RESULTS.md "Nanosecond device times", the nsburst table: per source, S5 and S6b payload and table totals with
    // microsecond and nanosecond offsets ("us → ns (+d)")
    let mut ns = Vec::new();
    let mut in_t = false;
    for line in results_md.lines() {
        if line.starts_with("<!-- TABLE nsburst") {
            in_t = true;
            continue;
        }
        if line.starts_with("<!-- /TABLE nsburst") {
            break;
        }
        if !in_t || !line.starts_with("| ") || line.starts_with("| source") {
            continue;
        }
        let cells: Vec<&str> = line.split('|').map(|c| c.trim()).collect();
        if cells.len() < 8 {
            continue;
        }
        let pair = |t: &str| -> Result<(f64, f64), String> {
            let v: Vec<f64> = t.split(['→', '(']).take(2).map(|x| x.trim().replace(',', "").parse::<f64>()).collect::<Result<_, _>>()
                .map_err(|e| format!("RESULTS.md nsburst {}: {t}: {e}", cells[1]))?;
            Ok((v[0], v[1]))
        };
        let num = |t: &str| t.replace(',', "").parse::<f64>().map_err(|e| format!("RESULTS.md nsburst {}: {t}: {e}", cells[1]));
        let (bursts, median) = {
            let mut it = cells[3].split([' ', '(', ')']).filter(|x| !x.is_empty());
            (num(it.next().unwrap_or(""))?, num(it.next().unwrap_or(""))?)
        };
        let (s5p_us, s5p_ns) = pair(cells[4])?;
        let (s5t_us, s5t_ns) = pair(cells[5])?;
        let (s6p_us, s6p_ns) = pair(cells[6])?;
        let (s6t_us, s6t_ns) = pair(cells[7])?;
        ns.push(format!(
            "[[nsburst]]\nsource = \"{}\"\nreadings = {}\nbursts = {bursts}\nmedian_burst = {median}\ns5_payload_us = {s5p_us}\ns5_payload_ns = {s5p_ns}\ns5_total_us = {s5t_us}\ns5_total_ns = {s5t_ns}\ns6b_payload_us = {s6p_us}\ns6b_payload_ns = {s6p_ns}\ns6b_total_us = {s6t_us}\ns6b_total_ns = {s6t_ns}\nref = \"RESULTS.md Nanosecond device times, nsburst table, {}\"\n",
            cells[1], num(cells[2])?, cells[1]
        ));
    }
    if ns.len() < 20 {
        return Err(format!("RESULTS.md nsburst table: found {} rows", ns.len()));
    }
    rows.extend(ns);
    // RESULTS.md's study-scale builds (run_scale.py): item 12's monthly S5 build of item 11's fixture (200 devices x
    // 30 days, six streams at 5 Hz in 150-reading bursts, starts spread over 61 days) and the coordinator's item 5
    // (200 devices, 1,500-reading bursts at 50 Hz, 96 a day), bytes per reading of the sensor table
    let first_num = |cell: &str| cell.split_whitespace().next().and_then(|t| t.trim_matches('*').replace(',', "").parse::<f64>().ok());
    let mut scale = Vec::new();
    for line in results_md.lines() {
        let c: Vec<&str> = line.split('|').map(str::trim).collect();
        if c.len() < 5 {
            continue;
        }
        if c[1] == "12" && c[2].starts_with("partitioned (7 monthly") {
            // the fixture's payload: "payload 1,382 B per burst" in item 11's description
            let pay = results_md.find("readings, payload ").and_then(|i| first_num(&results_md[i + "readings, payload ".len()..]));
            if let (Some(v), Some(p)) = (first_num(c[3]), pay) {
                scale.push(format!("[[scale]]\nname = \"item11_monthly\"\ntotal = {v}\npayload_per_burst = {p}\nref = \"RESULTS.md items 11-14, item 12 row: monthly S5 of item 11's fixture, B/reading\"\n"));
            }
        }
        if c[1] == "coordinator 5" && c[2].starts_with("1,500-reading bursts")
            && let Some(v) = first_num(c[3]) {
                scale.push(format!("[[scale]]\nname = \"coordinator5_burst1500\"\ntotal = {v}\nref = \"RESULTS.md items 11-14, coordinator 5 row: 1,500-reading bursts at 50 Hz, B/reading\"\n"));
            }
    }
    if scale.len() != 2 {
        return Err(format!("RESULTS.md: found {} of the two study-scale rows (item 12 monthly, coordinator 5)", scale.len()));
    }
    rows.extend(scale);
    // item 41's 30 days of backups (run_backup30.py): day 30's database and every engine's retained bytes
    let bk = jsonl(&format!("{bench}/logs/backup30_results.jsonl"));
    let Some(d30) = bk.iter().filter(|r| r.get("day").is_some()).max_by(|a, b| f(a, &["day"]).unwrap_or(0.0).total_cmp(&f(b, &["day"]).unwrap_or(0.0))) else {
        return Err("backup30_results.jsonl: no day rows".into());
    };
    let g = |k: &str| f(d30, &[k]).ok_or_else(|| format!("backup30_results.jsonl: day 30 has no {k}"));
    rows.push(format!(
        "[[backup30]]\nday = {}\ndb = {}\ncluster = {}\ntoday_retained = {}\na_retained = {}\nrestic_repo = {}\nc_backup = {}\nc_archive = {}\nref = \"bench/logs/backup30_results.jsonl, the last day (RESULTS.md items 41, 42, 51)\"\n",
        g("day")?, g("db_bytes")?, g("cluster_bytes")?, g("today_retained_bytes")?, g("a_retained_bytes")?, g("restic_repo_bytes")?, g("c_backup_bytes")?, g("c_archive_bytes")?));
    // pgBackRest block incremental with one full and 29 incrementals (RESULTS.md "Reviews (8 Dec): option C at 30 days
    // with one full on day 1", C30_FULLS=once): repo2's (repo-block=y) repository and archive on day 30. Its own run,
    // not the weekly-fulls run backup.block_incr_residual_per_device_day comes from (Neon and Sol, 90d6ef01: the item
    // 41 check was whole-file only)
    let ch = jsonl(&format!("{bench}/logs/backup30_percona_chain_results.jsonl"));
    let days: Vec<&Value> = ch.iter().filter(|r| r.get("day").is_some()).collect();
    let Some(last) = days.iter().max_by(|a, b| f(a, &["day"]).unwrap_or(0.0).total_cmp(&f(b, &["day"]).unwrap_or(0.0))) else {
        return Err("backup30_percona_chain_results.jsonl: no day rows".into());
    };
    let fulls = days.iter().filter(|r| r["c_type"].as_str() == Some("full")).count();
    let erased: Vec<String> = days.iter().filter(|r| f(r, &["erased_rows"]).unwrap_or(0.0) > 0.0).filter_map(|r| f(r, &["day"])).map(|d| format!("{d}")).collect();
    let g = |k: &str| f(last, &[k]).ok_or_else(|| format!("backup30_percona_chain_results.jsonl: the last day has no {k}"));
    // and repo2's repository on every day, so the daily incrementals are checked one by one: normal days, the partition
    // rollover and the erasure (Sol, 77a9714c: only day 30's aggregate had been)
    let mut by_day: Vec<(f64, f64)> = days.iter().filter_map(|r| Some((f(r, &["day"])?, f(r, &["c_backup_bytes_repo2"])?))).collect();
    by_day.sort_by(|a, b| a.0.total_cmp(&b.0));
    let daily: Vec<String> = by_day.iter().map(|x| format!("{}", x.1)).collect();
    rows.push(format!(
        "[[chain30]]\nday = {}\ndb = {}\ncluster = {}\nfulls = {fulls}\nerased_days = [{}]\nc_backup = {}\nc_archive = {}\nrepo_by_day = [{}]\nref = \"bench/logs/backup30_percona_chain_results.jsonl, the last day: repo2 (block incremental) repository and archive\"\n",
        g("day")?, g("db_bytes")?, g("cluster_bytes")?, erased.join(", "), g("c_backup_bytes_repo2")?, g("c_archive_bytes_repo2")?, daily.join(", ")));
    // PROPOSAL 5.2's record tables as the benchmark built them (run_eventbytes.py --s52), bytes per row
    let s52 = jsonl(&format!("{bench}/logs/eventbytes_s52_results.jsonl"));
    let layout = |k: &str| match k {
        "usage" => Some("android_usage_events"),
        "screen_time" => Some("ios_screen_time_captures"),
        "network" => Some("android_network_usage_buckets"),
        "notification" => Some("android_notification_events"),
        "upload_diagnostics" => Some("upload_diagnostics"),
        "settings" => Some("android_settings_snapshots"),
        "battery" => Some("android_battery_readings"),
        _ => None,
    };
    // Screen Time as 5.2 prices it, capture_sequence and its generation set and every device time with its offset
    // and _ns (run_eventbytes.py --st-full), in place of the 5.2 load's row with them NULL
    let stfull = jsonl(&format!("{bench}/logs/eventbytes_stfull_results.jsonl"));
    let s52: Vec<Value> = s52.into_iter().filter(|r| !(r["name"].as_str() == Some("screen_time") && !stfull.is_empty())).chain(stfull.iter().cloned()).collect();
    // usage and upload diagnostics as corrected after MEASURE 3 (run_eventbytes.py --s52c: usage's event_type and
    // device_user_id integer and zone_provenance; diagnostics' occurrence_count integer), in place of the first rows
    let s52c = jsonl(&format!("{bench}/logs/eventbytes_s52c_results.jsonl"));
    let corrected: Vec<String> = s52c.iter().filter_map(|r| r["name"].as_str().map(String::from)).collect();
    let s52: Vec<Value> = s52.into_iter().filter(|r| !r["name"].as_str().is_some_and(|n| corrected.iter().any(|c| c == n))).chain(s52c.iter().cloned()).collect();
    let mut nrec = 0;
    let mut rows_rec: Vec<String> = Vec::new();
    for r in &s52 {
        let (Some(name), Some(l)) = (r["name"].as_str(), r["name"].as_str().and_then(layout)) else { continue };
        let pr = &r["proposed"]["per_row"];
        let (Some(rows), Some(uploads), Some(heap), Some(idx), Some(total)) = (f(r, &["rows"]), f(r, &["uploads"]), pr["heap"].as_f64(), pr["idx"].as_f64(), pr["total"].as_f64()) else { continue };
        rows_rec.push(format!(
            "[[records]]\nlayout = \"{l}\"\nrows = {rows}\nuploads = {uploads}\nheap = {heap}\nidx = {idx}\ntotal = {total}\nref = \"bench/logs/{} {name} (bytes per row; PROPOSAL 5.2 DDL in R15 order)\"\n", if name == "screen_time" && !stfull.is_empty() { "eventbytes_stfull_results.jsonl" } else if corrected.iter().any(|c| c == name) { "eventbytes_s52c_results.jsonl" } else { "eventbytes_s52_results.jsonl" }));
        nrec += 1;
    }
    if nrec < 7 {
        return Err(format!("eventbytes_s52_results.jsonl: {nrec} of the seven record families"));
    }
    rows.extend(rows_rec);
    // MEASURE 10 (bench/mq10_freeze.py): the WAL that freezing costs after a load of item 14's fixture (100 devices x
    // six streams x 30 days at 150 per burst) under PROPOSAL 12's settings, vacuum_freeze_min_age 0 and the default.
    // Fitted into nothing: tests/results.rs compares the model's freeze images with it.
    let mq10_path = format!("{bench}/logs/mq10_freeze.json");
    let mq10 = std::fs::read_to_string(&mq10_path).map_err(|e| format!("required calibration input {mq10_path}: {e}"))?;
    let mq10 = chronicle_capacity_model::validation::parse_result(&mq10).map_err(|e| format!("{mq10_path}: {e}"))?;
    let (Some(bursts), Some(readings), Some(runs)) = (f(&mq10, &["bursts"]), f(&mq10, &["readings"]), mq10["runs"].as_array()) else {
        return Err(format!("{mq10_path}: no bursts, readings or runs"));
    };
    for r in runs {
        let g = |path: &[&str]| f(r, path).ok_or_else(|| format!("{mq10_path}: run {} has no {}", r["run"], path.join(".")));
        let after = g(&["autovacuum", "wal_bytes"])? + g(&["vacuum_first", "wal_bytes"])? + g(&["vacuum_freeze", "wal_bytes"])?;
        let images = g(&["autovacuum", "fpi"])? + g(&["vacuum_first", "fpi"])? + g(&["vacuum_freeze", "fpi"])?;
        rows.push(format!(
            "[[freeze]]\nrun = \"{}\"\nbursts = {bursts}\nreadings = {readings}\ntable_bytes = {}\nheap_pages = {}\nload_wal = {}\nwal_after_load = {after}\nimages_after_load = {images}\ncheckpoints_requested = {}\nref = \"bench/logs/mq10_freeze.json, run {} (RESULTS.md MEASURE 10)\"\n",
            r["run"].as_str().unwrap_or(""), g(&["table_bytes"])?, g(&["after_autovacuum", "heap_pages"])?, g(&["load", "wal_bytes"])?, g(&["total", "checkpoints_requested"])?, r["run"].as_str().unwrap_or("")));
    }
    // MEASURE-QUEUE item 98 (bench/mq98_ckpt.py): MEASURE 10's run 3 with a CHECKPOINT per 153,484,139 B of table
    // growth (the default study's 15 minutes of arrivals). Replay the run's checkpoint rate and vacuum order
    // to compare the model's WAL and full-page images.
    let p98 = format!("{bench}/logs/mq98_ckpt.json");
    let m98 = std::fs::read_to_string(&p98).map_err(|e| format!("required calibration input {p98}: {e}"))?;
    let m98 = chronicle_capacity_model::validation::parse_result(&m98).map_err(|e| format!("{p98}: {e}"))?;
    if m98["runs"].as_array().is_none() {
        return Err(format!("{p98}: no runs"));
    }
    // item 98 again by relation and page (model-work/cap-mq98/cap_mq98_byrel.py --blocks, 9 Dec): 150-reading bursts as
    // item 98, and the default study's 1,500-reading shape; each load interval's stored images by relation, WAL record
    // type and page fill, and every image's block per phase. The repeat images per checkpoint are the load's images
    // other than XLOG/FPI_FOR_HINT (those are an autovacuum's, running during the load), over intervals 3 to n-1, and
    // by part: the primary key, the sensor heap and its TOAST (Neon and Sol, 77a9714c: the sum had passed with the
    // parts' errors cancelling). The driver no longer scans the partitions between the load and autovacuum. The
    // earlier scan logged 688,474 hint-bit images on the September heap; 540,013 was the later freeze's FPI counter.
    let mut sets: Vec<(String, Value, f64)> = vec![(p98.clone(), m98.clone(), 150.0)];
    for name in ["mq98_ckpt.byrel.blk.json", "mq98_ckpt.byrel.b1500.blk.json"] {
        let p = format!("{bench}/logs/{name}");
        let v = std::fs::read_to_string(&p).map_err(|e| format!("required calibration input {p}: {e}"))?;
        let v = chronicle_capacity_model::validation::parse_result(&v).map_err(|e| format!("{p}: {e}"))?;
        let burst = f(&v, &["burst"]).ok_or_else(|| format!("{p}: no burst"))?;
        sets.push((p, v, burst));
    }
    // an image a vacuum logged (autovacuum runs during the load: its prune, freeze and visibility records, and the
    // hint-bit images of the pages it read), not one the inserts' first touch after a checkpoint logged (Sol,
    // 77a9714c: the "repeat" sum had held 121 Heap2/PRUNE_VACUUM_SCAN images a checkpoint at 150 a burst)
    fn vacuum_record(rec: &str) -> bool {
        rec == "XLOG/FPI_FOR_HINT" || rec == "XLOG/FPI" || rec.contains("VACUUM") || rec.contains("VISIBLE") || rec.contains("FREEZE") || rec == "Btree/DELETE"
    }
    // a load interval's insert images of one part: (images, stored bytes) per interval over intervals 3 to n-1
    let part_per_ckpt = |r: &Value, part: &str| -> Option<(f64, f64)> {
        let a = r["load_intervals"]["all"].as_array()?;
        if a.len() <= 4 {
            return None;
        }
        let mid = &a[2..a.len() - 1];
        let (mut n, mut b) = (0.0, 0.0);
        for x in mid {
            for y in x["byrel"].as_array()? {
                if vacuum_record(y["record"].as_str().unwrap_or("")) || y["fork"].as_f64() != Some(0.0) {
                    continue;
                }
                let rel = y["rel"].as_str().unwrap_or("");
                let kind = y["kind"].as_str().unwrap_or("");
                let hit = match part {
                    "pk" => rel.ends_with("_pkey") && !rel.starts_with("pg_"),
                    "retry" => kind == "i" && !rel.ends_with("_pkey") && !rel.starts_with("pg_") && y["toast_of"].as_str().unwrap_or("").is_empty() && rel.contains("bursts"),
                    "heap" => kind == "r" && rel.contains("bursts") && !rel.ends_with("_streams"),
                    "toast" => kind == "t" && y["toast_of"].as_str().is_some_and(|t| t.contains("bursts")),
                    _ => false,
                };
                if hit {
                    n += y["images"].as_f64().unwrap_or(0.0);
                    b += y["fpi_stored_bytes"].as_f64().unwrap_or(0.0);
                }
            }
        }
        Some((n / mid.len() as f64, b / mid.len() as f64))
    };
    for (src, set, burst) in &sets {
        let Some(runs) = set["runs"].as_array() else { return Err(format!("{src}: no runs")) };
        let readings_s = f(set, &["readings"]).ok_or_else(|| format!("{src}: no readings"))?;
        for r in runs {
            let g = |path: &[&str]| f(r, path).ok_or_else(|| format!("{src}: run {} has no {}", r["run"], path.join(".")));
            let mut fpi_stored = 0.0;
            let mut rec = 0.0;
            for ph in ["load", "autovacuum", "vacuum_first", "vacuum_freeze"] {
                fpi_stored += g(&[ph, "walinspect", "fpi_stored_bytes"])?;
                rec += g(&[ph, "walinspect", "record_bytes"])?;
            }
            let after = g(&["autovacuum", "wal_bytes"])? + g(&["vacuum_first", "wal_bytes"])? + g(&["vacuum_freeze", "wal_bytes"])?;
            let freeze_phase_fpi = r["vacuum_freeze"]["walinspect"]["fpi_stored_bytes"].as_u64()
                .ok_or_else(|| format!("{src}: run {}: no vacuum_freeze.walinspect.fpi_stored_bytes", r["run"]))?;
            let overlap = if src == &p98 { String::new() } else {
                mq98_freeze_overlap(r, freeze_phase_fpi).map_err(|e| format!("{src}: run {}: {e}", r["run"]))?
            };
            let ivs = r["load_intervals"]["all"].as_array();
            let (repeat, hint) = match ivs {
                Some(a) if a.len() > 4 => {
                    let mid = &a[2..a.len() - 1];
                    let sum = |vac: bool| mid.iter().flat_map(|x| x["byrel"].as_array().cloned().unwrap_or_default())
                        .filter(|b| vacuum_record(b["record"].as_str().unwrap_or("")) == vac).filter_map(|b| b["fpi_stored_bytes"].as_f64()).sum::<f64>() / mid.len() as f64;
                    (sum(false), sum(true))
                }
                _ => (-1.0, -1.0),
            };
            let (pk_n, pk_b) = part_per_ckpt(r, "pk").unwrap_or((-1.0, -1.0));
            let (_, heap_b) = part_per_ckpt(r, "heap").unwrap_or((-1.0, -1.0));
            let (_, toast_b) = part_per_ckpt(r, "toast").unwrap_or((-1.0, -1.0));
            rows.push(format!(
                "[[ckpt98]]\nrun = \"{}\"\nburst = {burst}\nreadings = {readings_s}\ntable_bytes = {}\nckpt_bytes = {}\nload_checkpoints = {}\nwal_total = {}\nwal_load = {}\nwal_after_load = {after}\nfpi_stored = {fpi_stored}\nrecord_bytes = {rec}\nfreeze_phase_fpi = {freeze_phase_fpi}\n{overlap}repeat_per_ckpt = {repeat}\nhint_per_ckpt = {hint}\npk_images_per_ckpt = {pk_n}\npk_bytes_per_ckpt = {pk_b}\nheap_bytes_per_ckpt = {heap_b}\ntoast_bytes_per_ckpt = {toast_b}\nref = \"{}, run {}\"\n",
                r["run"].as_str().unwrap_or(""), g(&["table_bytes"])?, g(&["ckpt_bytes"])?, g(&["load", "checkpoints_script"])?, g(&["total", "wal_bytes"])?, g(&["load", "wal_bytes"])?,
                src.rsplit('/').next().unwrap_or(""), r["run"].as_str().unwrap_or("")));
        }
    }
    // the decided design at the service's cadence (cap_mq98_byrel.py --service, 9 Dec; Sol, 77a9714c): weekly
    // partitions, the retry index, PROPOSAL 5.1's storage parameters, autovacuum emulated at its insert threshold with
    // vacuum_freeze_min_age 0, and the partition job's VACUUM (FREEZE, ANALYZE) of each week. The capture informed the
    // index ramp and supplied the retry-index price. Check its totals and per-checkpoint components as a replay.
    {
        let p = format!("{bench}/logs/mq98_ckpt.byrel.b1500.blk.service.json");
        let v = std::fs::read_to_string(&p).map_err(|e| format!("required calibration input {p}: {e}"))?;
        let v = chronicle_capacity_model::validation::parse_result(&v).map_err(|e| format!("{p}: {e}"))?;
        let r = &v["runs"][0];
        let g = |path: &[&str]| f(r, path).ok_or_else(|| format!("{p}: no {}", path.join(".")));
        let burst = f(&v, &["burst"]).ok_or_else(|| format!("{p}: no burst"))?;
        let readings_s = f(&v, &["readings"]).ok_or_else(|| format!("{p}: no readings"))?;
        let fpi = g(&["load", "walinspect", "fpi_stored_bytes"])? + g(&["close_end", "walinspect", "fpi_stored_bytes"])?;
        let rec = g(&["load", "walinspect", "record_bytes"])? + g(&["close_end", "walinspect", "record_bytes"])?;
        // the images vacuums logged (the emulated insert vacuums' freezing, during the load, and the closing
        // VACUUM (FREEZE, ANALYZE)), apart from the inserts' first touches after a checkpoint
        let vac_fpi = r["load_intervals"]["all"].as_array().map(|a| a.iter().flat_map(|x| x["byrel"].as_array().cloned().unwrap_or_default())
            .filter(|b| vacuum_record(b["record"].as_str().unwrap_or(""))).filter_map(|b| b["fpi_stored_bytes"].as_f64()).sum::<f64>()).unwrap_or(0.0)
            + g(&["close_end", "walinspect", "fpi_stored_bytes"])?;
        let (pk_n, pk_b) = part_per_ckpt(r, "pk").unwrap_or((-1.0, -1.0));
        let (retry_n, retry_b) = part_per_ckpt(r, "retry").unwrap_or((-1.0, -1.0));
        let (_, heap_b) = part_per_ckpt(r, "heap").unwrap_or((-1.0, -1.0));
        let (_, toast_b) = part_per_ckpt(r, "toast").unwrap_or((-1.0, -1.0));
        rows.push(format!(
            "[[svc98]]\nburst = {burst}\nreadings = {readings_s}\ntable_bytes = {}\nindex_bytes = {}\nckpt_bytes = {}\nload_checkpoints = {}\nwal_total = {}\nfpi_stored = {fpi}\nvacuum_fpi = {vac_fpi}\nrecord_bytes = {rec}\npk_images_per_ckpt = {pk_n}\npk_bytes_per_ckpt = {pk_b}\nretry_images_per_ckpt = {retry_n}\nretry_bytes_per_ckpt = {retry_b}\nheap_bytes_per_ckpt = {heap_b}\ntoast_bytes_per_ckpt = {toast_b}\nref = \"mq98_ckpt.byrel.b1500.blk.service.json\"\n",
            g(&["table_bytes"])?, g(&["index_bytes"])?, g(&["ckpt_bytes"])?, g(&["load", "checkpoints_script"])?, g(&["total", "wal_bytes"])?));
    }
    std::fs::write(out, format!("# Generated by `capacity-model gen-coefficients` from RESULTS.md and the bench logs; do not edit by hand.\n\n{}", rows.join("\n"))).map_err(|e| e.to_string())
}

pub fn run(bench: &str, calib: &str, out: &str) -> Result<(), String> {
    if bench.is_empty() || calib.is_empty() {
        return Err("gen-coefficients --bench DIR --calib DIR [--out FILE]".into());
    }
    let results_md = std::fs::read_to_string(format!("{bench}/RESULTS.md")).map_err(|e| format!("RESULTS.md: {e}"))?;
    // the B-tree fill loads (driver/diag/btree_fill.py), for tests/results.rs's split-simulation check
    let fill = std::fs::read_to_string(format!("{calib}/btree-fill.jsonl")).map_err(|e| format!("btree-fill.jsonl: {e}"))?;
    let mut g = G { out: Vec::new(), results_md };
    g.payload(calib);
    g.bench(bench);
    g.probes(calib);
    g.runs(calib)?;
    g.assumptions();
    g.out.sort_by(|a, b| a.key.cmp(&b.key));
    // every key the model reads must exist: evaluate the default study once
    let c = chronicle_capacity_model::Coefficients::from_vec(g.out.clone(), "check");
    let cfg = chronicle_capacity_model::Config::default();
    let allow = std::env::args().any(|a| a == "--allow-incomplete");
    loop {
        let c = chronicle_capacity_model::Coefficients::from_vec(g.out.clone(), "check");
        let prev = std::panic::take_hook();
        std::panic::set_hook(Box::new(|_| {}));
        // the default study, and the same as a measured run (run conditions reach the run-only outputs)
        let mut run_cfg = cfg.clone();
        run_cfg.run = Some(chronicle_capacity_model::input::RunConditions { clients: 1, load_wall_s: 100.0, statements: 100.0, ..Default::default() });
        // and every choice that reads its own coefficients: engines, layouts, codecs, WAL compression, monitoring
        use chronicle_capacity_model::input::*;
        let mut variants = vec![cfg.clone(), run_cfg.clone()];
        for e in [BackupEngine::PgdumpFull, BackupEngine::PgdumpRestic, BackupEngine::PgdumpPartitioned] {
            let mut x = cfg.clone();
            x.backup.engine = e;
            variants.push(x);
        }
        for l in [SensorLayout::S1, SensorLayout::S2a, SensorLayout::S3a, SensorLayout::S4, SensorLayout::S6b] {
            let mut x = cfg.clone();
            x.schema.sensor_layout = l;
            variants.push(x);
        }
        for k in [Codec::Zstd19Plain, Codec::Zstd3Shuffle, Codec::Raw] {
            let mut x = cfg.clone();
            x.schema.codec = k;
            variants.push(x);
        }
        for w in [WalCompression::Lz4, WalCompression::Pglz] {
            let mut x = cfg.clone();
            x.postgres.wal_compression = w;
            variants.push(x);
        }
        let mut x = cfg.clone();
        x.host.monitoring = true;
        variants.push(x);
        let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            for v in &variants {
                chronicle_capacity_model::evaluate(v, &c);
            }
        }));
        std::panic::set_hook(prev);
        let Err(e) = r else { break };
        let msg = e.downcast_ref::<String>().cloned().unwrap_or_default();
        let key = msg.strip_prefix("coefficient ").and_then(|s| s.split(' ').next()).map(str::to_string);
        match key {
            // a trial file only (never data/coefficients.toml): missing keys become marked placeholders
            Some(k) if allow && !g.out.iter().any(|x| x.key == k) => {
                eprintln!("placeholder: {k}");
                g.push(k, 0.0, 0.0, 0.0, "", "assumed:PLACEHOLDER, not measured yet (--allow-incomplete trial file)");
            }
            _ => return Err(format!("generated coefficients are incomplete: {msg}")),
        }
    }
    let _ = c;
    g.out.sort_by(|a, b| a.key.cmp(&b.key));
    let file = CoefFile {
        generated: format!("gen-coefficients from {bench} and {calib}; {} coefficients", g.out.len()),
        coef: g.out,
    };
    let text = toml::to_string_pretty(&file).map_err(|e| e.to_string())?;
    let checks_out = std::path::Path::new(out).with_file_name("results-checks.toml");
    results_checks(&g.results_md, bench, &checks_out.to_string_lossy())?;
    std::fs::write(std::path::Path::new(out).with_file_name("btree-fill.jsonl"), fill).map_err(|e| e.to_string())?;
    std::fs::write(out, format!("# Generated by `capacity-model gen-coefficients`; do not edit by hand.\n{text}")).map_err(|e| e.to_string())?;
    eprintln!("wrote {out}: {} coefficients", file.coef.len());
    Ok(())
}

pub(crate) use G as Gen;
pub(crate) fn push(g: &mut Gen, key: &str, value: f64, lo: f64, hi: f64, unit: &str, source: String) {
    g.push(key, value, lo, hi, unit, source);
}
pub(crate) fn get(v: &Value, path: &[&str]) -> Option<f64> {
    f(v, path)
}

/// 4621822756 -> "4,621,822,756", as RESULTS.md prints byte counts.
fn fmt_thousands(v: f64) -> String {
    let d = format!("{:.0}", v);
    let mut out = String::new();
    for (i, c) in d.chars().enumerate() {
        if i > 0 && (d.len() - i) % 3 == 0 {
            out.push(',');
        }
        out.push(c);
    }
    out
}

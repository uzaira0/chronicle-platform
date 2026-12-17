//! capacity-model: the CLI.
//!
//!   capacity-model report STUDY.toml [--fresh] [--json]   use --fresh for Android usage and iOS Screen Time
//!   capacity-model preflight STUDY.toml FREE_BYTES   projected peak for one shared rehearsal disk, including 30 GiB free
//!   capacity-model usage-forecast PROFILE.json       encrypted inline events and original IDs only
//!   capacity-model table STUDY.toml --vary PATH=V1,V2,.. [--set PATH=V ..] --keys K1,K2,..
//!                                                    one study varied along one setting, chosen outputs as a Markdown table
//!   capacity-model queue                            MEASURE-QUEUE.md items mapped to inputs, coefficients, outputs
//!   capacity-model defaults                          the default configuration as TOML
//!   capacity-model resolve STUDY.toml                the file merged with the defaults, as JSON (for the run driver)
//!   capacity-model predict STUDY.toml                every output's value as flat JSON {key: value} (validation)
//!   capacity-model backup-calendar --days DAYS (--year YYYY | --start RFC3339)
//!   capacity-model gen-coefficients --bench DIR --calib DIR --out FILE
//!   capacity-model validate --runs DIR --out-md FILE --out-status FILE
//!
//! The measurements both read are committed under inputs/ (bench/RESULTS.md and its logs, the run driver's
//! calibration files and every run's result.json), so from this directory:
//!   capacity-model gen-coefficients --bench inputs/bench --calib inputs/calib --out data/coefficients.toml
//!   capacity-model validate --runs inputs/calib/runs --also inputs/calib/contended --coef data/coefficients.toml \
//!       --notes validation/runs.md --out-md VALIDATION.md --out-status data/validation.toml

use chronicle_capacity_model::{Coefficients, Config, evaluate};
use chronicle_capacity_model::model::{INLINE_SCOPE, INLINE_SOURCE, SCREEN_TIME_SCOPE, SCREEN_TIME_SOURCE, USAGE_SCOPE, evaluate_fresh, models_screen_time, models_usage};
use std::process::ExitCode;

#[path = "gen.rs"]
mod generate;
mod validate;

fn read_cfg(path: &str) -> Result<Config, String> {
    let s = std::fs::read_to_string(path).map_err(|e| format!("{path}: {e}"))?;
    if path.ends_with(".json") {
        // a run's result.json: its resolved configuration, run conditions included
        let v = chronicle_capacity_model::validation::parse_result(&s).map_err(|e| format!("{path}: {e}"))?;
        let c = v.get("config").cloned().unwrap_or(v);
        return serde_json::from_value(c).map_err(|e| format!("{path}: {e}"));
    }
    Config::from_toml(&s).map_err(|e| format!("{path}: {e}"))
}

/// The built-in coefficients, or `--coef FILE` (a trial file from gen-coefficients).
fn coefs(args: &[String]) -> Result<Coefficients, String> {
    match arg(args, "--coef") {
        Some(p) => Coefficients::from_toml(&std::fs::read_to_string(&p).map_err(|e| format!("{p}: {e}"))?),
        None => Ok(Coefficients::builtin()),
    }
}

fn arg(args: &[String], name: &str) -> Option<String> {
    args.iter().position(|a| a == name).and_then(|i| args.get(i + 1).cloned())
}

fn preflight(args: &[String]) -> Result<(), String> {
    let [path, free] = args else {
        return Err("preflight STUDY.toml FREE_BYTES".into());
    };
    let free: u64 = free.parse().map_err(|_| "invalid available byte count")?;
    let cfg = read_cfg(path)?;
    let r = evaluate_fresh(&cfg, &Coefficients::builtin())?;
    let high = |key: &str| {
        r.get(key)
            .map(|o| o.hi)
            .filter(|x| x.is_finite() && *x >= 0.0)
            .ok_or_else(|| format!("Missing or invalid projection for {key}"))
    };
    // The model already charges the first repository when it shares the data disk.
    let included = u32::from(cfg.host.backup_disk_gb <= 0.0);
    let extra = cfg.backup.locations.max(1) - included;
    let resident = high("disk.data_disk_used")?
        + high("backup.per_location")? * f64::from(extra)
        + if cfg.host.monitoring { high("disk.monitoring")? } else { 0.0 };
    // Stage one full set and allow a second cluster including WAL. REPACK runs separately.
    let recovery = high("backup.full_copy")? + high("disk.move_volume")?;
    let repack = if r.get("disk.repack_reserve").is_some() { high("disk.repack_reserve")? } else { 0.0 };
    let peak = (resident + recovery.max(repack)).ceil();
    const RESERVE: u64 = 30 << 30;
    let required = (peak as u64).checked_add(RESERVE).ok_or("Projected size exceeds byte range")?;
    let shortfall = required.saturating_sub(free);
    let mut basis = "Shared disk projection using high model values, no measured upper bound.".to_string();
    let inline_usage = if models_usage(&cfg) {
        basis.push_str(&format!(" {INLINE_SOURCE} {INLINE_SCOPE}"));
        Some((high("disk.records.android_usage_events")? + high("disk.records.android_usage_ids")?) as u64)
    } else {
        None
    };
    let screen_time = if models_screen_time(&cfg) {
        basis.push_str(&format!(" {SCREEN_TIME_SOURCE} {SCREEN_TIME_SCOPE}"));
        Some((high("disk.records.ios_screen_time_captures")? + high("disk.records.ios_screen_time_ids")?) as u64)
    } else {
        None
    };
    println!("{}", serde_json::json!({
        "basis": basis, "screen_time_bytes": screen_time,
        "historical_usage_lookups": false, "inline_usage_bytes": inline_usage,
        "free_bytes": free, "reserve_bytes": RESERVE, "required_bytes": required,
        "recovery_extra_bytes": recovery.ceil() as u64, "shortfall_bytes": shortfall
    }));
    if shortfall > 0 {
        return Err(format!("Projected disk shortfall of {shortfall} bytes"));
    }
    Ok(())
}

fn backup_calendar(args: &[String]) -> Result<(), String> {
    use chrono::{Datelike, NaiveDate, Utc};
    use chronicle_capacity_model::backup_calendar::nightly_schedule;
    let days: f64 = arg(args, "--days").ok_or("backup-calendar needs --days DAYS")?
        .parse().map_err(|_| "invalid collection length")?;
    let starts = match (arg(args, "--year"), arg(args, "--start")) {
        (Some(year), None) => {
            let year = year.parse().map_err(|_| "invalid start year")?;
            let first = NaiveDate::from_ymd_opt(year, 1, 1).ok_or("invalid start year")?;
            first.iter_days().take_while(|day| day.year() == year)
                .map(|day| day.and_hms_opt(0, 0, 0).unwrap().and_utc()).collect::<Vec<_>>()
        }
        (None, Some(start)) => vec![start.parse::<chrono::DateTime<Utc>>().map_err(|_| "invalid RFC 3339 start")?],
        _ => return Err("backup-calendar needs exactly one of --year YYYY or --start RFC3339".into()),
    };
    let defaults = Config::default().backup;
    let retention = [defaults.keep_days, defaults.keep_weeks, defaults.keep_months];
    let calendars = starts.into_iter().map(|start| {
        nightly_schedule(start, days, retention, true).map(|schedule| serde_json::json!({
            "study_start": start,
            "snapshots": schedule.snapshots,
            "terminal_closed_days": schedule.terminal_closed_days,
        }))
    }).collect::<Result<Vec<_>, _>>()?;
    serde_json::to_writer(std::io::stdout().lock(), &calendars).map_err(|e| e.to_string())
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().collect();
    let cmd = args.get(1).map(String::as_str).unwrap_or("help");
    let res: Result<(), String> = match cmd {
        "usage-forecast" => (|| {
            let path = args.get(2).ok_or("usage-forecast PROFILE.json")?;
            let input = std::fs::read_to_string(path).map_err(|e| format!("{path}: {e}"))?;
            println!("{:#}", validate::forecast_profile(&input)?);
            Ok(())
        })(),
        "report" => (|| {
            let path = args.get(2).ok_or("report STUDY.toml [--fresh] [--json]")?;
            let cfg = read_cfg(path)?;
            let coef = coefs(&args)?;
            let r = if args.iter().any(|a| a == "--fresh") {
                evaluate_fresh(&cfg, &coef)?
            } else {
                evaluate(&cfg, &coef)
            };
            if args.iter().any(|a| a == "--json") {
                println!("{}", serde_json::to_string_pretty(&r).map_err(|e| e.to_string())?);
            } else {
                print!("{}", r.to_text());
            }
            Ok(())
        })(),
        "preflight" => preflight(&args[2..]),
        "table" => table(&args),
        "queue" => {
            print!("{}", chronicle_capacity_model::queue::markdown());
            Ok(())
        }
        "defaults" => {
            print!("{}", Config::default().to_toml());
            Ok(())
        }
        "resolve" => (|| {
            let cfg = read_cfg(args.get(2).ok_or("resolve STUDY.toml")?)?;
            println!("{}", serde_json::to_string_pretty(&cfg).map_err(|e| e.to_string())?);
            Ok(())
        })(),
        "predict" => (|| {
            let cfg = read_cfg(args.get(2).ok_or("predict STUDY.toml")?)?;
            // Preserve the flat prediction map used by the historical comparison scripts.
            if models_usage(&cfg) {
                eprintln!("{USAGE_SCOPE}");
            }
            let r = evaluate(&cfg, &coefs(&args)?);
            let m: serde_json::Map<String, serde_json::Value> = r
                .outputs
                .iter()
                .map(|o| (o.key.clone(), serde_json::json!({"value": o.value, "lo": o.lo, "hi": o.hi, "unit": o.unit, "label": o.label})))
                .collect();
            println!("{}", serde_json::to_string_pretty(&m).map_err(|e| e.to_string())?);
            Ok(())
        })(),
        "backup-calendar" => backup_calendar(&args),
        "page-grid" => (|| {
            // the storage-options page's precomputed results (src/grid.rs): every combination of its choices
            let dir = args.get(2).ok_or("page-grid OUTDIR [--threads N]")?;
            let threads: usize = arg(&args, "--threads").and_then(|t| t.parse().ok()).unwrap_or(16).max(1);
            let coef = coefs(&args)?;
            let t0 = std::time::Instant::now();
            let n = chronicle_capacity_model::grid::per_layout();
            let layouts = chronicle_capacity_model::grid::LAYOUTS.len();
            // short contiguous runs of combinations, taken by whichever thread is free (the engine varies fastest, so
            // a run's neighbours share their simulations; runs of one device pair and calendar differ a lot in cost,
            // so long runs left most threads idle), joined in order
            let step = 32;
            let jobs: Vec<(usize, usize, usize)> = (0..layouts).flat_map(|l| (0..n).step_by(step).map(move |a| (l, a, (a + step).min(n)))).collect();
            let next = std::sync::atomic::AtomicUsize::new(0);
            let parts: std::sync::Mutex<Vec<(usize, chronicle_capacity_model::grid::LayoutTable)>> = Default::default();
            std::thread::scope(|sc| {
                for _ in 0..threads {
                    sc.spawn(|| loop {
                        let j = next.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                        let Some(&(l, a, b)) = jobs.get(j) else { break };
                        let t = chronicle_capacity_model::grid::run(l, a, b, &coef);
                        parts.lock().unwrap().push((j, t));
                    });
                }
            });
            let mut parts = parts.into_inner().unwrap();
            parts.sort_by_key(|p| p.0);
            let mut tables: Vec<chronicle_capacity_model::grid::LayoutTable> = (0..layouts).map(|_| Default::default()).collect();
            for (j, t) in parts {
                let l = jobs[j].0;
                tables[l].append(t);
            }
            let run_s = t0.elapsed().as_secs_f64();
            let extra = chronicle_capacity_model::grid::page_extra(&coef);
            let written = chronicle_capacity_model::grid::write(dir, &tables, extra).map_err(|e| e.to_string())?;
            eprintln!("{} model runs in {run_s:.1} s on {threads} threads; written in {:.1} s", n * layouts, t0.elapsed().as_secs_f64() - run_s);
            for (f, b) in written {
                eprintln!("  {f}: {b} bytes");
            }
            Ok(())
        })(),
        "btree-sim" => (|| {
            // the leaf-split simulation against driver/diag/btree_fill.py's loads
            let f = args.get(2).ok_or("usage: capacity-model btree-sim BTREE-FILL.jsonl")?;
            let text = std::fs::read_to_string(f).map_err(|e| e.to_string())?;
            for line in text.lines() {
                let v: serde_json::Value = serde_json::from_str(line).map_err(|e| e.to_string())?;
                let g = |k: &str| v[k].as_f64().unwrap_or(0.0);
                let key = v["key"].as_str().unwrap_or("p3");
                let item = if key == "i4ts" { 28 } else { 36 };
                let cap = (8152 / item) as u32;
                let foot = g("heap_bytes") / g("rows");
                let by_stream = v["order"].as_str() == Some("stream");
                let n_heap = 8192.0 / foot;
                let pat = chronicle_capacity_model::btree_sim::Pattern {
                    devices: g("d") as u32, per_device: g("k") as u32, rows: g("r") as u32, per_request: g("b") as u32, by_stream,
                    phased: v["phased"].as_bool().unwrap_or(false),
                };
                let t = std::time::Instant::now();
                let sim = chronicle_capacity_model::btree_sim::simulate(pat, cap, item <= 28, n_heap, 0.9);
                let est = chronicle_capacity_model::btree_sim::grouped_leaves(pat, cap, item <= 28, n_heap, 0.9, &[]);
                println!("{:40} measured {:6} simulated {:6} ({:+.1}%) sampled {:8.0} ({:+.1}%) heap rows/page {:.1} {:.0} ms", v["variant"].as_str().unwrap_or(""),
                    g("leaf_pages"), sim, 100.0 * (sim / g("leaf_pages") - 1.0), est, 100.0 * (est / g("leaf_pages") - 1.0), n_heap, t.elapsed().as_secs_f64() * 1e3);
            }
            Ok(())
        })(),
        "btree-trace" => (|| {
            // leaf pages of an exact insert sequence: lines "partition stream request" (driver/diag/sensor_trace.py)
            let f = args.get(2).ok_or("usage: capacity-model btree-trace TRACE.txt ITEM_BYTES HEAP_ROWS_PER_PAGE")?;
            let item: usize = args.get(3).and_then(|x| x.parse().ok()).ok_or("ITEM_BYTES")?;
            let heap: f64 = args.get(4).and_then(|x| x.parse().ok()).ok_or("HEAP_ROWS_PER_PAGE")?;
            let text = std::fs::read_to_string(f).map_err(|e| e.to_string())?;
            let mut parts: std::collections::BTreeMap<u32, Vec<(u32, u32)>> = Default::default();
            for line in text.lines() {
                let v: Vec<u32> = line.split_whitespace().filter_map(|x| x.parse().ok()).collect();
                if v.len() == 3 {
                    parts.entry(v[0]).or_default().push((v[1], v[2]));
                }
            }
            let cap = (chronicle_capacity_model::pglayout::BTREE_USABLE / item) as u32;
            for (p, tr) in &parts {
                let leaves = chronicle_capacity_model::btree_sim::simulate_trace(tr, cap, item <= chronicle_capacity_model::pglayout::SPLIT_AFTER_NEW_MAX, heap, 0.9);
                println!("partition {p}: {} rows, {leaves} leaves, {:.1}% full", tr.len(), 100.0 * tr.len() as f64 / (leaves * cap as f64));
            }
            Ok(())
        })(),
        "gen-coefficients" => generate::run(
            &arg(&args, "--bench").unwrap_or_default(),
            &arg(&args, "--calib").unwrap_or_default(),
            &arg(&args, "--out").unwrap_or_else(|| "data/coefficients.toml".into()),
        ),
        "validate" => validate::run(
            &arg(&args, "--runs").unwrap_or_default(),
            &arg(&args, "--out-md").unwrap_or_else(|| "VALIDATION.md".into()),
            &arg(&args, "--out-status").unwrap_or_else(|| "data/validation.toml".into()),
        ),
        _ => {
            eprintln!("usage: capacity-model report|preflight|usage-forecast|defaults|resolve|predict|page-grid|backup-calendar|gen-coefficients|validate ...");
            Err(String::new())
        }
    };
    match res {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            if !e.is_empty() {
                eprintln!("error: {e}");
            }
            ExitCode::FAILURE
        }
    }
}

/// Set a dotted path (e.g. `study.collection_days`, `schema.partition`) in a TOML document; the value is parsed as
/// TOML (numbers, booleans) and falls back to a string.
fn set_path(doc: &mut toml::Value, path: &str, raw: &str) -> Result<(), String> {
    let v: toml::Value = toml::from_str::<toml::Table>(&format!("x = {raw}")).map(|t| t["x"].clone()).unwrap_or_else(|_| toml::Value::String(raw.into()));
    let mut cur = doc;
    let parts: Vec<&str> = path.split('.').collect();
    for (i, p) in parts.iter().enumerate() {
        let t = cur.as_table_mut().ok_or(format!("{path}: not a table at {p}"))?;
        if i + 1 == parts.len() {
            t.insert(p.to_string(), v.clone());
            return Ok(());
        }
        cur = t.entry(p.to_string()).or_insert(toml::Value::Table(Default::default()));
    }
    Ok(())
}

fn table(args: &[String]) -> Result<(), String> {
    let path = args.get(2).ok_or("table STUDY.toml --vary PATH=V1,V2 --keys K1,K2 [--set PATH=V]")?;
    let base: toml::Value = toml::from_str(&std::fs::read_to_string(path).map_err(|e| format!("{path}: {e}"))?).map_err(|e| e.to_string())?;
    let vary = arg(args, "--vary").ok_or("--vary PATH=V1,V2,..")?;
    let (vpath, vals) = vary.split_once('=').ok_or("--vary PATH=V1,V2")?;
    let keys: Vec<String> = arg(args, "--keys").ok_or("--keys K1,K2")?.split(',').map(str::to_string).collect();
    let sets: Vec<(String, String)> = args.windows(2).filter(|w| w[0] == "--set").filter_map(|w| w[1].split_once('=').map(|(a, b)| (a.to_string(), b.to_string()))).collect();
    let coef = coefs(args)?;
    let mut header = format!("| {vpath} |");
    let mut rule = "|---|".to_string();
    let mut rows = Vec::new();
    let mut usage = false;
    for val in vals.split(',') {
        let mut doc = base.clone();
        for (p, v) in &sets {
            set_path(&mut doc, p, v)?;
        }
        set_path(&mut doc, vpath, val)?;
        let cfg = Config::from_toml(&toml::to_string(&doc).map_err(|e| e.to_string())?)?;
        usage |= models_usage(&cfg);
        let r = evaluate(&cfg, &coef);
        let mut line = format!("| {val} |");
        for k in &keys {
            let o = r.outputs.iter().find(|o| &o.key == k).ok_or(format!("no output {k}"))?;
            let f = |x: f64| chronicle_capacity_model::report::fmt_value(o.unit, x);
            if (o.hi - o.lo).abs() <= 1e-9 * o.value.abs().max(1.0) {
                line.push_str(&format!(" {} |", f(o.value)));
            } else {
                line.push_str(&format!(" {} ({}..{}) |", f(o.value), f(o.lo), f(o.hi)));
            }
        }
        rows.push(line);
    }
    for k in &keys {
        header.push_str(&format!(" {k} |"));
        rule.push_str("---:|");
    }
    let set_txt: Vec<String> = sets.iter().map(|(a, b)| format!("{a}={b}")).collect();
    if usage {
        println!("{USAGE_SCOPE}\n");
    }
    println!("{path}{}\n\n{header}\n{rule}", if set_txt.is_empty() { String::new() } else { format!(" with {}", set_txt.join(", ")) });
    for r in rows {
        println!("{r}");
    }
    Ok(())
}

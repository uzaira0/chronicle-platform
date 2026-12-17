//! Every input changes at least one estimate, unless `input::SERVER_ONLY` says why it cannot.
//!
//! Fable's M18 on 18628b3d: inputs that no formula read sat in the configuration and the page looked as if they
//! mattered. This test walks every leaf of `Config::default()` as JSON, changes it, and asks whether any output's
//! value or range, or any status line, moved. Some inputs act only in a particular setting (the day-row rebuild only
//! under S6b, retention counts only for the engine that uses them), so each leaf is tried in each of the CONTEXTS
//! below and passes if it moves something in one of them. A changed configuration that `Config::problems` rejects is
//! not counted as a change.

use chronicle_capacity_model::input::{Config, SERVER_ONLY};
use chronicle_capacity_model::{Coefficients, evaluate};
use serde_json::{Value, json};

/// Settings that select a situation in which some inputs act. Each is applied on top of the defaults (with 50 iOS
/// devices added, so iOS inputs act).
fn contexts() -> Vec<(&'static str, Value)> {
    vec![
        ("defaults", json!({})),
        ("rolling 120-day study", json!({"study": {"enrollment": "rolling", "study_days": 120.0}})),
        ("90-day collection", json!({"study": {"collection_days": 90.0}})),
        ("sensors all day", json!({"study": {"screen_on_only": false}})),
        ("S6b day rows", json!({"schema": {"sensor_layout": "S6b", "partition": "none"}})),
        ("S4 zstd, no partitions", json!({"schema": {"sensor_layout": "S4", "codec": "zstd19_plain", "partition": "none"}})),
        ("S2a arrays", json!({"schema": {"sensor_layout": "S2a", "partition": "none"}})),
        // a row per reading: the stream id's width is not absorbed by alignment padding as it is in the burst rows
        ("S1 rows", json!({"schema": {"sensor_layout": "S1", "partition": "none"}, "study": {"android_devices": 20}})),
        // REPACK (CONCURRENTLY) holds a slot, capped by max_slot_wal_keep_size
        ("REPACK (CONCURRENTLY)", json!({"maintenance": {"repack_tool": "repack_concurrently"}})),
        // the default is A + B (pg_dump into restic) since 9 Dec; pgBackRest's inputs (fulls, retention, block
        // incremental, WAL archive, the vacuum reloptions that decide what an incremental copies) act only under 12.1 C
        ("pgBackRest (12.1 C)", json!({"backup": {"engine": "pgbackrest"}})),
        ("pg_dump + restic, 120 days", json!({"backup": {"engine": "pgdump_restic"}, "study": {"collection_days": 120.0}})),
        ("per-partition pg_dump", json!({"backup": {"engine": "pgdump_partitioned"}, "study": {"collection_days": 120.0}})),
        ("monitoring", json!({"host": {"monitoring": true}})),
        ("synchronized uploads", json!({"upload": {"synchronized": true}})),
        ("small host", json!({"host": {"ram_gb": 4.0, "cpu_cores": 2, "data_disk_gb": 200.0, "backup_disk_gb": 0.0}})),
    ]
}

/// Values tried for string inputs; every string leaf must have an entry, so a new enum input cannot slip past.
fn string_alternatives(field: &str) -> Option<&'static [&'static str]> {
    Some(match field {
        "enrollment" => &["rolling", "together"],
        "mode" => &["on_change", "schedule"],
        "data_profile" => &["hapt_gyro", "tablet_mag", "hapt_acc"],
        "platform" => &["ios", "any", "android"],
        "layout" => &["android_usage_events", "upload_diagnostics", "ios_screen_time_captures"],
        "burst_order" => &["stream", "time"],
        "sensor_layout" => &["S1", "S2a", "S3a", "S4", "S6b", "S5"],
        "codec" => &["zstd19_plain", "zstd3_shuffle", "raw", "pcodec"],
        "burst_columns" => &["proposal", "bench", "final"],
        "offsets" => &["us", "ns"],
        "partition" => &["none", "week", "month"],
        "payload_storage" => &["external", "main", "extended"],
        "burst_key" => &["uuid_per_burst", "natural"],
        "stream_id" => &["int4", "int8"],
        "wal_compression" => &["off", "pglz", "lz4", "zstd"],
        "wal_level" => &["logical"],
        "engine" => &["pgdump_full", "pgdump_restic", "pgdump_partitioned", "pgbackrest"],
        "repack_tool" => &["repack_concurrently", "pg_repack"],
        _ => return None,
    })
}

/// Not study inputs: identifiers that name a row, and `run`, the conditions of a measured run (absent in a study,
/// set only by the validator).
const IDENTIFIERS: &[&str] = &["sensors[].name", "events[].name", "run"];

fn merge(base: &mut Value, over: &Value) {
    match (base, over) {
        (Value::Object(b), Value::Object(o)) => {
            for (k, v) in o {
                merge(b.entry(k.clone()).or_insert(Value::Null), v);
            }
        }
        (b, o) => *b = o.clone(),
    }
}

/// (path into the JSON, name with array indexes folded to `[]`)
fn leaves(v: &Value, path: Vec<Value>, out: &mut Vec<(Vec<Value>, String)>) {
    match v {
        Value::Object(m) => {
            for (k, x) in m {
                let mut p = path.clone();
                p.push(json!(k));
                leaves(x, p, out);
            }
        }
        // an array of numbers is one input (monitoring_mem_limits_mb): change its first element
        Value::Array(a) if a.iter().all(Value::is_number) => {
            if !a.is_empty() {
                let mut p = path.clone();
                p.push(json!(0));
                out.push((p, name_of(&path)));
            }
        }
        Value::Array(a) => {
            for (i, x) in a.iter().enumerate() {
                let mut p = path.clone();
                p.push(json!(i));
                leaves(x, p, out);
            }
        }
        _ => out.push((path.clone(), name_of(&path))),
    }
}

fn name_of(path: &[Value]) -> String {
    let mut s = String::new();
    for p in path {
        match p {
            Value::String(k) => {
                if !s.is_empty() {
                    s.push('.');
                }
                s.push_str(k);
            }
            _ => s.push_str("[]"),
        }
    }
    s
}

fn at<'a>(v: &'a mut Value, path: &[Value]) -> &'a mut Value {
    let mut cur = v;
    for p in path {
        cur = match p {
            Value::String(k) => cur.get_mut(k.as_str()).expect("path"),
            Value::Number(i) => cur.get_mut(i.as_u64().expect("index") as usize).expect("path"),
            _ => unreachable!(),
        };
    }
    cur
}

fn candidates(v: &Value, field: &str) -> Vec<Value> {
    match v {
        Value::Bool(b) => vec![json!(!b)],
        Value::Number(n) if n.is_u64() || n.is_i64() => {
            let x = n.as_i64().unwrap_or(0);
            let mut c = vec![json!(x + 1), json!(x * 2), json!(1)];
            if x > 1 {
                c.push(json!(x - 1));
            }
            c
        }
        Value::Number(n) => {
            let x = n.as_f64().unwrap();
            vec![json!(x * 1.5), json!(x * 0.5), json!(x + 1.0), json!(x + 30.0), json!(10.0), json!(200.0)]
        }
        Value::String(s) => match string_alternatives(field) {
            Some(alts) => alts.iter().filter(|a| *a != s).map(|a| json!(a)).collect(),
            None => panic!("string input `{field}` has no alternatives in tests/inputs.rs; add its values"),
        },
        Value::Null if field == "start_utc" => vec![json!("2027-01-02T00:00:00Z")],
        _ => vec![],
    }
}

fn fingerprint(cfg: &Config, coef: &Coefficients) -> String {
    let r = evaluate(cfg, coef);
    let mut s = String::new();
    for o in &r.outputs {
        s.push_str(&format!("{}={:e},{:e},{:e};", o.key, o.value, o.lo, o.hi));
    }
    for c in &r.checks {
        s.push_str(&format!("{}:{};", c.level, c.text));
    }
    s
}

#[test]
fn every_input_moves_an_estimate() {
    let coef = Coefficients::builtin();
    let mut base = serde_json::to_value(Config::default()).unwrap();
    merge(&mut base, &json!({"study": {"ios_devices": 50}}));
    let mut list = Vec::new();
    leaves(&base, vec![], &mut list);
    let server_only: Vec<&str> = SERVER_ONLY.iter().map(|(k, _)| *k).collect();

    let ctx: Vec<(&str, Value, String)> = contexts()
        .into_iter()
        .map(|(n, over)| {
            let mut c = base.clone();
            merge(&mut c, &over);
            let cfg: Config = serde_json::from_value(c.clone()).unwrap();
            assert!(cfg.problems().is_empty(), "context {n}: {:?}", cfg.problems());
            let fp = fingerprint(&cfg, &coef);
            (n, c, fp)
        })
        .collect();

    // a name passes when any of its leaves (any row of an array) moves something in any context; the leaves are
    // shared out over threads (one evaluation is a fraction of a second, and there are a few hundred leaves)
    let todo: Vec<&(Vec<Value>, String)> =
        list.iter().filter(|(_, n)| !server_only.contains(&n.as_str()) && !IDENTIFIERS.contains(&n.as_str())).collect();
    let threads = std::thread::available_parallelism().map(|n| n.get()).unwrap_or(4).min(16);
    let chunk = todo.len().div_ceil(threads).max(1);
    let mut moved: std::collections::BTreeMap<String, bool> = Default::default();
    std::thread::scope(|sc| {
        let hs: Vec<_> = todo
            .chunks(chunk)
            .map(|part| {
                let (ctx, coef) = (&ctx, &coef);
                sc.spawn(move || {
                    let mut m: std::collections::BTreeMap<String, bool> = Default::default();
                    for (path, name) in part {
                        if *m.get(name).unwrap_or(&false) {
                            continue;
                        }
                        let field = name.rsplit('.').next().unwrap().trim_end_matches("[]");
                        let mut hit = false;
                        'ctx: for (_n, c, fp) in ctx {
                            let mut cc = c.clone();
                            let orig = at(&mut cc, path).clone();
                            for cand in candidates(&orig, field) {
                                *at(&mut cc, path) = cand;
                                let Ok(cfg) = serde_json::from_value::<Config>(cc.clone()) else { continue };
                                if !cfg.problems().is_empty() {
                                    continue;
                                }
                                if fingerprint(&cfg, coef) != *fp {
                                    hit = true;
                                    break 'ctx;
                                }
                            }
                        }
                        let e = m.entry(name.clone()).or_insert(false);
                        *e |= hit;
                    }
                    m
                })
            })
            .collect();
        for h in hs {
            for (k, v) in h.join().unwrap() {
                *moved.entry(k).or_insert(false) |= v;
            }
        }
    });
    let dead: Vec<&String> = moved.iter().filter(|(_, h)| !**h).map(|(n, _)| n).collect();
    assert!(dead.is_empty(), "inputs that change no estimate in any context (wire them, retire them, or add them to SERVER_ONLY with the reason): {dead:?}");
    // and SERVER_ONLY names real inputs
    let names: Vec<&String> = list.iter().map(|(_, n)| n).collect();
    for k in &server_only {
        assert!(names.iter().any(|n| n == k), "SERVER_ONLY lists {k}, which is not an input");
    }
}

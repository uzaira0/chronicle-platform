//! Validation status of each output, read from `data/validation.toml`, which `capacity-model validate` writes from
//! the prediction-against-measurement table (VALIDATION.md is generated from the same rows).

use std::collections::BTreeMap;

pub const BUILTIN: &str = include_str!("../data/validation.toml");

#[derive(serde::Deserialize)]
pub struct UsageSize {
    pub table_bytes: u64,
    pub index_bytes: u64,
    pub total_bytes: u64,
    pub bytes_per_event: f64,
    pub toast_bytes: Option<u64>,
}

#[derive(serde::Deserialize)]
pub struct UsageHoldout {
    pub usage_v17: UsageSize,
    pub android_usage_events: UsageSize,
    pub client_record_ids: UsageSize,
    pub v17_wal_bytes: u64,
    pub inline_wal_bytes: u64,
}

impl UsageHoldout {
    pub const ROWS: u64 = 10 * 30 * 197;

    pub fn load() -> Result<Self, String> {
        serde_json::from_str(include_str!("../inputs/bench/logs/usage_holdout.json"))
            .map_err(|e| e.to_string())
    }
}

#[derive(serde::Deserialize, Default)]
struct File {
    #[serde(default)]
    status: BTreeMap<String, String>,
}

pub fn status() -> BTreeMap<String, String> {
    toml::from_str::<File>(BUILTIN).map(|f| f.status).unwrap_or_default()
}

/// A timed run is contended when the load its timings saw (`load_at_load_start`) was above this: two per logical
/// core (32). Contended runs' timings are left out of the timing fits when uncontended runs measured the same
/// thing, and are reported apart in VALIDATION.md.
pub const CONTENDED_LOAD: f64 = 64.0;

/// The load a run's timings saw: the highest 1-minute load average among the readings when its timed load began,
/// when it ended (driver since 8 Dec 18:1x) and when the run ended. The average lags, so the start alone missed
/// contention that rose during a load (V5 on 8 Dec: 13 at the start, 367 at the end, 8 times its earlier wall time).
/// Readings are the driver's own (`conditions.loadavg_*`) or the runaway-guard samples of diag/backfill_load.py.
pub fn load_at_load_start(v: &serde_json::Value) -> Option<f64> {
    let c = &v["conditions"];
    let one = |k: &str| -> Option<f64> {
        c[format!("loadavg_{k}")].as_array().and_then(|a| a.first()).and_then(serde_json::Value::as_f64)
            .or_else(|| c[format!("loadavg_{k}_sampled")]["load"].as_array().and_then(|a| a.first()).and_then(serde_json::Value::as_f64))
    };
    ["load_start", "load_end", "end"].iter().filter_map(|k| one(k)).reduce(f64::max)
}

/// Outputs that are times or CPU: compared and fitted only on runs made under the shared timing lock
/// (bench/.timing.lock); untimed runs contribute bytes, WAL, memory and counts.
pub fn is_timing_key(k: &str) -> bool {
    k.starts_with("tput.") || k.starts_with("cpu.") || k.starts_with("lat.") || (k.starts_with("maint.") && !k.contains("free_needed"))
}

/// Parse a run's result.json. Python's json writes NaN and Infinity for undefined floats (pgstatindex's density of
/// an empty index), which JSON does not allow; outside strings they become null here, so such a run is read, not
/// dropped. Test `result_json_nan_is_null`.
pub fn parse_result(s: &str) -> Result<serde_json::Value, String> {
    let mut out = String::with_capacity(s.len());
    let (mut in_str, mut esc) = (false, false);
    let b = s.as_bytes();
    let mut i = 0;
    while i < b.len() {
        let c = b[i] as char;
        if in_str {
            out.push(c);
            if esc {
                esc = false;
            } else if c == '\\' {
                esc = true;
            } else if c == '"' {
                in_str = false;
            }
            i += 1;
            continue;
        }
        if c == '"' {
            in_str = true;
        }
        let rest = &s[i..];
        if let Some(tok) = ["-Infinity", "Infinity", "NaN"].iter().find(|t| rest.starts_with(**t)) {
            out.push_str("null");
            i += tok.len();
            continue;
        }
        // copy one UTF-8 character
        let ch = rest.chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    let mut v: serde_json::Value = serde_json::from_str(&out).map_err(|e| e.to_string())?;
    // inputs retired since the run was made
    if let Some(c) = v.get_mut("config") {
        crate::input::strip_retired(c);
    }
    vacuum_evidence(&mut v);
    if let Some(share) = android_session_active_share(&v) {
        v["config"]["run"]["android_session_active_share"] = serde_json::json!(share);
    }
    // the storage move's copied bytes: a replay input of maint.storage_move_downtime, and the measurement that
    // disk.move_volume (the model's estimate from pre-move inputs) is compared with
    if let Some(b) = v["raw"]["move"]["bytes"].as_f64() {
        if v["config"]["run"].is_object() && v["config"]["run"].get("move_bytes").is_none() {
            v["config"]["run"]["move_bytes"] = serde_json::json!(b);
        }
        if v["measured"].is_object() {
            v["measured"]["disk.move_volume"] = serde_json::json!(b);
        }
    }
    Ok(v)
}

fn android_session_active_share(v: &serde_json::Value) -> Option<f64> {
    let cfg = &v["config"];
    let wall = cfg["run"]["load_wall_s"].as_f64().filter(|&w| w > 0.0)?;
    let n = cfg["run"]["clients"].as_u64().filter(|&n| n > 0)?;
    let android = cfg["study"]["android_devices"].as_u64().filter(|&a| a > 0)?;
    let raw = &v["raw"]["load_sessions"];
    let (ends, ordered) = if let Some(ends) = raw["ends_by_session_s"].as_array() {
        (ends, true)
    } else if cfg["study"]["ios_devices"].as_u64().unwrap_or(0) == 0 {
        // Legacy logs sort end times, so their mean approximates attendance only for a single platform.
        (raw["ends_s"].as_array()?, false)
    } else {
        return None;
    };
    if ends.len() as u64 != n {
        return None;
    }
    ends.iter().enumerate().try_fold(0.0, |sum, (i, end)| {
        let weight = if ordered { android.saturating_sub(i as u64).div_ceil(n) as f64 / android as f64 } else { 1.0 / n as f64 };
        Some(sum + (end.as_f64()? / wall).clamp(0.0, 1.0) * weight)
    })
}

/// Which sensor partitions' heap and TOAST tables autovacuum vacuumed during a run's load, and when (run conditions
/// `vacuumed_heap`, `vacuumed_toast`, `vacuum_at_heap`, `vacuum_at_toast`, `vacuum_evidence_uncertain`). A vacuum after a checkpoint images every page it freezes
/// (RESULTS.md MEASURE 10), so the run's freeze images depend on it; when autovacuum wakes is set by the server's
/// start, not by the load, so it is a condition of the run, not something the model predicts.
/// - raw.autovacuum (driver from 9 Dec): relations with autovacuum_count > 0 whose last_autovacuum falls in the load
///   window, the TOAST tables mapped to partitions by raw.sensor_toast_of;
/// - otherwise images of a relation's visibility-map fork (fork 2) in the load's WAL (raw.fpi_by_rel). The same
///   catalog map identifies TOAST owners. For each unmapped non-system TOAST table with VM images,
///   unassigned_toast_fpi gives the total captured image bytes as a ceiling on its direct vacuum image contribution.
fn vacuum_evidence(v: &mut serde_json::Value) {
    let parts = v["config"]["run"]["partitions"].as_u64().unwrap_or(0) as usize;
    if v["config"]["run"].is_null() || parts == 0 {
        return;
    }
    let part_of = |name: &str| -> Option<usize> { name.strip_prefix("android_sensor_bursts_p").and_then(|n| n.parse::<usize>().ok()) };
    let (mut heap, mut toast) = (vec![false; parts], vec![false; parts]);
    let (mut at_heap, mut at_toast): (Vec<Option<f64>>, Vec<Option<f64>>) = (vec![None; parts], vec![None; parts]);
    let uncertain;
    let raw = &v["raw"];
    let toast_of: BTreeMap<&str, usize> = raw["sensor_toast_of"].as_object().into_iter().flatten()
        .filter_map(|(part, t)| {
            let name = t.as_str()?;
            let p = part_of(part).filter(|p| *p < parts)?;
            Some((name.strip_prefix("pg_toast.").unwrap_or(name), p))
        }).collect();
    let win = &raw["autovacuum_load_window"];
    let load_window = win[0].as_f64().zip(win[1].as_f64()).filter(|(t0, t1)| t0 <= t1);
    if let (Some(av), Some((t0, t1))) = (raw["autovacuum"].as_array(), load_window) {
        uncertain = toast_of.is_empty();
        for r in av {
            let (Some(name), Some(n), Some(t)) = (r[0].as_str(), r[1].as_f64(), r[3].as_f64()) else { continue };
            if n <= 0.0 || t < t0 || t > t1 {
                continue;
            }
            let share = Some(((t - t0) / (t1 - t0).max(1e-9)).clamp(0.0, 1.0));
            if let Some(p) = part_of(name).filter(|p| *p < parts) {
                heap[p] = true;
                at_heap[p] = share;
            } else if let Some(&p) = toast_of.get(name.strip_prefix("pg_toast.").unwrap_or(name)) {
                toast[p] = true;
                at_toast[p] = share;
            }
        }
    } else if let Some(fb) = raw["fpi_by_rel"].as_array() {
        let mut unmapped: BTreeMap<&str, (bool, Option<u64>)> = BTreeMap::new();
        for r in fb {
            let (Some(name), Some(fork)) = (r[0].as_str(), r[1].as_u64()) else { continue };
            let name = name.strip_prefix("pg_toast.").unwrap_or(name);
            if let Some(p) = part_of(name) {
                if fork == 2 && p < parts {
                    heap[p] = true;
                }
            } else if let Some(&p) = toast_of.get(name) {
                if fork == 2 {
                    toast[p] = true;
                }
            } else if name.strip_prefix("pg_toast_").and_then(|n| n.parse::<u64>().ok()).is_some_and(|o| o >= 16384) {
                let (vm, bytes) = unmapped.entry(name).or_insert((false, Some(0)));
                *vm |= fork == 2;
                *bytes = bytes.zip(r[4].as_u64()).and_then(|(sum, size)| sum.checked_add(size));
            }
        }
        // Heap and TOAST vacuum thresholds are independent. An OID or a matching count supplies no owner.
        let unassigned: BTreeMap<_, _> = unmapped.into_iter().filter_map(|(name, (vm, bytes))| vm.then_some((name, bytes))).collect();
        uncertain = !unassigned.is_empty() || heap.iter().chain(toast.iter()).any(|b| *b);
        if !unassigned.is_empty() {
            v["unassigned_toast_fpi"] = serde_json::json!(unassigned);
        }
    } else {
        return;
    }
    let run = &mut v["config"]["run"];
    if run.get("vacuumed_heap").is_none() {
        run["vacuumed_heap"] = serde_json::json!(heap);
        run["vacuumed_toast"] = serde_json::json!(toast);
        run["vacuum_at_heap"] = serde_json::json!(at_heap);
        run["vacuum_at_toast"] = serde_json::json!(at_toast);
        run["vacuum_evidence_uncertain"] = serde_json::json!(uncertain);
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn result_json_nan_is_null() {
        let v = super::parse_result(r#"{"a": NaN, "b": [1, -Infinity, Infinity], "s": "NaN stays", "e": "q\"NaN"}"#).unwrap();
        assert!(v["a"].is_null() && v["b"][1].is_null() && v["b"][2].is_null());
        assert_eq!(v["s"], "NaN stays");
        assert_eq!(v["e"], "q\"NaN");
        assert_eq!(v["b"][0], 1);
    }

    /// The heap on p00 and the TOAST table on p01 can vacuum independently within the same load.
    #[test]
    fn legacy_toast_vacuum_requires_catalog_identity() {
        let mut source = serde_json::json!({
            "config": {"run": {"partitions": 2}},
            "raw": {"fpi_by_rel": [
                ["android_sensor_bursts_p00", 2, 2, 1, 120],
                ["pg_toast.pg_toast_20001", 2, 3, 1, 180],
                ["pg_toast.pg_toast_20001", 0, 9, 8, 72000],
                ["pg_toast.pg_toast_2619", 2, 2, 1, 120]
            ]}
        });
        let replay = |source: &serde_json::Value| super::parse_result(&source.to_string()).unwrap();
        let legacy = replay(&source);
        assert_eq!(legacy["config"]["run"]["vacuumed_heap"], serde_json::json!([true, false]));
        assert_eq!(legacy["config"]["run"]["vacuumed_toast"], serde_json::json!([false, false]));
        assert_eq!(legacy["config"]["run"]["vacuum_evidence_uncertain"], serde_json::json!(true));
        let unassigned = serde_json::json!({"pg_toast_20001": 72180});
        assert_eq!(legacy["unassigned_toast_fpi"], unassigned);

        // Seeing both TOAST tables' WAL does not establish the owner of either relation.
        source["raw"]["fpi_by_rel"].as_array_mut().unwrap().push(serde_json::json!(["pg_toast.pg_toast_20000", 0, 1, 1, 8000]));
        let all_seen = replay(&source);
        assert_eq!(all_seen["config"]["run"]["vacuumed_toast"], serde_json::json!([false, false]));
        assert_eq!(all_seen["unassigned_toast_fpi"], unassigned);

        source["raw"]["sensor_toast_of"] = serde_json::json!({"android_sensor_bursts_p01": "pg_toast_20001"});
        let mapped = replay(&source);
        assert_eq!(mapped["config"]["run"]["vacuumed_heap"], serde_json::json!([true, false]));
        assert_eq!(mapped["config"]["run"]["vacuumed_toast"], serde_json::json!([false, true]));
        assert_eq!(mapped["config"]["run"]["vacuum_evidence_uncertain"], serde_json::json!(true));
        assert!(mapped["unassigned_toast_fpi"].is_null());
    }
}

//! Every output of every study in studies/ (value, range, label, unit, provenance, validation tag, and the report's
//! checks apart from the new usage scope warning) and every validation run's prediction equal the regression snapshots
//! (tests/fixtures/outputs-475eaace, written by `capacity-model report STUDY --json` and `capacity-model predict
//! RESULT.json`). The fixture path records the original 475eaace baseline. Intentional changes to predictions or
//! report evidence refresh it with model-work/lag/cap-save-outputs.sh in the same commit.

use chronicle_capacity_model::{Coefficients, Config, evaluate};
use serde_json::Value;

const FIX: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/fixtures/outputs-475eaace");

fn first_difference(path: &str, a: &Value, b: &Value) -> Option<String> {
    match (a, b) {
        (Value::Object(x), Value::Object(y)) => {
            for k in x.keys().chain(y.keys()) {
                let d = first_difference(&format!("{path}.{k}"), x.get(k).unwrap_or(&Value::Null), y.get(k).unwrap_or(&Value::Null));
                if d.is_some() {
                    return d;
                }
            }
            None
        }
        (Value::Array(x), Value::Array(y)) => {
            if x.len() != y.len() {
                return Some(format!("{path}: {} items against {}", x.len(), y.len()));
            }
            x.iter().zip(y).enumerate().find_map(|(i, (p, q))| first_difference(&format!("{path}[{i}]"), p, q))
        }
        // numbers compare by their f64 bits (both sides parsed from the shortest round-trip text)
        (Value::Number(x), Value::Number(y)) if x.as_f64().map(f64::to_bits) == y.as_f64().map(f64::to_bits) => None,
        _ if a == b => None,
        _ => Some(format!("{path}: {a} against {b}")),
    }
}

/// A saved file, its numbers parsed by Rust's correctly rounded `str::parse` (serde_json's default parser can be a
/// bit off in the last place for long mantissas, which made equal outputs compare unequal).
fn saved(sub: &str, name: &str) -> Value {
    let p = format!("{FIX}/{sub}/{name}.json");
    let text = std::fs::read_to_string(&p).unwrap_or_else(|e| panic!("{p}: {e}"));
    let b = text.as_bytes();
    let mut i = 0;
    let v = parse(b, &mut i);
    skip_ws(b, &mut i);
    assert_eq!(i, b.len(), "{p}: trailing text");
    v
}

fn skip_ws(b: &[u8], i: &mut usize) {
    while *i < b.len() && b[*i].is_ascii_whitespace() {
        *i += 1;
    }
}

fn parse(b: &[u8], i: &mut usize) -> Value {
    skip_ws(b, i);
    match b[*i] {
        b'{' => {
            *i += 1;
            let mut m = serde_json::Map::new();
            loop {
                skip_ws(b, i);
                if b[*i] == b'}' {
                    *i += 1;
                    return Value::Object(m);
                }
                let Value::String(k) = parse(b, i) else { panic!("object key") };
                skip_ws(b, i);
                assert_eq!(b[*i], b':');
                *i += 1;
                let v = parse(b, i);
                m.insert(k, v);
                skip_ws(b, i);
                if b[*i] == b',' {
                    *i += 1;
                }
            }
        }
        b'[' => {
            *i += 1;
            let mut a = Vec::new();
            loop {
                skip_ws(b, i);
                if b[*i] == b']' {
                    *i += 1;
                    return Value::Array(a);
                }
                a.push(parse(b, i));
                skip_ws(b, i);
                if b[*i] == b',' {
                    *i += 1;
                }
            }
        }
        b'"' => {
            // a string token, escapes and all, decoded by serde_json
            let start = *i;
            *i += 1;
            while b[*i] != b'"' {
                *i += if b[*i] == b'\\' { 2 } else { 1 };
            }
            *i += 1;
            serde_json::from_slice(&b[start..*i]).unwrap()
        }
        b't' => {
            *i += 4;
            Value::Bool(true)
        }
        b'f' => {
            *i += 5;
            Value::Bool(false)
        }
        b'n' => {
            *i += 4;
            Value::Null
        }
        _ => {
            let start = *i;
            while *i < b.len() && matches!(b[*i], b'-' | b'+' | b'.' | b'e' | b'E' | b'0'..=b'9') {
                *i += 1;
            }
            let t = std::str::from_utf8(&b[start..*i]).unwrap();
            if let Ok(n) = t.parse::<i64>() {
                Value::from(n)
            } else if let Ok(n) = t.parse::<u64>() {
                Value::from(n)
            } else {
                Value::from(t.parse::<f64>().unwrap_or_else(|e| panic!("{t}: {e}")))
            }
        }
    }
}

#[test]
fn every_study_report_is_unchanged() {
    let coef = Coefficients::builtin();
    let dir = concat!(env!("CARGO_MANIFEST_DIR"), "/studies");
    let mut names: Vec<String> = std::fs::read_dir(dir).unwrap().map(|e| e.unwrap().file_name().to_string_lossy().into_owned()).filter(|n| n.ends_with(".toml")).collect();
    names.sort();
    assert!(names.len() >= 5, "{names:?}");
    let mut bad = Vec::new();
    for n in &names {
        let cfg = Config::from_toml(&std::fs::read_to_string(format!("{dir}/{n}")).unwrap()).unwrap();
        let now = serde_json::to_value(evaluate(&cfg, &coef)).unwrap();
        let stem = n.trim_end_matches(".toml");
        let mut expected = saved("studies", stem);
        if cfg.study.android_devices > 0 {
            expected["checks"].as_array_mut().unwrap().insert(0, serde_json::json!({
                "level": "warn", "text": chronicle_capacity_model::model::USAGE_SCOPE
            }));
        }
        if let Some(d) = first_difference(stem, &now, &expected) {
            bad.push(d);
        }
    }
    assert!(bad.is_empty(), "{bad:#?}");
}

#[test]
fn every_validation_run_prediction_is_unchanged() {
    let coef = Coefficients::builtin();
    let mut bad = Vec::new();
    let mut n = 0;
    for set in ["runs", "contended"] {
        let dir = format!("{}/inputs/calib/{set}", env!("CARGO_MANIFEST_DIR"));
        let mut runs: Vec<String> = std::fs::read_dir(&dir).unwrap().map(|e| e.unwrap().file_name().to_string_lossy().into_owned()).collect();
        runs.sort();
        for r in runs {
            let p = format!("{dir}/{r}/result.json");
            let Ok(s) = std::fs::read_to_string(&p) else { continue };
            let v = chronicle_capacity_model::validation::parse_result(&s).unwrap();
            let cfg: Config = serde_json::from_value(v.get("config").cloned().unwrap_or(v)).unwrap();
            let rep = evaluate(&cfg, &coef);
            let now: serde_json::Map<String, Value> = rep
                .outputs
                .iter()
                .map(|o| (o.key.clone(), serde_json::json!({"value": o.value, "lo": o.lo, "hi": o.hi, "unit": o.unit, "label": o.label})))
                .collect();
            let name = format!("{set}-{r}");
            if let Some(d) = first_difference(&name, &Value::Object(now), &saved("runs", &name)) {
                bad.push(d);
            }
            n += 1;
        }
    }
    assert_eq!(n, 55, "validation runs found");
    assert!(bad.is_empty(), "{bad:#?}");
}

//! Coefficients fitted from the calibration runs (`inputs/calib/runs/C*/result.json`, written by
//! `driver/capdrive.py`). Validation runs (`V*`, `SOAK*`) are never read here.
//!
//! Two kinds of fit:
//! - direct: a ratio the run measured (bytes per second, CPU per byte, FPI compression), median over the runs;
//! - through the model: for coefficients that enter an output linearly, the model itself is evaluated with each
//!   coefficient set to 0 and to 1, and the measured outputs are solved for the coefficients by non-negative least
//!   squares, each run weighted by its own size (relative error). The fit and the validation therefore use one
//!   formula: there is no second copy of the model in the generator.
//!
//! Each coefficient's range is the fit's relative residual band (or the spread of the direct ratios).

use super::Gen;
use chronicle_capacity_model::coeff::Coef;
use chronicle_capacity_model::{Coefficients, Config, evaluate};
use serde_json::Value;
use std::collections::BTreeMap;

use chronicle_capacity_model::validation::{CONTENDED_LOAD, is_timing_key, load_at_load_start};

struct Run {
    name: String,
    /// 1-minute load average when the timed load began (validation::load_at_load_start)
    load: Option<f64>,
    cfg: Config,
    m: Value,
    raw: Value,
}

fn num(v: &Value, path: &[&str]) -> Option<f64> {
    super::get(v, path)
}

/// A least-squares line y = a + b x: the fit, the range of a and b over leave-one-out fits, and the relative residuals.
pub(crate) struct LineFit {
    pub(crate) a: f64,
    pub(crate) b: f64,
    pub(crate) a_range: (f64, f64),
    pub(crate) b_range: (f64, f64),
    pub(crate) residuals: (f64, f64),
}

/// Least squares y = a + b x; None with fewer than three points.
pub(crate) fn line_fit(p: &[(f64, f64)]) -> Option<LineFit> {
    fn ols(p: &[(f64, f64)]) -> Option<(f64, f64)> {
        let n = p.len() as f64;
        let (sx, sy) = p.iter().fold((0.0, 0.0), |m, (x, y)| (m.0 + x, m.1 + y));
        let (mx, my) = (sx / n, sy / n);
        let sxx: f64 = p.iter().map(|(x, _)| (x - mx) * (x - mx)).sum();
        if sxx <= 0.0 {
            return None;
        }
        let b = p.iter().map(|(x, y)| (x - mx) * (y - my)).sum::<f64>() / sxx;
        Some((my - b * mx, b))
    }
    if p.len() < 3 {
        return None;
    }
    let (a, b) = ols(p)?;
    let (mut alo, mut ahi, mut blo, mut bhi) = (a, a, b, b);
    let spread = |q: &[(f64, f64)]| q.iter().map(|x| x.0).fold(f64::MIN, f64::max) - q.iter().map(|x| x.0).fold(f64::MAX, f64::min);
    let full = spread(p);
    for i in 0..p.len() {
        let rest: Vec<(f64, f64)> = p.iter().enumerate().filter(|(j, _)| *j != i).map(|(_, x)| *x).collect();
        // leaving out the one point that carries the x spread leaves a slope the rest cannot determine (the CSV fit
        // without its one five-value run gave 10,000 ns per value): such a subset says nothing about the range
        if spread(&rest) < 0.1 * full {
            continue;
        }
        if let Some((a1, b1)) = ols(&rest) {
            (alo, ahi, blo, bhi) = (alo.min(a1), ahi.max(a1), blo.min(b1), bhi.max(b1));
        }
    }
    let (rmin, rmax) = p.iter().map(|(x, y)| (a + b * x - y) / y).fold((0.0f64, 0.0f64), |m, r| (m.0.min(r), m.1.max(r)));
    Some(LineFit { a, b, a_range: (alo.max(0.0), ahi), b_range: (blo.max(0.0), bhi), residuals: (rmin, rmax) })
}

pub(crate) fn median(mut v: Vec<f64>) -> Option<(f64, f64, f64)> {
    v.retain(|x| x.is_finite());
    if v.is_empty() {
        return None;
    }
    v.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let m = if v.len() % 2 == 1 { v[v.len() / 2] } else { 0.5 * (v[v.len() / 2 - 1] + v[v.len() / 2]) };
    Some((m, v[0], v[v.len() - 1]))
}

/// Coefficients made of what the generator has so far, the trial values `over`, and 0 for any other key the model
/// asks for (found by evaluating and catching the missing-key panic).
fn trial(g: &Gen, over: &[(String, f64)], placeholders: &mut [String]) -> Coefficients {
    let mut map: BTreeMap<String, Coef> = g.out.iter().map(|c| (c.key.clone(), c.clone())).collect();
    let mk = |k: &str, v: f64| Coef { key: k.into(), value: v, lo: v, hi: v, unit: String::new(), source: "trial".into(), queue: vec![], note: String::new() };
    for k in placeholders.iter() {
        map.entry(k.clone()).or_insert_with(|| mk(k, 0.0));
    }
    for (k, v) in over {
        map.insert(k.clone(), mk(k, *v));
    }
    Coefficients::from_vec(map.into_values().collect(), "trial")
}

/// Evaluate a run's configuration; keys the model reads that do not exist yet get a 0 placeholder.
fn eval(g: &Gen, cfg: &Config, over: &[(String, f64)], placeholders: &mut Vec<String>) -> BTreeMap<String, f64> {
    loop {
        let c = trial(g, over, placeholders);
        let prev = std::panic::take_hook();
        std::panic::set_hook(Box::new(|_| {}));
        let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| evaluate(cfg, &c)));
        std::panic::set_hook(prev);
        match r {
            Ok(rep) => return rep.outputs.into_iter().map(|o| (o.key, o.value)).collect(),
            Err(e) => {
                let msg = e.downcast_ref::<String>().cloned().or_else(|| e.downcast_ref::<&str>().map(|s| s.to_string())).unwrap_or_default();
                let key = msg.strip_prefix("coefficient ").and_then(|s| s.split(' ').next()).map(str::to_string);
                match key {
                    Some(k) if !placeholders.contains(&k) => placeholders.push(k),
                    _ => {
                        // a rate interpolation with no calibrated rates: a fit run whose profile is not calibrated
                        eprintln!("model evaluation failed: {msg}");
                        return BTreeMap::new();
                    }
                }
            }
        }
    }
}

/// Unconstrained least squares on the columns `cols` (normal equations, Gauss-Jordan with partial pivoting); the
/// other coefficients are 0.
fn ls_subset(rows: &[(Vec<f64>, f64)], cols: &[usize], k: usize) -> Vec<f64> {
    let n = cols.len();
    let mut out = vec![0.0; k];
    if n == 0 {
        return out;
    }
    let mut a = vec![vec![0.0; n + 1]; n];
    for (x, y) in rows {
        for i in 0..n {
            for j in 0..n {
                a[i][j] += x[cols[i]] * x[cols[j]];
            }
            a[i][n] += x[cols[i]] * y;
        }
    }
    // ridge of 1e-12 relative to the diagonal keeps a column of zeros solvable
    for (i, row) in a.iter_mut().enumerate() {
        row[i] += row[i].abs() * 1e-12 + 1e-300;
    }
    for c in 0..n {
        let p = (c..n).max_by(|&i, &j| a[i][c].abs().total_cmp(&a[j][c].abs())).unwrap();
        a.swap(c, p);
        let d = a[c][c];
        if d.abs() < 1e-300 {
            continue;
        }
        for v in a[c][c..=n].iter_mut() {
            *v /= d;
        }
        let pivot = a[c].clone();
        for (i, row) in a.iter_mut().enumerate() {
            let f = row[c];
            if i != c && f != 0.0 {
                for (v, p) in row[c..=n].iter_mut().zip(&pivot[c..=n]) {
                    *v -= f * p;
                }
            }
        }
    }
    for (i, &j) in cols.iter().enumerate() {
        out[j] = a[i][n];
    }
    out
}

/// Non-negative least squares: Lawson and Hanson's active-set algorithm (Solving Least Squares Problems, 1974,
/// ch. 23). It ends only when the KKT conditions hold: every coefficient held at 0 has a gradient A^T (y - A x) that
/// is not positive, so no move off the bound lowers the squared error. (The earlier elimination of the most negative
/// coefficient could drop a column for good and stop at a non-optimal point.)
fn nnls(rows: &[(Vec<f64>, f64)], k: usize) -> Vec<f64> {
    // each column scaled to unit norm, so the optimality tolerance means the same for every coefficient whatever its
    // units (Sol, db279ed1: with columns of 1e12 and 1, a shared tolerance of 200 accepted x2 = 0 against a gradient
    // of 1); the solution is scaled back after
    let norms: Vec<f64> = (0..k).map(|j| rows.iter().map(|(a, _)| a[j] * a[j]).sum::<f64>().sqrt()).collect();
    let scaled: Vec<(Vec<f64>, f64)> = rows.iter().map(|(a, y)| (a.iter().zip(&norms).map(|(v, n)| if *n > 0.0 { v / n } else { 0.0 }).collect(), *y)).collect();
    let x = nnls_unit(&scaled, k);
    x.iter().zip(&norms).map(|(v, n)| if *n > 0.0 { v / n } else { 0.0 }).collect()
}

/// Lawson-Hanson on columns of unit norm; panics when it ends without the KKT conditions (a fit that did not converge
/// must not write a coefficient).
fn nnls_unit(rows: &[(Vec<f64>, f64)], k: usize) -> Vec<f64> {
    let grad = |x: &[f64]| -> Vec<f64> {
        let mut w = vec![0.0; k];
        for (a, y) in rows {
            let r = y - a.iter().zip(x).map(|(p, q)| p * q).sum::<f64>();
            for (wj, aj) in w.iter_mut().zip(a) {
                *wj += aj * r;
            }
        }
        w
    };
    // columns have unit norm: |gradient_j| <= |y|, so the tolerance is relative to |y| for every column
    let ynorm = rows.iter().map(|(_, y)| y * y).sum::<f64>().sqrt().max(1e-300);
    let tol = 1e-10 * ynorm;
    let optimal = |x: &[f64], passive: &[bool]| -> bool {
        let w = grad(x);
        (0..k).all(|j| if passive[j] { w[j].abs() <= 1e-6 * ynorm } else { w[j] <= tol })
    };
    let mut x = vec![0.0; k];
    let mut passive = vec![false; k];
    for _ in 0..(3 * k + 10) {
        let w = grad(&x);
        let Some(j) = (0..k).filter(|&j| !passive[j] && w[j] > tol).max_by(|&a, &b| w[a].total_cmp(&w[b])) else {
            assert!(optimal(&x, &passive), "nnls: stopped without the KKT conditions holding");
            return x;
        };
        passive[j] = true;
        for _ in 0..(3 * k + 10) {
            let cols: Vec<usize> = (0..k).filter(|&i| passive[i]).collect();
            let z = ls_subset(rows, &cols, k);
            if cols.iter().all(|&i| z[i] > 0.0) {
                x = z;
                break;
            }
            // step from x towards z until the first passive coefficient reaches 0
            let alpha = cols.iter().filter(|&&i| z[i] <= 0.0).map(|&i| x[i] / (x[i] - z[i])).fold(f64::INFINITY, f64::min);
            for i in 0..k {
                x[i] += alpha * (z[i] - x[i]);
                if passive[i] && x[i] <= 1e-15 * x.iter().map(|v| v.abs()).fold(1.0, f64::max) {
                    x[i] = 0.0;
                    passive[i] = false;
                }
            }
        }
    }
    // the iteration caps were reached: only an optimal point is returned
    assert!(optimal(&x, &passive), "nnls: iteration limit reached without the KKT conditions holding");
    x
}

/// Fit `keys` so that the model's outputs match the measured ones: `pairs` are (model output, measured key).
fn contended(r: &Run) -> bool {
    r.raw["timed"].as_bool() == Some(true) && r.load.is_some_and(|l| l > CONTENDED_LOAD)
}

/// For a timing fit: the uncontended runs when any of them measured it (`has`), else all; and the provenance note
/// naming the contended runs left out or, when none was uncontended, used.
fn prefer_uncontended<'a>(runs: &[&'a Run], timing: bool, has: impl Fn(&Run) -> bool) -> (Vec<&'a Run>, String) {
    let c: Vec<&&Run> = runs.iter().filter(|r| contended(r) && has(r)).collect();
    if !timing || c.is_empty() {
        return (runs.to_vec(), String::new());
    }
    let names: Vec<String> = c.iter().map(|r| format!("{} at load {:.0}", r.name, r.load.unwrap_or(0.0))).collect();
    let unc: Vec<&Run> = runs.iter().copied().filter(|r| !contended(r)).collect();
    if unc.iter().any(|r| has(r)) {
        (unc, format!("; contended runs left out: {}", names.join(", ")))
    } else {
        (runs.to_vec(), format!("; only contended runs measured it: {}", names.join(", ")))
    }
}

/// The regression rows of `fit`: per run and measured output, the output's response to each coefficient.
fn fit_rows(g: &Gen, runs: &[&Run], keys: &[&str], pairs: &[(&str, &str)]) -> (Vec<(Vec<f64>, f64)>, Vec<String>) {
    let mut ph = Vec::new();
    let mut rows = Vec::new();
    let mut used = Vec::new();
    for r in runs {
        let zero: Vec<(String, f64)> = keys.iter().map(|k| (k.to_string(), 0.0)).collect();
        let y0 = eval(g, &r.cfg, &zero, &mut ph);
        let basis: Vec<BTreeMap<String, f64>> = (0..keys.len())
            .map(|i| {
                let mut o = zero.clone();
                o[i].1 = 1.0;
                eval(g, &r.cfg, &o, &mut ph)
            })
            .collect();
        for (out, meas) in pairs {
            let (Some(m), Some(b0)) = (r.m.get(*meas).and_then(Value::as_f64), y0.get(*out)) else { continue };
            if !(m.is_finite() && m > 0.0) {
                continue;
            }
            let x: Vec<f64> = basis.iter().map(|b| (b.get(*out).copied().unwrap_or(*b0) - b0) / m).collect();
            if x.iter().all(|v| *v == 0.0) {
                continue;
            }
            rows.push((x, (m - b0) / m));
            used.push(format!("{}:{}", r.name, out));
        }
    }
    (rows, used)
}

/// Columns the rows do not determine: Gram-Schmidt on the scaled columns, a column whose remainder is below 1e-6 of
/// its length lies in the span of the earlier ones (or is zero), so the fit could not set it apart.
fn undetermined_columns(rows: &[(Vec<f64>, f64)], k: usize) -> Vec<usize> {
    let mut basis: Vec<Vec<f64>> = Vec::new();
    let mut out = Vec::new();
    for j in 0..k {
        let col: Vec<f64> = rows.iter().map(|(x, _)| x[j]).collect();
        let norm = col.iter().map(|v| v * v).sum::<f64>().sqrt();
        if norm == 0.0 {
            out.push(j);
            continue;
        }
        let mut v: Vec<f64> = col.iter().map(|x| x / norm).collect();
        for b in &basis {
            let d: f64 = v.iter().zip(b).map(|(a, c)| a * c).sum();
            for (a, c) in v.iter_mut().zip(b) {
                *a -= d * c;
            }
        }
        let rem = v.iter().map(|a| a * a).sum::<f64>().sqrt();
        if rem < 1e-6 {
            out.push(j);
        } else {
            basis.push(v.iter().map(|a| a / rem).collect());
        }
    }
    out
}

fn fit(g: &mut Gen, runs_all: &[&Run], keys: &[&str], pairs: &[(&str, &str)], unit: &[&str], what: &str) {
    let timing = pairs.iter().any(|(_, m)| is_timing_key(m));
    let (pref, mut note) = prefer_uncontended(runs_all, timing, |r| pairs.iter().any(|(_, m)| r.m.get(*m).and_then(Value::as_f64).is_some()));
    let (mut rows, mut used) = fit_rows(g, &pref, keys, pairs);
    let mut runs: Vec<&Run> = pref;
    // the uncontended runs must still determine every coefficient (an all-zero column would leave it at 0): else all
    // runs, contended ones named
    let undetermined: Vec<&str> = undetermined_columns(&rows, keys.len()).into_iter().map(|i| keys[i]).collect();
    if timing && !undetermined.is_empty() && note.starts_with("; contended runs left out") {
        let (r2, u2) = fit_rows(g, runs_all, keys, pairs);
        rows = r2;
        used = u2;
        runs = runs_all.to_vec();
        let c: Vec<String> = runs.iter().filter(|r| contended(r)).map(|r| format!("{} at load {:.0}", r.name, r.load.unwrap_or(0.0))).collect();
        note = format!("; contended runs used, the uncontended ones do not determine {}: {}", undetermined.join(", "), c.join(", "));
    }
    let runs = &runs[..];
    if rows.is_empty() {
        eprintln!("fit {what}: no measurements");
        return;
    }
    let c = nnls(&rows, keys.len());
    let res: Vec<f64> = rows.iter().map(|(x, y)| x.iter().zip(&c).map(|(a, b)| a * b).sum::<f64>() - y).collect();
    let (rmin, rmax) = res.iter().fold((0.0f64, 0.0f64), |m, r| (m.0.min(*r), m.1.max(*r)));
    // the runs that contributed an equation (a run with no usable measurement of these outputs is not named)
    let mut names: Vec<&str> = used.iter().filter_map(|u| u.split(':').next()).collect();
    names.dedup();
    let _ = runs;
    for (i, k) in keys.iter().enumerate() {
        let v = c[i];
        let src = format!(
            "fit:inputs/calib/runs {} ({what}; {} equations, residuals (fit - measured) / measured {:+.1}%..{:+.1}%{note})",
            names.join(","), rows.len(), 100.0 * rmin, 100.0 * rmax
        );
        // the residual band, read as the coefficient's band: residuals are (prediction - measured) / measured, so a
        // run predicted 10% low (residual -0.10) raises hi by 10%, and one predicted 10% high lowers lo by 10%
        let (lo, hi) = (v * (1.0 - rmax).max(0.0), v * (1.0 - rmin));
        // a term held at 0 by the non-negative fit is one these runs cannot separate from the others, not a cost
        // measured as nothing
        let src = if v == 0.0 { format!("{src}; fits to 0 at the non-negative bound: these runs do not separate this term from the others") } else { src };
        super::push(g, k, v, lo.min(v), hi.max(v), unit.get(i).copied().unwrap_or(""), src);
    }
    eprintln!("fit {what}: {:?} -> {:?}; residuals {:+.3}..{:+.3}; rows {}", keys, c, rmin, rmax, used.len());
}

/// A direct ratio, median over the runs that have it.
fn direct(g: &mut Gen, runs: &[&Run], key: &str, unit: &str, what: &str, f: impl Fn(&Run) -> Option<f64>) {
    // the direct ratios are measured during timed phases (rates, CPU, times) when the runs are timed
    let timing = runs.iter().all(|r| r.raw["timed"].as_bool() == Some(true));
    let (runs, note) = prefer_uncontended(runs, timing, |r| f(r).is_some_and(|v| v.is_finite() && v > 0.0));
    let vals: Vec<(String, f64)> = runs.iter().filter_map(|r| f(r).filter(|v| v.is_finite() && *v > 0.0).map(|v| (r.name.clone(), v))).collect();
    if let Some((m, lo, hi)) = median(vals.iter().map(|x| x.1).collect()) {
        let names: Vec<&str> = vals.iter().map(|x| x.0.as_str()).collect();
        super::push(g, key, m, lo, hi, unit, format!("measured:inputs/calib/runs {} ({what}; median of {}{note})", names.join(","), vals.len()));
    }
}

/// A run's result.json as the fits read it.
fn to_run(v: &Value) -> Option<Run> {
    // a calibration run whose configuration cannot be read stops the generator (it was skipped with a message)
    let cfg: Config = serde_json::from_value(v["config"].clone()).unwrap_or_else(|e| panic!("{}: config: {e}", v["name"]));
    let mut m = v["measured"].clone();
    let timed = v["timed"].as_bool().unwrap_or(false);
    // runs from before the driver measured REPACK's copy exactly carry a sampled peak; not used
    if v["raw"]["repack"].get("size_after").is_none()
        && let Some(o) = m.as_object_mut() {
            o.remove("maint.repack_free_needed");
        }
    if !timed
        && let Some(o) = m.as_object_mut() {
            o.retain(|k, _| !is_timing_key(k));
        }
    let mut raw = v["raw"].clone();
    raw["timed"] = Value::Bool(timed);
    Some(Run { name: v["name"].as_str()?.to_string(), load: load_at_load_start(v), cfg, m, raw })
}

pub fn fit_all(g: &mut Gen, runs_v: &[Value], calib: &str) {
    let runs: Vec<Run> = runs_v.iter().filter_map(to_run).collect();
    let all: Vec<&Run> = runs.iter().collect();
    let timed: Vec<&Run> = runs.iter().filter(|r| r.raw["timed"].as_bool() == Some(true)).collect();
    let one_client: Vec<&Run> = runs.iter().filter(|r| r.cfg.run.as_ref().is_some_and(|c| c.clients <= 1)).collect();
    let mv = |r: &Run, k: &str| r.m.get(k).and_then(Value::as_f64);

    // ---------------- containers at idle (docker stats of the local selfhost stack, read only)
    {
            let s = std::fs::read_to_string(format!("{calib}/container-idle.json")).unwrap_or_else(|e| panic!("required calibration input {calib}/container-idle.json: {e}"));
            let v = chronicle_capacity_model::validation::parse_result(&s).unwrap_or_else(|e| panic!("container-idle.json: {e}"));
            for (field, key) in [("backend", "ram.container_idle.backend"), ("web", "ram.container_idle.web"), ("backup", "ram.container_idle.backup")] {
                if let Some(b) = num(&v, &[field, "bytes"]) {
                    let src = format!("measured:inputs/calib/container-idle.json docker stats --no-stream {} ({})", v[field]["container"].as_str().unwrap_or("?"), v["taken"].as_str().unwrap_or("?"));
                    // one idle sample: the upper end is an allowance, not a measured spread
                    super::push(g, key, b, b, b * 1.5, "bytes", format!("{src}; range: one sample, upper end +50% (assumed: allowance for activity, not measured)"));
                }
            }
        }

    direct(g, &all, "pg.empty_db_bytes", "bytes", "pg_database_size after CREATE EXTENSION pg_tde, pg_stat_statements, pgstattuple and the empty schema", |r| num(&r.raw, &["empty_db_bytes"]));
    direct(g, &all, "rows.lookup_bytes_per_row", "B/row", "app_components bytes / rows (synthetic package, activity and label strings)", |r| {
        Some(num(&r.raw, &["lookups", "bytes"])? / num(&r.raw, &["lookups", "rows"])?)
    });
    // full-page images by relation over the load's LSN range (pg_walinspect, in result.json raw.fpi_by_rel)
    let rel_fpi = |r: &Run, pick: &dyn Fn(&str, i64) -> bool| -> Option<(f64, f64)> {
        let rows = r.raw.get("fpi_by_rel")?.as_array()?;
        let mut blocks = 0.0;
        let mut bytes = 0.0;
        for x in rows {
            let (Some(rel), Some(fork)) = (x[0].as_str(), x[1].as_i64()) else { continue };
            if pick(rel, fork) {
                blocks += x[2].as_f64().unwrap_or(0.0);
                bytes += x[4].as_f64().unwrap_or(0.0);
            }
        }
        Some((blocks, bytes))
    };
    // ---------------- image ratios by relation class (pg_walinspect per relation, raw.fpi_by_rel), on the calibration
    // runs with forced checkpoints and at least 200 images of the class. Until 9 Dec these were pg_stat_wal's whole-load
    // ratio, which on the runs without checkpoints is the catalog pages of the load's start (zstd 0.11): index pages
    // image at 0.27-0.30 of a page under zstd, the record heaps at 0.16 (Neon, 90d6ef01: the per-checkpoint images)
    let is_index = |rel: &str| !rel.starts_with("pg_") && (rel.ends_with("_pkey") || rel.ends_with("_index") || rel.ends_with("_uuid") || rel == "uploads_device" || rel == "streams_participant");
    for comp in ["zstd", "lz4", "pglz"] {
        let rs: Vec<&Run> = all.iter().copied().filter(|r| format!("{:?}", r.cfg.postgres.wal_compression).to_lowercase() == comp).collect();
        let ratio = |r: &Run, pick: &dyn Fn(&str, i64) -> bool| rel_fpi(r, pick).and_then(|(n, b)| if n >= 200.0 { Some(b / (n * 8192.0)) } else { None });
        direct(g, &rs, &format!("wal.fpi_ratio.{comp}.index"), "image bytes / 8192", &format!(
            "pg_walinspect image bytes / (images x 8192) of the record, uploads and stream indexes (not the sensor table's, not the catalog's), wal_compression={comp}, runs with a forced CHECKPOINT"),
            |r| ratio(r, &|rel, fork| fork == 0 && is_index(rel) && !rel.starts_with("android_sensor_bursts")));
        direct(g, &rs, &format!("wal.fpi_ratio.{comp}.heap"), "image bytes / 8192", &format!(
            "pg_walinspect image bytes / (images x 8192) of the record, uploads and stream heaps (not the sensor table, interned apps or the catalog), wal_compression={comp}, runs with a forced CHECKPOINT"),
            |r| ratio(r, &|rel, fork| fork == 0 && !is_index(rel) && !rel.starts_with("pg_") && rel != "app_components" && !rel.starts_with("android_sensor_bursts")));
    }
    for comp in ["pglz", "lz4", "zstd"] {
        let rs: Vec<&Run> = all.iter().copied().filter(|r| format!("{:?}", r.cfg.postgres.wal_compression).to_lowercase() == comp).collect();
        direct(g, &rs, &format!("wal.fpi_lookup_page_bytes.{comp}"), "B/page", &format!(
            "pg_walinspect FPI bytes / images of app_components, wal_compression={comp}; synthetic labels ('com.example.appN'), which compress far better than real package names: real pages lie between this and 8 kB"),
            |r| rel_fpi(r, &|rel, fork| rel == "app_components" && fork == 0).and_then(|(n, b)| if n > 0.0 { Some(b / n) } else { None }));
    }
    // images of codec payload pages: the TOAST relations' (pg_toast.*) image bytes / (images x 8192), calibration runs
    // with a forced CHECKPOINT (C10-zstd, C10-lz4); pglz has no run, so it is assumed not to compress them
    let f = |r: &Run| rel_fpi(r, &|rel, fork| rel.starts_with("pg_toast.") && fork == 0).and_then(|(n, b)| if n >= 200.0 { Some(b / (n * 8192.0)) } else { None });
    // the lowest measured ratio (lz4 or zstd), the assumed pglz range's low end
    let measured_min = all.iter().copied().filter_map(f).fold(f64::INFINITY, f64::min);
    for comp in ["pglz", "lz4", "zstd"] {
        let rs: Vec<&Run> = all.iter().copied().filter(|r| format!("{:?}", r.cfg.postgres.wal_compression).to_lowercase() == comp).collect();
        if rs.iter().any(|r| f(r).is_some()) {
            direct(g, &rs, &format!("wal.fpi_ratio.{comp}.payload"), "image bytes / 8192",
                &format!("pg_walinspect image bytes / (images x 8192) of the sensor table's TOAST relation (pcodec payload), wal_compression={comp}, CHECKPOINT every 40 uploads"), f);
        } else {
            let lo = if measured_min.is_finite() { measured_min } else { 0.9 };
            super::push(g, &format!("wal.fpi_ratio.{comp}.payload"), 1.0, lo, 1.0, "image bytes / 8192",
                format!("assumed:wal_compression={comp} does not shrink a page of pcodec payload (no run used it; C10-lz4 and C10-zstd measured down to {lo:.3}, and pglz compresses less than either)"));
        }
    }
    let no_ckpt: Vec<&Run> = all.iter().copied().filter(|r| num(&r.raw, &["load", "wal", "fpi"]).is_some() && r.m.get("wal.checkpoints_per_day").and_then(Value::as_f64) == Some(0.0)).collect();
    direct(g, &no_ckpt, "wal.run_start_bytes", "bytes",
        "pg_walinspect FPI bytes of a load with no checkpoint, without app_components: catalog pages the DDL left without hint bits, pg_statistic from autoanalyze, free space maps, streams (a run artefact, no part of a study)",
        |r| rel_fpi(r, &|rel, _| rel != "app_components").map(|x| x.1));
    direct(g, &all, "ram.backend_idle_bytes", "bytes", "cgroup anon growth per idle connection after one query", |r| num(&r.raw, &["mem", "per_backend"]));
    // CSV formatting: a fixed part per reading (v5 sample id, stream, time) and one per value: CSV ns per reading
    // against the values per reading of the run's sensors (readings-weighted), least squares over the calibration runs
    let csv: Vec<(String, f64, f64)> = timed.iter().filter(|r| !contended(r)).filter_map(|r| {
        let ns = num(&r.raw, &["export_participant", "csv_s"])? / num(&r.raw, &["export_participant", "readings"])? * 1e9;
        let on: Vec<&chronicle_capacity_model::input::Sensor> = r.cfg.sensors.iter().filter(|s| s.on).collect();
        let w: f64 = on.iter().map(|s| if s.mode == chronicle_capacity_model::input::SensorMode::Schedule { s.hz * s.burst_s / s.every_s.max(s.burst_s) } else { s.readings_per_day / 86400.0 }).sum();
        let v: f64 = on.iter().map(|s| (if s.mode == chronicle_capacity_model::input::SensorMode::Schedule { s.hz * s.burst_s / s.every_s.max(s.burst_s) } else { s.readings_per_day / 86400.0 }) * s.values as f64).sum::<f64>() / w.max(1e-12);
        Some((r.name.clone(), v, ns))
    }).collect();
    if let Some(LineFit { a, b, a_range: (alo, ahi), b_range: (blo, bhi), residuals: (rmin, rmax) }) = line_fit(&csv.iter().map(|x| (x.1, x.2)).collect::<Vec<_>>()) {
        let names: Vec<&str> = csv.iter().map(|x| x.0.as_str()).collect();
        let src = format!("fit:inputs/calib/runs {} (capacity-probe export: CSV ns per reading = fixed + per value x values per reading ({:.2}-{:.2} values), least squares, relative residuals {:+.0}%..{:+.0}%; range from leaving one run out)",
            names.join(","), csv.iter().map(|x| x.1).fold(f64::MAX, f64::min), csv.iter().map(|x| x.1).fold(0.0, f64::max), 100.0 * rmin, 100.0 * rmax);
        super::push(g, "cpu.csv_ns_per_reading", a, alo, ahi, "ns/reading", src.clone());
        super::push(g, "cpu.csv_ns_per_value", b, blo, bhi, "ns/value", src);
    }
    let pgdump: Vec<&Run> = all.iter().copied().filter(|r| r.raw["backup"]["engine"].as_str().is_some_and(|e| e != "pgbackrest")).collect();
    let pgbr: Vec<&Run> = all.iter().copied().filter(|r| r.raw["backup"]["engine"].as_str() == Some("pgbackrest")).collect();
    let pgdump_t: Vec<&Run> = pgdump.iter().copied().filter(|r| r.raw["timed"].as_bool() == Some(true)).collect();
    let pgbr_t: Vec<&Run> = pgbr.iter().copied().filter(|r| r.raw["timed"].as_bool() == Some(true)).collect();
    direct(g, &pgdump_t, "maint.pg_dump_bytes_per_s", "B/s", "database bytes / pg_dump -Fc wall time", |r| Some(num(&r.raw, &["backup", "db_bytes"])? / mv(r, "maint.backup_time")?));
    direct(g, &pgdump_t, "cpu.pg_dump_s_per_byte", "core-s/B", "container CPU during pg_dump / database bytes", |r| Some(num(&r.raw, &["backup", "cpu_s"])? / num(&r.raw, &["backup", "db_bytes"])?));
    direct(g, &pgbr_t, "maint.pgbackrest_bytes_per_s", "B/s", "pgBackRest full: repository bytes / wall time", |r| Some(mv(r, "backup.full_copy")? / mv(r, "maint.backup_time")?));
    direct(g, &pgbr_t, "maint.pgbackrest_restore_bytes_per_s", "B/s", "pgBackRest restore into an empty volume: repository bytes / wall time (a file copy: PostgreSQL is not started on it, so no WAL replay, keyring or content check)", |r| Some(mv(r, "backup.full_copy")? / mv(r, "maint.restore_time")?));
    direct(g, &pgbr_t, "cpu.pgbackrest_s_per_byte", "core-s/B", "container CPU during pgBackRest full / repository bytes", |r| Some(num(&r.raw, &["backup", "cpu_s"])? / mv(r, "backup.full_copy")?));
    // the repository holds every file of the cluster uncompressed (compress-type=none; pg_tde pages do not compress
    // either): the study database plus a fixed part, the other databases, global and the manifest
    direct(g, &pgbr, "backup.pgbackrest_cluster_bytes", "B", "pgBackRest full repository bytes - pg_database_size", |r| Some(mv(r, "backup.full_copy")? - num(&r.raw, &["backup", "db_bytes"])?));
    // the checksums of both volumes take a fixed part (starting sha256sum, walking the files) plus a rate per byte; the
    // median of 2 x bytes / time over the C runs (75-330 MB volumes) carried the fixed part into the rate, 286 MB/s,
    // against 387 MB/s on the 1-2 GB V runs, so the large moves' checksums were predicted 35% slow (Sol, db279ed1,
    // once the move was replayed on its own bytes)
    let ck: Vec<(String, f64, f64)> = timed.iter().filter(|r| !contended(r))
        .filter_map(|r| Some((r.name.clone(), 2.0 * num(&r.raw, &["move", "bytes"])?, num(&r.raw, &["move", "checksum_s"])?)))
        .filter(|x| x.1 > 0.0 && x.2 > 0.0).collect();
    if let Some(LineFit { a, b, a_range: (alo, ahi), b_range: (blo, bhi), residuals: (rmin, rmax) }) = line_fit(&ck.iter().map(|x| (x.1, x.2)).collect::<Vec<_>>()) {
        let names: Vec<&str> = ck.iter().map(|x| x.0.as_str()).collect();
        let src = format!("fit:inputs/calib/runs {} (sha256sum of every file on both volumes: wall time = fixed + 2 x volume bytes / rate, least squares over {} runs of {:.0} to {:.0} MB checksummed, relative residuals {:+.0}%..{:+.0}%; range from leaving one run out)",
            names.join(","), ck.len(), ck.iter().fold(f64::INFINITY, |m, x| m.min(x.1)) / 1e6, ck.iter().fold(0.0f64, |m, x| m.max(x.1)) / 1e6, 100.0 * rmin, 100.0 * rmax);
        super::push(g, "maint.checksum_fixed_s", a, alo, ahi, "s", src.clone());
        // a rate is the reciprocal of the slope: the slope's low end is the rate's high end
        super::push(g, "maint.sha256_bytes_per_s", 1.0 / b, 1.0 / bhi, 1.0 / blo, "B/s", src);
    }
    // the fixed part only from runs whose driver polled for readiness (raw.move.ready_wait): before 8 Dec evening
    // wait_ready() slept 3 s after the start and 1 s between tries, and the du ran inside the downtime window
    let polled: Vec<&Run> = timed.iter().copied().filter(|r| r.raw["move"].get("ready_wait").is_some()).collect();
    direct(g, &polled, "maint.move_fixed_s", "s", "storage move: stop + container swap + start with readiness polled every 0.1 s, i.e. total - copy - checksums", |r| {
        Some(num(&r.raw, &["move", "total_s"])? - num(&r.raw, &["move", "copy_s"])? - num(&r.raw, &["move", "checksum_s"])?)
    });
    direct(g, &all, "maint.repack_wal_per_byte", "WAL B / copied B", "REPACK (CONCURRENTLY) of the largest partition after erasing one participant: WAL LSN delta / bytes of the new copy", |r| {
        Some(num(&r.raw, &["repack", "wal"])? / num(&r.raw, &["repack", "size_after"]).or_else(|| Some(num(&r.raw, &["repack", "bytes"])? * (1.0 - 1.0 / r.cfg.study.android_devices.max(1) as f64)))?)
    });
    // REPACK's wall time is a fixed part (about 50 ms: C6 and C7 repack 16 kB partitions) plus a rate per byte; a
    // ratio of time to bytes would carry the fixed part into the rate (the 16 kB runs give 3e-6 s/B, 500 times the
    // large ones)
    let rp: Vec<(String, f64, f64)> = timed.iter().filter(|r| !contended(r))
        .filter_map(|r| Some((r.name.clone(), num(&r.raw, &["repack", "bytes"])?, num(&r.raw, &["repack", "s"])?)))
        .filter(|x| x.1 > 0.0 && x.2 > 0.0).collect();
    if let Some(LineFit { a, b, a_range: (alo, ahi), b_range: (blo, bhi), residuals: (rmin, rmax) }) = line_fit(&rp.iter().map(|x| (x.1, x.2)).collect::<Vec<_>>()) {
        let names: Vec<&str> = rp.iter().map(|x| x.0.as_str()).collect();
        let src = format!("fit:inputs/calib/runs {} (REPACK (CONCURRENTLY) + REINDEX of its TOAST index: wall time = fixed + partition bytes x rate, least squares over {} runs of 16 kB to {:.0} MB, relative residuals {:+.0}%..{:+.0}%; range from leaving one run out)",
            names.join(","), rp.len(), rp.iter().fold(0.0f64, |m, x| m.max(x.1)) / 1e6, 100.0 * rmin, 100.0 * rmax);
        super::push(g, "maint.repack_fixed_s", a, alo, ahi, "s", src.clone());
        super::push(g, "maint.repack_s_per_byte", b, blo, bhi, "s/B", src);
    }

    // ---------------- through the model
    // pages one upload dirties for the first time after a checkpoint: from the runs with a CHECKPOINT every few
    // uploads, where uploads (not streams) bound the pages touched
    let forced: Vec<&Run> = all.iter().copied().filter(|r| r.cfg.run.as_ref().is_some_and(|c| c.forced_checkpoint_every > 0)).collect();
    // pages from before a checkpoint that the sensor heap's and TOAST's inserts reach: pg_walinspect images of those
    // relations over the model's simulated pages (its free-space search at 1), on the forced-checkpoint runs with
    // enough images to count (100 heap, 200 TOAST)
    {
        let one: Vec<(String, f64)> = vec![("wal.fsm_reuse.heap".into(), 1.0), ("wal.fsm_reuse.toast".into(), 1.0)];
        let mut ph = Vec::new();
        for (key, out, pick, min_n) in [
            ("wal.fsm_reuse.heap", "internal.fpi.sensor_heap", &(|rel: &str, fork: i64| rel.starts_with("android_sensor_bursts") && !rel.ends_with("_pkey") && fork == 0) as &dyn Fn(&str, i64) -> bool, 100.0),
            ("wal.fsm_reuse.toast", "internal.fpi.sensor_toast", &(|rel: &str, fork: i64| rel.starts_with("pg_toast.") && fork == 0) as &dyn Fn(&str, i64) -> bool, 200.0),
        ] {
            let mut pts: Vec<(String, f64)> = Vec::new();
            for r in &forced {
                let Some((n, b)) = rel_fpi(r, pick) else { continue };
                if n < min_n {
                    continue;
                }
                let o = eval(g, &r.cfg, &one, &mut ph);
                if let Some(sim) = o.get(out).filter(|v| **v > 0.0) {
                    pts.push((r.name.clone(), b / sim));
                }
            }
            if let Some((m, lo, hi)) = median(pts.iter().map(|p| p.1).collect()) {
                let names: Vec<String> = pts.iter().map(|p| format!("{} {:.2}", p.0, p.1)).collect();
                super::push(g, key, m, lo, hi, "measured / simulated", format!(
                    "measured:inputs/calib/runs {} (pg_walinspect image bytes of the sensor relation over the model's simulated pages from before each checkpoint; the simulation takes the best-fitting free space anywhere, PostgreSQL searches onward from the map's next slot)", names.join(", ")));
            } else {
                super::push(g, key, 1.0, 1.0, 1.0, "measured / simulated", "assumed:no calibration run imaged enough pages of this relation".into());
            }
        }
    }
    fit(g, &forced, &["wal.fpi_pages_per_upload"], &[("wal.fpi_total", "wal.fpi_total")], &["pages/upload"], "pg_stat_wal FPI bytes with a CHECKPOINT every 40 uploads");
    fit(g, &all, &["wal.record_overhead", "wal.per_upload_bytes"], &[("wal.records_total", "wal.records_total")], &["B/record", "B/upload"], "WAL LSN delta minus FPI bytes");
    // a sensor upload runs six statements (stream locks, duplicate probe, insert, stream_status, stream_days, uploads)
    // against a record upload's two: its own term on top of the per-upload one (C9 carries sensor uploads only)
    fit(g, &all, &["cpu.pg_s_per_upload", "cpu.pg_s_per_sensor_upload", "cpu.pg_s_per_row", "cpu.pg_s_per_byte", "cpu.pg_s_per_record", "cpu.pg_s_per_stream"], &[("cpu.insert_core_s_total", "cpu.insert_core_s_total")],
        &["core-s/upload", "core-s/sensor upload", "core-s/row", "core-s/B", "core-s/record row", "core-s/sensor stream in a request"], "PostgreSQL container cgroup CPU during the load");
    fit(g, &one_client, &["tput.svc_s_per_upload", "tput.svc_s_per_sensor_upload", "tput.svc_s_per_row", "tput.svc_s_per_byte", "tput.svc_s_per_record", "tput.svc_s_per_stream"], &[("tput.load_wall_s", "tput.load_wall_s")],
        &["s/upload", "s/sensor upload", "s/row", "s/B", "s/record row", "s/sensor stream in a request"], "load wall time, one session, the proposed write path from Python psycopg");
    // USL: X(n)/X(1) = n / (1 + sigma (n-1) + kappa n (n-1)) on runs that differ only in clients (name prefix C4)
    {
        let grp0: Vec<&Run> = all.iter().copied().filter(|r| r.name.starts_with("C4")).collect();
        let clients = |r: &Run| r.cfg.run.as_ref().map(|c| c.clients as f64).unwrap_or(1.0);
        // USL against the one-session run, on a set of runs
        let usl_base = |grp: &[&Run]| -> Option<(f64, f64, Vec<f64>)> {
            let w1 = grp.iter().find(|r| clients(r) <= 1.0).and_then(|r| mv(r, "tput.load_wall_s"))?;
            let rows: Vec<(Vec<f64>, f64)> = grp.iter().filter(|r| clients(r) > 1.0)
                .filter_map(|r| mv(r, "tput.load_wall_s").map(|wn| (vec![clients(r) - 1.0, clients(r) * (clients(r) - 1.0)], clients(r) * wn / w1 - 1.0)))
                .collect();
            if rows.is_empty() {
                return None;
            }
            let c = nnls(&rows, 2);
            let res = rows.iter().map(|(x, y)| x[0] * c[0] + x[1] * c[1] - y).collect();
            Some((c[0], c[1], res))
        };
        // the session-scaling runs with one process per session: calib/runs/C4-* and, when the first set was rerun
        // for contention, the set it replaced (calib/contended/C4-*-mp-contended). Each set is fitted against its
        // own one-session run; a set whose one-session run is uncontended wins, else the set that fits best.
        let process_based = |r: &Run| r.raw["load_sessions"]["mode"].as_str() == Some("process per session");
        let extra: Vec<Run> = std::fs::read_dir(format!("{calib}/contended")).map(|d| d.map(|e| e.unwrap_or_else(|err| panic!("{calib}/contended: {err}")))
            .filter(|e| { let n = e.file_name().to_string_lossy().to_string(); n.starts_with("C4") && n.ends_with("-mp-contended") })
            .map(|e| std::fs::read_to_string(e.path().join("result.json")).unwrap_or_else(|err| panic!("{}/result.json: {err}", e.path().display())))
            .map(|s| chronicle_capacity_model::validation::parse_result(&s).unwrap_or_else(|err| panic!("contended C4 result.json: {err}")))
            .filter_map(|v| to_run(&v)).collect()).unwrap_or_else(|e| panic!("required calibration inputs {calib}/contended: {e}"));
        let set_a: Vec<&Run> = grp0.iter().copied().filter(|r| process_based(r)).collect();
        let set_b: Vec<&Run> = extra.iter().filter(|r| process_based(r)).collect();
        let mut fits: Vec<(f64, f64, Vec<f64>, String, bool)> = Vec::new();
        for (label, set) in [("calib/runs", &set_a), ("calib/contended (first process-based set)", &set_b)] {
            if let Some((s_, k_, res)) = usl_base(set) {
                let base_unc = set.iter().any(|r| clients(r) <= 1.0 && !contended(r));
                let loads: Vec<String> = set.iter().map(|r| format!("{} {:.0}", r.name, r.load.unwrap_or(0.0))).collect();
                fits.push((s_, k_, res, format!("{label}: {} (load {})", set.iter().map(|r| r.name.as_str()).collect::<Vec<_>>().join(","), loads.join(", ")), base_unc));
            }
        }
        let worst = |res: &[f64]| res.iter().fold(0.0f64, |a, r| a.max(r.abs()));
        let chosen: Option<(f64, f64, String)> = fits.iter()
            .min_by(|a, b| (!a.4, worst(&a.2)).partial_cmp(&(!b.4, worst(&b.2))).unwrap())
            .map(|best| {
                let others: Vec<String> = fits.iter().filter(|f| f.3 != best.3).map(|f| format!("{}: sigma {:.3}, kappa {:.4}, worst residual {:.2}", f.3, f.0, f.1, worst(&f.2))).collect();
                (best.0, best.1, format!("one process per session; fitted on {}, residuals {:.3?}{}{}", best.3, best.2,
                    if best.4 { "" } else { "; every set's one-session run was contended, so this is the set that fits best" },
                    if others.is_empty() { String::new() } else { format!("; other set {}", others.join("; ")) }))
            });
        let all_fit = fits.iter().map(|f| (f.0, f.1)).fold(None, |acc: Option<(f64, f64, f64, f64)>, (s_, k_)| Some(match acc {
            None => (s_, s_, k_, k_),
            Some((a, b, c, d)) => (a.min(s_), b.max(s_), c.min(k_), d.max(k_)),
        }));
        if let Some((sig, kap, how)) = chosen {
            let join = |set: &[&Run]| set.iter().map(|r| r.name.as_str()).collect::<Vec<_>>().join(",");
            let names = if set_b.is_empty() { format!("runs {}", join(&set_a)) } else { format!("runs {} and contended {} (each -mp-contended)", join(&set_a), join(&set_b)) };
            let src = format!("fit:inputs/calib/{} (load wall time at 1..8 sessions, each session a process on its own devices; {how}; cross-check: bench RESULTS.md 'Item 14 breakdown' distinct-8-procs 10.1 ms against same-1-procs 7.8 ms per upload, 6.2x one session at 8, sigma 0.04 with kappa 0)", names);
            eprintln!("fit usl: sigma {sig} kappa {kap} ({how})");
            // the range spans every process-based set's fit (the spread contention leaves in the scaling), no padding
            let (slo, shi, klo, khi) = all_fit.unwrap_or((sig, sig, kap, kap));
            let src = format!("{src}; range: the span of the process-based sets' fits");
            super::push(g, "tput.usl_sigma", sig, slo.min(sig), shi.max(sig), "", src.clone());
            super::push(g, "tput.usl_kappa", kap, klo.min(kap), khi.max(kap), "", src);
        }
    }
    fit(g, &all, &["lat.query_s", "lat.read_s_per_row", "lat.read_s_per_byte"],
        &[("lat.download_week_stream", "lat.download_week_stream"), ("lat.download_week_all", "lat.download_week_all"), ("lat.export_participant", "lat.export_participant")],
        &["s/query", "s/row", "s/B"], "capacity-probe export wall time (Rust postgres client, binary bytea)");
    fit(g, &all, &["lat.csv_bytes_per_reading", "lat.csv_bytes_per_value"], &[("lat.export_study_bytes", "lat.export_study_bytes")], &["B/reading", "B/value"], "capacity-probe CSV bytes (sample id, stream, time per reading; each value)");
    fit(g, &all, &["lat.dash_s", "lat.dash_s_per_stream", "lat.daycount_s_per_row"], &[("lat.dashboard", "lat.dashboard")], &["s", "s/stream", "s/row"], "two dashboard queries, median of 5");
    fit(g, &all, &["maint.vacuum_fixed_s", "maint.vacuum_s_per_heap_page", "maint.vacuum_s_per_index_page"], &[("maint.vacuum_after_erasure", "maint.vacuum_after_erasure")], &["s/VACUUM", "s/page", "s/page"], "VACUUM after deleting one participant");
    fit(g, &pgdump, &["dump.per_row_bytes", "dump.payload_factor", "dump.lookup_bytes_per_row"], &[("backup.full_copy", "backup.full_copy")], &["B/row", "dump B/payload B", "B/row"], "pg_dump -Fc file bytes");
    fit(g, &all, &["ram.shm_base", "ram.shm_per_connection"], &[("ram.pg.shm_touched", "ram.pg.shm_touched")], &["bytes", "bytes/connection"], "cgroup shmem after load and idle connections");
    fit(g, &all, &["ram.backend_active_bytes"], &[("ram.pg.typical", "ram.pg.typical")], &["bytes"], "cgroup anon + shmem peak during concurrent whole-table exports");
}

fn restore_rate(run: &Value) -> Option<f64> {
    let raw = &run["raw"];
    let check = &raw["restore_check"];
    let stored = check["relations_checked"].as_u64()?;
    let toast = check["toast_relations_checked"].as_u64()?;
    if run["timed"].as_bool() != Some(true)
        || !matches!(raw["backup"]["engine"].as_str(), Some("pgdump_full" | "pgdump_partitioned" | "pgdump_restic"))
        || check["exit"].as_i64() != Some(0)
        || check["verified"].as_bool() != Some(true)
        || check["inventory_matches"].as_bool() != Some(true)
        || check["tables"].as_u64()? == 0
        || stored == 0
        || toast == 0
        || toast > stored
        || check["expected_relations"].as_u64()? < stored
        || check["expected_stored_relations"].as_u64() != Some(stored)
        || check["expected_toast_relations"].as_u64() != Some(toast)
        || ["missing_relations", "unexpected_relations", "changed_relations", "fingerprints_differ", "plain_relations"]
            .iter()
            .any(|field| !check[field].as_array().is_some_and(Vec::is_empty))
    {
        return None;
    }
    let bytes = raw["backup"]["db_bytes"].as_u64().filter(|&n| n > 0)?;
    let rate = run["measured"]["maint.restore_time"].as_f64()? / bytes as f64;
    (rate.is_finite() && rate > 0.0).then_some(rate)
}

pub(super) fn fit_restore(g: &mut Gen, runs: &[Value], restores: &[Value], restore_dir: &str) -> Result<(), String> {
    let mut vals = Vec::new();
    for (dir, candidates) in [("runs", runs), ("restore-verified", restores)] {
        vals.extend(candidates.iter().filter_map(|run| {
            Some((format!("{dir}/{}", run["name"].as_str()?), restore_rate(run)?))
        }));
    }
    let (m, lo, hi) = median(vals.iter().map(|x| x.1).collect()).ok_or_else(|| {
        format!("{restore_dir}: no eligible logical restore timings; capture a successful timed pg_restore with matching relation inventories, verified fingerprints and encryption, and positive database bytes")
    })?;
    let names: Vec<&str> = vals.iter().map(|x| x.0.as_str()).collect();
    super::push(g, "maint.pg_restore_s_per_byte", m, lo, hi, "s/B", format!(
        "measured:inputs/calib {} (median of {} ratios of local pg_restore wall time to database bytes. Source and target relation inventories and content fingerprints match. Every stored relation, including TOAST, was explicitly confirmed encrypted.)",
        names.join(","), vals.len()));
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::{Gen, fit_restore, nnls, restore_rate};
    use serde_json::{Value, json};

    fn restore_fixture() -> Value {
        json!({
            "name": "C-test",
            "timed": true,
            "measured": {"maint.restore_time": 2.0},
            "raw": {
                "backup": {"engine": "pgdump_full", "db_bytes": 100},
                "restore_check": {
                    "exit": 0, "verified": true, "inventory_matches": true,
                    "tables": 2, "relations_checked": 6, "expected_relations": 8, "expected_stored_relations": 6,
                    "toast_relations_checked": 2, "expected_toast_relations": 2,
                    "missing_relations": [], "unexpected_relations": [], "changed_relations": [],
                    "fingerprints_differ": [], "plain_relations": [],
                }
            }
        })
    }

    #[test]
    fn restore_rate_requires_complete_successful_measurement() {
        assert_eq!(restore_rate(&restore_fixture()), Some(0.02));
        for (field, value) in [
            ("exit", json!(1)),
            ("verified", json!(false)),
            ("inventory_matches", json!(null)),
            ("tables", json!(0)),
            ("relations_checked", json!(0)),
            ("expected_relations", json!(5)),
            ("expected_stored_relations", json!(7)),
            ("toast_relations_checked", json!(0)),
            ("expected_toast_relations", json!(3)),
            ("missing_relations", json!(["missing index"])),
            ("unexpected_relations", json!(["unexpected index"])),
            ("changed_relations", json!(["index moved to another table"])),
            ("fingerprints_differ", json!(["different table"])),
            ("plain_relations", json!(["unknown encryption"])),
        ] {
            let mut run = restore_fixture();
            run["raw"]["restore_check"][field] = value;
            assert_eq!(restore_rate(&run), None, "{field}");
        }
        let mut run = restore_fixture();
        run["timed"] = json!(false);
        assert_eq!(restore_rate(&run), None);
        let mut run = restore_fixture();
        run["raw"]["backup"]["db_bytes"] = json!(0);
        assert_eq!(restore_rate(&run), None);
        let mut run = restore_fixture();
        run["measured"]["maint.restore_time"] = json!(0.0);
        assert_eq!(restore_rate(&run), None);
    }

    #[test]
    fn restore_fit_requires_at_least_one_eligible_fixture() {
        let mut failed = restore_fixture();
        failed["raw"]["restore_check"] = json!({"exit": 1, "verified": false});
        let mut historical = restore_fixture();
        historical["raw"]["restore_check"] = json!({
            "exit": 0, "verified": true, "tables": 14, "relations_checked": 46,
            "toast_relations_checked": 10, "fingerprints_differ": [], "plain_relations": [],
        });
        let mut coefficients = Gen { out: vec![], results_md: String::new() };
        let runs = &[failed];
        for restores in [&[][..], std::slice::from_ref(&historical)] {
            let err = fit_restore(&mut coefficients, runs, restores, "calib/restore-verified").unwrap_err();
            assert!(err.contains("no eligible logical restore timings"), "{err}");
            assert!(coefficients.out.is_empty());
        }
        fit_restore(&mut coefficients, runs, &[historical, restore_fixture()], "calib/restore-verified").unwrap();
        assert_eq!(coefficients.out.len(), 1);
        assert_eq!(coefficients.out[0].value, 0.02);
        assert!(coefficients.out[0].source.contains("restore-verified/C-test"));
    }

    fn sse(rows: &[(Vec<f64>, f64)], x: &[f64]) -> f64 {
        rows.iter().map(|(a, y)| (y - a.iter().zip(x).map(|(p, q)| p * q).sum::<f64>()).powi(2)).sum()
    }

    #[test]
    fn nnls_reaches_the_constrained_optimum() {
        // Sol's counterexample: dropping the most negative coefficient for good stopped at squared error 3.33; the
        // optimum is (11/7, 0, 4/7) at 18/7 = 2.571
        let rows = vec![(vec![1.0, 4.0, 0.0], 2.0), (vec![1.0, 1.0, 2.0], 4.0), (vec![2.0, 4.0, 3.0], 4.0)];
        let x = nnls(&rows, 3);
        let want = [11.0 / 7.0, 0.0, 4.0 / 7.0];
        for (a, b) in x.iter().zip(want) {
            assert!((a - b).abs() < 1e-9, "{x:?}");
        }
        assert!((sse(&rows, &x) - 18.0 / 7.0).abs() < 1e-9);
    }

    #[test]
    fn nnls_tolerance_follows_each_column() {
        // Sol's mixed-scale case: A = [[1e12, 0], [0, 1]], y = [1, 1] has the zero-residual solution (1e-12, 1); a
        // shared tolerance of 200 had held x2 at 0
        let rows = vec![(vec![1e12, 0.0], 1.0), (vec![0.0, 1.0], 1.0)];
        let x = nnls(&rows, 2);
        assert!((x[0] - 1e-12).abs() < 1e-21 && (x[1] - 1.0).abs() < 1e-9, "{x:?}");
        assert!(sse(&rows, &x) < 1e-18);
    }

    #[test]
    fn nnls_matches_least_squares_when_unconstrained() {
        let rows = vec![(vec![1.0, 0.0], 1.0), (vec![0.0, 1.0], 2.0), (vec![1.0, 1.0], 3.0)];
        let x = nnls(&rows, 2);
        assert!((x[0] - 1.0).abs() < 1e-9 && (x[1] - 2.0).abs() < 1e-9, "{x:?}");
        // every coefficient wants to be negative: all held at 0
        let neg = vec![(vec![1.0, 0.0], -1.0), (vec![0.0, 1.0], -2.0)];
        assert_eq!(nnls(&neg, 2), vec![0.0, 0.0]);
    }
}

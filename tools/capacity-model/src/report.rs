//! Report: every output is a number with a range and provenance tags, grouped by section.

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Unit {
    Bytes,
    BytesPerDay,
    Count,
    PerSecond,
    Seconds,
    Cores,
    CoreSeconds,
    Ratio,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Out {
    pub key: String,
    pub section: String,
    pub label: String,
    pub unit: Unit,
    pub value: f64,
    pub lo: f64,
    pub hi: f64,
    /// Provenance tags of the coefficients and rules this output used.
    pub prov: Vec<String>,
    /// Validation status from data/validation.toml: "within N% over K runs", or "not validated: reason".
    pub validation: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Check {
    pub level: String, // ok, warn, fail
    pub text: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Report {
    pub title: String,
    pub coefficients_generated: String,
    pub outputs: Vec<Out>,
    pub checks: Vec<Check>,
    pub recommended: Vec<(String, String, String)>,
}

pub fn fmt_bytes(x: f64) -> String {
    let a = x.abs();
    if a >= 1e12 {
        format!("{:.2} TB", x / 1e12)
    } else if a >= 1e9 {
        format!("{:.1} GB", x / 1e9)
    } else if a >= 1e6 {
        format!("{:.1} MB", x / 1e6)
    } else if a >= 1e3 {
        format!("{:.1} kB", x / 1e3)
    } else if a >= 100.0 || a == 0.0 {
        format!("{x:.0} B")
    } else {
        // per-reading and per-row sizes (7.87 B/reading) need their decimals
        format!("{x:.2} B")
    }
}

pub fn fmt_secs(x: f64) -> String {
    if x >= 86400.0 {
        format!("{:.1} d", x / 86400.0)
    } else if x >= 3600.0 {
        format!("{:.1} h", x / 3600.0)
    } else if x >= 60.0 {
        format!("{:.1} min", x / 60.0)
    } else if x >= 1.0 {
        format!("{x:.2} s")
    } else {
        format!("{:.1} ms", x * 1000.0)
    }
}

fn fmt_num(x: f64) -> String {
    let a = x.abs();
    if a >= 1e9 {
        format!("{:.2} bn", x / 1e9)
    } else if a >= 1e6 {
        format!("{:.2} M", x / 1e6)
    } else if a >= 1e4 {
        format!("{:.1} k", x / 1e3)
    } else if a >= 100.0 {
        format!("{x:.0}")
    } else {
        format!("{x:.2}")
    }
}

pub fn fmt_value(u: Unit, x: f64) -> String {
    match u {
        Unit::Bytes => fmt_bytes(x),
        Unit::BytesPerDay => format!("{}/day", fmt_bytes(x)),
        Unit::Count => fmt_num(x),
        Unit::PerSecond => format!("{}/s", fmt_num(x)),
        Unit::Seconds => fmt_secs(x),
        Unit::Cores => format!("{x:.2} cores"),
        Unit::CoreSeconds => format!("{} core-s", fmt_num(x)),
        Unit::Ratio => format!("{x:.2}"),
    }
}

impl Report {
    pub fn get(&self, key: &str) -> Option<&Out> {
        self.outputs.iter().find(|o| o.key == key)
    }

    pub fn to_text(&self) -> String {
        let mut s = String::new();
        s.push_str(&format!("{}\n", self.title));
        s.push_str(&format!("coefficients: {}\n", self.coefficients_generated));
        s.push_str(RANGE_NOTE);
        s.push_str("\n\n");
        s.push_str("Status\n");
        for c in &self.checks {
            s.push_str(&format!("  [{}] {}\n", c.level, c.text));
        }
        let mut section = String::new();
        // internal.* are diagnostics for validation (the parts of the full-page images, the peak share of cores)
        for o in self.outputs.iter().filter(|o| !o.key.starts_with("internal.")) {
            if o.section != section {
                section = o.section.clone();
                s.push_str(&format!("\n{section}\n"));
            }
            let range = if (o.hi - o.lo).abs() > 1e-12 * o.value.abs().max(1.0) {
                format!(" ({} to {})", fmt_value(o.unit, o.lo), fmt_value(o.unit, o.hi))
            } else {
                String::new()
            };
            s.push_str(&format!("  {:<58} {:>16}{}\n", o.label, fmt_value(o.unit, o.value), range));
            s.push_str(&format!("      {} | {}\n", o.prov.join("; "), o.validation));
        }
        if !self.recommended.is_empty() {
            s.push_str("\nPGTune's settings for this host (source: le0pard/pgtune@1492b4bd), beside the configured ones\n");
            for (k, cur, rec) in &self.recommended {
                s.push_str(&format!("  {k:<32} configured {cur:>10}   PGTune {rec:>10}\n"));
            }
        }
        s.push_str("\nSettings no estimate depends on (held as in the calibration runs)\n");
        for (k, why) in crate::input::SERVER_ONLY {
            s.push_str(&format!("  {k}: {why}\n"));
        }
        s
    }
}

/// What the ranges are, printed with every report and on the page.
pub const RANGE_NOTE: &str = "Ranges in parentheses are coefficient spread, not an error bound: the output recomputed \
with every coefficient at the low end of its measured or assumed range (the high end for rates per second and leaf \
fills, which divide), then at the opposite ends. Agreement with measured runs is the separate validation status \
under each output.";

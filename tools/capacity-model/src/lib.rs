//! Chronicle capacity and performance model: one `evaluate` from a typed configuration (input.rs) to disk, RAM, CPU,
//! throughput, latency and upkeep figures with ranges and provenance (model.rs), on coefficients generated from the
//! benchmark and calibration runs (data/coefficients.toml). VALIDATION.md compares it with measured runs.

pub mod backup_calendar;
pub mod btree_sim;
pub mod coeff;
pub mod grid;
pub mod input;
pub mod memo;
pub mod model;
pub mod pglayout;
pub mod pgtune;
pub mod queue;
pub mod report;
pub mod validation;

pub use coeff::Coefficients;
pub use input::Config;
pub use model::evaluate;

/// Evaluate a TOML configuration with the built-in coefficients and return the report as JSON.
pub fn report_json(toml_text: &str) -> Result<String, String> {
    let cfg = Config::from_toml(toml_text)?;
    let r = evaluate(&cfg, &Coefficients::builtin());
    serde_json::to_string(&r).map_err(|e| e.to_string())
}

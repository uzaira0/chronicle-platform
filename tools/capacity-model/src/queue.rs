//! MEASURE-QUEUE.md items mapped to the model (data/measure-queue.toml): which inputs, coefficients and outputs each
//! measurement settles, or why it settles none.

use serde::Deserialize;

pub const BUILTIN: &str = include_str!("../data/measure-queue.toml");

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Item {
    pub n: u32,
    #[serde(default)]
    pub inputs: Vec<String>,
    #[serde(default)]
    pub coef: Vec<String>,
    #[serde(default)]
    pub outputs: Vec<String>,
    #[serde(default)]
    pub none: String,
    #[serde(default)]
    pub note: String,
}

#[derive(Deserialize)]
struct File {
    item: Vec<Item>,
}

pub fn items() -> Vec<Item> {
    toml::from_str::<File>(BUILTIN).expect("data/measure-queue.toml parses").item
}

/// Items that settle a coefficient key (exact, or a listed prefix ending in '.').
pub fn for_coefficient(key: &str) -> Vec<String> {
    items()
        .into_iter()
        .filter(|i| i.coef.iter().any(|c| c == key || (c.ends_with('.') && key.starts_with(c.as_str()))))
        .map(|i| format!("MQ{}", i.n))
        .collect()
}

/// The map as a Markdown table.
pub fn markdown() -> String {
    let mut s = String::from("| MEASURE-QUEUE item | Inputs it settles | Coefficients it settles | Outputs it checks | Note |\n|---:|---|---|---|---|\n");
    let code = |v: &[String]| v.iter().map(|x| format!("`{x}`")).collect::<Vec<_>>().join(", ");
    for i in items() {
        let note = if i.none.is_empty() { i.note.clone() } else { format!("none: {}", i.none) };
        s.push_str(&format!("| {} | {} | {} | {} | {} |\n", i.n, code(&i.inputs), code(&i.coef), code(&i.outputs), note));
    }
    s
}

#[cfg(test)]
mod tests {
    #[test]
    fn all_77_items_mapped_once() {
        let it = super::items();
        let mut n: Vec<u32> = it.iter().map(|i| i.n).collect();
        n.sort();
        assert_eq!(n, (1..=77).collect::<Vec<_>>());
        for i in &it {
            assert!(!i.none.is_empty() || !(i.inputs.is_empty() && i.coef.is_empty() && i.outputs.is_empty()), "item {} maps to nothing and gives no reason", i.n);
        }
    }
}

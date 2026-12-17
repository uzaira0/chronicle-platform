//! Results of the model's deterministic simulations, kept per distinct input. `evaluate` runs the model three times
//! (the value and the two ends of the coefficient ranges) and the simulations' inputs are mostly the same in all
//! three, and a study varied along one setting repeats them again; the profile of `predict` on the default study had
//! the B-tree split simulation, the free-space simulation and the payload split at about 80% of its time. A key is
//! every input of the simulation, floats by their bits, so a hit returns exactly what the simulation would.

use std::cell::RefCell;
use std::collections::HashMap;

/// Entries kept before the table is emptied (a long sweep of studies keeps memory bounded).
const MAX_ENTRIES: usize = 4096;

thread_local! {
    static TABLE: RefCell<HashMap<Key, f64>> = RefCell::new(HashMap::new());
}

/// A simulation's identity and its inputs.
#[derive(Clone, PartialEq, Eq, Hash)]
pub struct Key(u8, Vec<u64>);

/// Builds a key from a simulation's inputs.
pub struct KeyBuilder(u8, Vec<u64>);

impl KeyBuilder {
    pub fn new(kind: u8) -> Self {
        KeyBuilder(kind, Vec::new())
    }
    pub fn u(mut self, x: u64) -> Self {
        self.1.push(x);
        self
    }
    pub fn f(mut self, x: f64) -> Self {
        self.1.push(x.to_bits());
        self
    }
    pub fn b(self, x: bool) -> Self {
        self.u(x as u64)
    }
    /// A slice with its length first, so two slices in one key cannot run together.
    pub fn fs(mut self, xs: &[f64]) -> Self {
        self.1.push(xs.len() as u64);
        self.1.extend(xs.iter().map(|x| x.to_bits()));
        self
    }
    pub fn us(mut self, xs: &[usize]) -> Self {
        self.1.push(xs.len() as u64);
        self.1.extend(xs.iter().map(|x| *x as u64));
        self
    }
    pub fn key(self) -> Key {
        Key(self.0, self.1)
    }
}

/// The value kept for `key`, else `f()` kept and returned.
pub fn get_or(key: Key, f: impl FnOnce() -> f64) -> f64 {
    if let Some(v) = TABLE.with(|t| t.borrow().get(&key).copied()) {
        return v;
    }
    let v = f();
    TABLE.with(|t| {
        let mut t = t.borrow_mut();
        if t.len() >= MAX_ENTRIES {
            t.clear();
        }
        t.insert(key, v);
    });
    v
}

/// Kinds of simulation, the first part of every key.
pub mod kind {
    pub const SIM_GROUPED: u8 = 1;
    pub const GROUPED_LEAVES: u8 = 2;
    pub const PAGES_TOUCHED: u8 = 3;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_kept_value_is_returned_without_rerunning() {
        let k = || KeyBuilder::new(250).f(1.5).fs(&[1.0, 2.0]).key();
        let mut runs = 0;
        let a = get_or(k(), || {
            runs += 1;
            7.0
        });
        let b = get_or(k(), || {
            runs += 1;
            8.0
        });
        assert_eq!((a, b, runs), (7.0, 7.0, 1));
        // a slice boundary is part of the key
        assert!(KeyBuilder::new(250).fs(&[1.0]).fs(&[2.0]).key() != KeyBuilder::new(250).fs(&[1.0, 2.0]).fs(&[]).key());
    }
}

//! Leaf pages of a grouped (stream, time) B-tree index, by simulating nbtree's leaf split choice
//! (PostgreSQL src/backend/access/nbtree/nbtsplitloc.c, `_bt_findsplitloc`) on the insert order of the write path.
//!
//! Every stream appends at the end of its own key range, so an insert goes to the leaf that holds its stream's last
//! item. Items are equisized (fixed-width keys), so a page is a sequence of runs `(stream, items)` and a split is a
//! position in it. The split choice, for a page that holds `cap` items plus the new one:
//!
//! - rightmost page (the last stream's tail): leave the left page at the leaf fillfactor (90%);
//! - item with its line pointer at most 28 B (`pglayout::SPLIT_AFTER_NEW_MAX`), `_bt_afternewitemoff`:
//!   - new item last on the page and of the same stream as the item before it: leaf fillfactor split;
//!   - new item inside the page, the item before it of the same stream and on the same or the next heap page
//!     (`_bt_adjacenthtid`: same page, or the next page with the new row first on it; for a predecessor `g` rows back
//!     with `n` rows per heap page, probability (n - g + 1) / n, clamped to 0..1): split just after the new
//!     item, or at the leaf fillfactor when that point lies beyond it;
//! - otherwise 50:50.
//!
//! Except for the exact split after the new item, the split point is then the one nearest the space-optimal point
//! among those within 5% of the page's data of it (`_bt_defaultinterval`, LEAF_SPLIT_DISTANCE 0.05) that falls
//! between two streams, whose high key needs only the first attribute (suffix truncation's lowest penalty,
//! `_bt_bestsplitloc`); without one, the space-optimal point.
//!
//! Pages are not kept in key order: an insert only needs its stream's tail page, and a split only moves runs to a
//! new page. A large index is simulated on a sample of streams and rows and scaled (`grouped_leaves`).

/// One leaf: runs of (stream, items) in key order.
#[derive(Clone, Debug, Default)]
struct Page {
    runs: Vec<(u32, u32)>,
    items: u32,
}

/// The insert order of one partition's rows.
#[derive(Clone, Copy, Debug)]
pub struct Pattern {
    /// Devices taking turns, one request each per round.
    pub devices: u32,
    /// Streams per device (sensors, or 1 for a record family).
    pub per_device: u32,
    /// Rows per stream in the partition.
    pub rows: u32,
    /// Rows of one stream per request.
    pub per_request: u32,
    /// Request rows sorted by stream (true) or the device's streams interleaved in time order (false).
    pub by_stream: bool,
    /// Devices upload at their own phase in the interval, so each one's first request is partial (the run driver
    /// and WorkManager); false: every request full from the start (diag/btree_fill.py).
    pub phased: bool,
}

/// Leaf pages after loading `pat`, `cap` items per leaf, `narrow` when the item is at most 28 B with its line pointer.
pub fn simulate(pat: Pattern, cap: u32, narrow: bool, heap_rows_per_page: f64, fillfactor: f64) -> f64 {
    simulate_sampled(pat, cap, narrow, heap_rows_per_page, fillfactor, 1.0, &[])
}

/// The uniform pattern as a one-request cycle, every stream capped at `pat.rows`.
fn simulate_sampled(pat: Pattern, cap: u32, narrow: bool, heap_rows_per_page: f64, fillfactor: f64, heap_scale: f64, first_share: &[f64]) -> f64 {
    let cycle = vec![vec![pat.per_request as f64; pat.per_device as usize]];
    let rounds = pat.rows.div_ceil(pat.per_request.max(1)) + 1;
    let sim = Sim { devices: pat.devices, cycle: &cycle, by_stream: pat.by_stream, phased: pat.phased, cap, narrow, heap_rows_per_page, fillfactor, heap_scale, first_share, data_rounds: u32::MAX, late_share: 0.0, late_max_rounds: 0.0, late_group: 1 };
    sim.run(0, rounds, Some(pat.rows)).0
}

/// The write path as a request cycle: `cycle[i][k]` rows of a device's stream k in its i-th request of the cycle
/// (one day of upload intervals; a fraction carries over to the next request), every device the same cycle.
#[derive(Clone, Copy)]
pub struct Sim<'a> {
    pub devices: u32,
    pub cycle: &'a [Vec<f64>],
    pub by_stream: bool,
    pub phased: bool,
    pub cap: u32,
    pub narrow: bool,
    pub heap_rows_per_page: f64,
    pub fillfactor: f64,
    /// all devices / simulated devices: stretches the heap distance between a stream's rows in different requests
    /// to what the other devices' requests in between would make it
    pub heap_scale: f64,
    /// each device's first request as a share of a full one (a run's measured phases); empty: spread evenly
    pub first_share: &'a [f64],
    /// rounds that hold data (a run's end): the round after them carries only what the last one left, later
    /// rounds nothing; u32::MAX in service
    pub data_rounds: u32,
    /// share of rows that arrive late, 1..`late_max_rounds` requests after their own: they go into the stream's
    /// key range that many requests' rows back from its tail
    pub late_share: f64,
    pub late_max_rounds: f64,
    /// rows that arrive late together (a burst's readings in a row-per-reading layout; 1 for burst rows)
    pub late_group: u32,
}

impl Sim<'_> {
    /// (leaf pages, rows inserted) after requests `r0..r1` of every device (round 0 is the first request after the
    /// data starts; devices take turns), each stream capped at `max_rows`.
    pub fn run(&self, r0: u32, r1: u32, max_rows: Option<u32>) -> (f64, f64) {
        let per_device = self.cycle.first().map_or(0, Vec::len) as u32;
        let streams = (self.devices * per_device) as usize;
        if streams == 0 || r1 <= r0 || self.cycle.is_empty() {
            return (0.0, 0.0);
        }
        let mut tree = Tree::new(streams, self.cap, self.narrow, self.fillfactor);
        let mut written = vec![0u32; streams];
        let mut last_t = vec![u64::MAX; streams];
        let mut acc = vec![0.0f64; streams];
        // rows of a stream per request, for how far back a late row lands
        let len = self.cycle.len();
        let per_round: Vec<f64> = (0..per_device as usize).map(|k| self.cycle.iter().map(|r| r[k]).sum::<f64>() / len as f64).collect();
        let group = self.late_group.max(1);
        let mut late_left = vec![0u32; streams];
        let mut late_back = vec![0.0f64; streams];
        let mut late_seed: u64 = 0xD1B5_4A32_D192_ED03;
        let mut late_draw = move || {
            late_seed ^= late_seed << 13;
            late_seed ^= late_seed >> 7;
            late_seed ^= late_seed << 17;
            (late_seed >> 11) as f64 / (1u64 << 53) as f64
        };
        let mut t: u64 = 0;
        let n_heap = self.heap_rows_per_page.max(1.0);
        // deterministic draw for heap adjacency
        let mut seed: u64 = 0x9E37_79B9_7F4A_7C15;
        let mut draw = || {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            (seed >> 11) as f64 / (1u64 << 53) as f64
        };
        let limit = max_rows.unwrap_or(u32::MAX);
        let mut counts = vec![0u32; per_device as usize];
        let mut order: Vec<u32> = Vec::new();
        // each device uploads at its own phase in the interval (WorkManager), so its first request carries the rows
        // collected since the start up to that phase, and the devices take their turns in phase order, which is
        // unrelated to their streams' key order: the run's measured phases, else phases spread evenly over a fixed
        // shuffle of the devices. Unphased (diag/btree_fill.py): key order, no partial first request.
        let mut share: Vec<f64> = (0..self.devices).map(|d| (d as f64 + 0.5) / self.devices as f64).collect();
        if self.phased {
            if self.first_share.is_empty() {
                let mut rank: Vec<u32> = (0..self.devices).collect();
                let mut x: u64 = 0x2545_F491_4F6C_DD1D;
                for i in (1..rank.len()).rev() {
                    x ^= x << 13;
                    x ^= x >> 7;
                    x ^= x << 17;
                    rank.swap(i, (x % (i as u64 + 1)) as usize);
                }
                for (d, r) in rank.iter().enumerate() {
                    share[d] = (*r as f64 + 0.5) / self.devices as f64;
                }
            } else {
                for (d, sh) in share.iter_mut().enumerate() {
                    *sh = self.first_share[d % self.first_share.len()];
                }
            }
        }
        let mut turn: Vec<u32> = (0..self.devices).collect();
        if self.phased {
            turn.sort_by(|a, b| share[*a as usize].total_cmp(&share[*b as usize]));
        }
        for round in r0..r1 {
            let r = round as usize;
            let cur = &self.cycle[r % len];
            let prev = &self.cycle[(r + len - 1) % len];
            for &d in &turn {
                // a device at phase share s of the interval sends, in request r, the rows that ended between its
                // previous upload and this one: the later (1 - s) of interval r - 1 and the first s of interval r.
                // The first request has no earlier interval; the last one (past the data) only the carry.
                let sh = if self.phased { share[d as usize] } else { 1.0 };
                let a = if round == 0 || round > self.data_rounds { 0.0 } else { 1.0 - sh };
                let b = if round >= self.data_rounds { 0.0 } else { sh };
                for k in 0..per_device as usize {
                    let si = (d * per_device) as usize + k;
                    acc[si] += a * prev[k] + b * cur[k];
                    counts[k] = (acc[si] + 1e-9).floor() as u32;
                    acc[si] -= counts[k] as f64;
                }
                order.clear();
                if self.by_stream {
                    for k in 0..per_device {
                        for _ in 0..counts[k as usize] {
                            order.push(d * per_device + k);
                        }
                    }
                } else {
                    let most = counts.iter().copied().max().unwrap_or(0);
                    for j in 0..most {
                        for k in 0..per_device {
                            if j < counts[k as usize] {
                                order.push(d * per_device + k);
                            }
                        }
                    }
                }
                let req_start = t;
                for &s in &order {
                    let si = s as usize;
                    if written[si] >= limit {
                        continue;
                    }
                    written[si] += 1;
                    // heap rows from the stream's previous row to this one: rows of the same request stay together;
                    // across requests the other devices' requests in between scale with the sample
                    let adjacent = last_t[si] != u64::MAX && {
                        let between = (t - last_t[si] - 1) as f64;
                        let g = 1.0 + if last_t[si] < req_start { between * self.heap_scale } else { between };
                        draw() < ((n_heap - g + 1.0) / n_heap).clamp(0.0, 1.0)
                    };
                    last_t[si] = t;
                    t += 1;
                    // a late group (one burst) starts with probability late_share / group per row, so late_share of
                    // the rows arrive late
                    if late_left[si] == 0 && self.late_share > 0.0 && written[si] > group && late_draw() < self.late_share / group as f64 {
                        late_left[si] = group;
                        late_back[si] = (1.0 + late_draw() * (self.late_max_rounds - 1.0).max(0.0)) * per_round[si % per_device as usize];
                    }
                    if late_left[si] > 0 {
                        late_left[si] -= 1;
                        tree.insert_late(s, late_back[si]);
                    } else {
                        tree.insert(s, adjacent);
                    }
                }
            }
        }
        (tree.leaves(), t as f64)
    }

    /// Leaf pages after requests `r0..r1` of all `devices`, simulated on at most 40 devices and on the first rounds
    /// until the busiest stream holds 8 leaves of rows and the sample 64, then scaled by devices and extended by rows
    /// along the slope of the simulation's second half.
    pub fn grouped(&self, r0: u32, r1: u32) -> f64 {
        use crate::memo::{KeyBuilder, kind};
        // in service (no end of data) the rounds enter only through their place in the cycle (round % its length) and
        // whether a round is the first (round 0): rounds r0..r1 with r0 > 0 give what r0 % len + len .. does, so the
        // partitions of a study that start at the same place in the day share one simulation
        let len = self.cycle.len().max(1) as u32;
        let (k0, k1) = if self.data_rounds == u32::MAX && r0 > 0 { (r0 % len + len, r0 % len + len + (r1.saturating_sub(r0))) } else { (r0, r1) };
        let mut k = KeyBuilder::new(kind::SIM_GROUPED).u(self.devices as u64).u(self.cycle.len() as u64);
        for row in self.cycle {
            k = k.fs(row);
        }
        let k = k.b(self.by_stream).b(self.phased).u(self.cap as u64).b(self.narrow).f(self.heap_rows_per_page).f(self.fillfactor)
            .f(self.heap_scale).fs(self.first_share).u(self.data_rounds as u64).f(self.late_share).f(self.late_max_rounds)
            .u(self.late_group as u64).u(k0 as u64).u(k1 as u64).key();
        crate::memo::get_or(k, || self.grouped_run(r0, r1))
    }

    fn grouped_run(&self, r0: u32, r1: u32) -> f64 {
        const MAX_DEVICES: u32 = 40;
        let all = self.devices.max(1);
        let devices = all.min(MAX_DEVICES);
        let scale = all as f64 / devices as f64;
        let sim = Sim { devices, heap_scale: scale, ..*self };
        let len = self.cycle.len();
        let width = self.cycle.first().map_or(0, Vec::len);
        if len == 0 || width == 0 || r1 <= r0 {
            return 0.0;
        }
        // the round at which the sample holds enough rows (at least 4 rounds), and the rows of all rounds (mean
        // phase)
        let mut cum = vec![0.0f64; width];
        let mut full_r = None;
        let mut total = 0.0;
        for r in r0..r1 {
            let row = if r >= self.data_rounds { &self.cycle[(r as usize + len - 1) % len] } else { &self.cycle[r as usize % len] };
            let w = if r >= self.data_rounds { if r == self.data_rounds { 0.5 } else { 0.0 } } else if r == 0 { 0.5 } else { 1.0 };
            for (c, x) in cum.iter_mut().zip(row) {
                *c += w * x;
            }
            total += w * row.iter().sum::<f64>();
            let busiest = cum.iter().copied().fold(0.0, f64::max);
            // enough rows that whole-page steps do not bend the slope: 8 leaves of the busiest stream, 64 in all
            if full_r.is_none() && busiest >= 8.0 * self.cap as f64 && total * devices as f64 >= 64.0 * self.cap as f64 {
                full_r = Some((r + 1).max(r0 + 4));
            }
        }
        let total = total * devices as f64;
        let rs = full_r.unwrap_or(r1).min(r1);
        let (full, ins_full) = sim.run(r0, rs, None);
        let extra = if rs < r1 {
            let (half, ins_half) = sim.run(r0, r0 + (rs - r0) / 2, None);
            if ins_full > ins_half { (full - half) / (ins_full - ins_half) * (total - ins_full).max(0.0) } else { 0.0 }
        } else {
            0.0
        };
        (full + extra) * scale
    }
}

/// Leaf pages after inserting a given sequence of `(stream, request)` rows (streams numbered in key order), for
/// checking the request-cycle model against a run's exact insert order (`capacity-model btree-trace`).
pub fn simulate_trace(trace: &[(u32, u32)], cap: u32, narrow: bool, heap_rows_per_page: f64, fillfactor: f64) -> f64 {
    let Some(streams) = trace.iter().map(|r| r.0).max().map(|m| m as usize + 1) else { return 0.0 };
    let mut tree = Tree::new(streams, cap, narrow, fillfactor);
    let mut last_t = vec![u64::MAX; streams];
    let n_heap = heap_rows_per_page.max(1.0);
    let mut seed: u64 = 0x9E37_79B9_7F4A_7C15;
    let mut draw = || {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        (seed >> 11) as f64 / (1u64 << 53) as f64
    };
    for (t, &(s, _req)) in trace.iter().enumerate() {
        let si = s as usize;
        let t = t as u64;
        let adjacent = last_t[si] != u64::MAX && {
            let g = (t - last_t[si]) as f64;
            draw() < ((n_heap - g + 1.0) / n_heap).clamp(0.0, 1.0)
        };
        last_t[si] = t;
        tree.insert(s, adjacent);
    }
    tree.leaves()
}

/// The leaf level: pages (runs in key order), each stream's tail page and its pages in key order.
struct Tree {
    pages: Vec<Page>,
    tail: Vec<usize>,
    spages: Vec<Vec<usize>>,
    /// the last stream in key order: its tail is the rightmost leaf
    last: u32,
    cap: u32,
    narrow: bool,
    /// items left on the left page by a fillfactor split
    left_ff: u32,
}

impl Tree {
    fn new(streams: usize, cap: u32, narrow: bool, fillfactor: f64) -> Tree {
        Tree {
            pages: vec![Page::default()],
            tail: vec![0; streams],
            spages: vec![Vec::new(); streams],
            last: (streams.max(1) - 1) as u32,
            cap,
            narrow,
            left_ff: ((cap + 1) as f64 * fillfactor).round() as u32,
        }
    }

    fn leaves(&self) -> f64 {
        self.pages.len() as f64
    }

    /// The next row of stream `s` (its newest key), `adjacent` when its heap row is on the same or the next heap
    /// page as the stream's previous row.
    fn insert(&mut self, s: u32, adjacent: bool) {
        let pi = self.tail[s as usize];
        // position of the new item: after the stream's run, or where its first run starts (key order)
        let page = &mut self.pages[pi];
        let pos_run = page.runs.iter().rposition(|r| r.0 == s);
        let had_run = pos_run.is_some();
        let ri = match pos_run {
            Some(i) => i,
            None => {
                let i = page.runs.iter().position(|r| r.0 > s).unwrap_or(page.runs.len());
                page.runs.insert(i, (s, 0));
                self.spages[s as usize].push(pi);
                i
            }
        };
        page.runs[ri].1 += 1;
        page.items += 1;
        if page.items <= self.cap {
            return;
        }
        // split: the page holds cap + 1 items with the new one; `newoff` = items before the new item
        let newoff: u32 = page.runs[..ri].iter().map(|r| r.1).sum::<u32>() + page.runs[ri].1 - 1;
        let n = page.items;
        let new_is_last = ri == page.runs.len() - 1;
        // the rightmost leaf holds the largest keys: the last stream's tail (a page that still holds older items of
        // the last stream after a split is not rightmost)
        let rightmost = self.tail[self.last as usize] == pi;
        let same_before = had_run && page.runs[ri].1 >= 2;
        let after_new = newoff + 1;
        if rightmost || (self.narrow && same_before && new_is_last) {
            self.split(pi, n, self.left_ff, false);
        } else if self.narrow && same_before && adjacent {
            if after_new > self.left_ff { self.split(pi, n, self.left_ff, false) } else { self.split(pi, n, after_new, true) }
        } else {
            self.split(pi, n, n / 2, false);
        }
    }

    /// A late row of stream `s`, `back` rows before the stream's newest: into the page that holds that part of the
    /// stream (walking the stream's pages back from its tail), split 50:50 when full (its heap row is far from its
    /// key neighbours, so no split after the new item), or at the fillfactor on the rightmost page.
    fn insert_late(&mut self, s: u32, back: f64) {
        let si = s as usize;
        let mut left = back;
        let mut pi = self.tail[si];
        for &p in self.spages[si].iter().rev() {
            let c = self.pages[p].runs.iter().find(|r| r.0 == s).map_or(0, |r| r.1) as f64;
            pi = p;
            if left < c {
                break;
            }
            left -= c;
        }
        let page = &mut self.pages[pi];
        let Some(ri) = page.runs.iter().position(|r| r.0 == s) else { return };
        page.runs[ri].1 += 1;
        page.items += 1;
        if page.items <= self.cap {
            return;
        }
        let n = page.items;
        let opt = if self.tail[self.last as usize] == pi { self.left_ff } else { n / 2 };
        self.split(pi, n, opt, false);
    }

    /// Split page `pi` (holding `n` items, the new one included) at the stream boundary nearest `opt` within the
    /// tolerance (`_bt_defaultinterval`), or exactly at `opt` when `exact`.
    fn split(&mut self, pi: usize, n: u32, opt: u32, exact: bool) {
        let left = if exact {
            opt
        } else {
            let tol = (0.05 * (n - 1) as f64).floor() as u32;
            let mut best = opt;
            let mut bestd = u32::MAX;
            let mut acc = 0;
            let runs = &self.pages[pi].runs;
            for r in &runs[..runs.len() - 1] {
                acc += r.1;
                let dlt = acc.abs_diff(opt);
                if dlt <= tol && dlt < bestd {
                    best = acc;
                    bestd = dlt;
                }
            }
            best
        }
        .clamp(1, n - 1);
        // move everything past `left` items to a new page
        let page = &mut self.pages[pi];
        let mut right = Page::default();
        let mut acc = 0;
        let mut keep = Vec::new();
        for &(st, c) in &page.runs {
            if acc >= left {
                right.runs.push((st, c));
            } else if acc + c <= left {
                keep.push((st, c));
            } else {
                keep.push((st, left - acc));
                right.runs.push((st, acc + c - left));
            }
            acc += c;
        }
        page.runs = keep;
        page.items = left;
        right.items = n - left;
        let new_index = self.pages.len();
        for &(st, _) in &right.runs {
            let stays = self.pages[pi].runs.iter().any(|r| r.0 == st);
            let sp = &mut self.spages[st as usize];
            match sp.iter().position(|&p| p == pi) {
                Some(i) if stays => sp.insert(i + 1, new_index),
                Some(i) => sp[i] = new_index,
                None => sp.push(new_index),
            }
            // streams whose newest items moved right have their tail on the new page
            if self.tail[st as usize] == pi {
                self.tail[st as usize] = new_index;
            }
        }
        self.pages.push(right);
    }
}

/// Leaf pages of a grouped index for `streams` streams of `rows` rows each, inserted by `pat`'s request pattern;
/// simulated on at most `max_streams` streams and `max_rows` rows per stream, then scaled by streams and extended
/// along the slope of the simulation's last half.
/// `first_share`: each device's first request as a share of a full one (a run's measured phases); empty: spread
/// evenly over the devices.
pub fn grouped_leaves(pat: Pattern, cap: u32, narrow: bool, heap_rows_per_page: f64, fillfactor: f64, first_share: &[f64]) -> f64 {
    use crate::memo::{KeyBuilder, kind};
    let k = KeyBuilder::new(kind::GROUPED_LEAVES).u(pat.devices as u64).u(pat.per_device as u64).u(pat.rows as u64).u(pat.per_request as u64)
        .b(pat.by_stream).b(pat.phased).u(cap as u64).b(narrow).f(heap_rows_per_page).f(fillfactor).fs(first_share).key();
    crate::memo::get_or(k, || grouped_leaves_run(pat, cap, narrow, heap_rows_per_page, fillfactor, first_share))
}

fn grouped_leaves_run(pat: Pattern, cap: u32, narrow: bool, heap_rows_per_page: f64, fillfactor: f64, first_share: &[f64]) -> f64 {
    const MAX_DEVICES: u32 = 40;
    let max_rows = 8 * cap;
    let devices = pat.devices.clamp(1, MAX_DEVICES);
    let scale = pat.devices as f64 / devices as f64;
    let rows = pat.rows.min(max_rows);
    let sim = |r: u32| simulate_sampled(Pattern { devices, rows: r, ..pat }, cap, narrow, heap_rows_per_page, fillfactor, scale, first_share);
    let full = sim(rows);
    if rows == 0 {
        return 0.0;
    }
    let extra = if pat.rows > rows {
        let half = sim(rows / 2);
        (full - half) / (rows - rows / 2) as f64 * (pat.rows - rows) as f64
    } else {
        0.0
    };
    (full + extra) * scale
}

//! The capacity model. One function, `evaluate`, turns a `Config` into a `Report`.
//!
//! Structure: bytes come from PostgreSQL's layout rules (`pglayout`) applied to measured payload sizes; time and
//! memory come from coefficients measured on the benchmark image (`data/coefficients.toml`). The model runs three
//! times, with every coefficient at its central value, its low end and its high end, and each output's range is
//! the span of the three.

use crate::coeff::{At, Coefficients, Variant};
use crate::input::*;
use crate::btree_sim;
use crate::pglayout::{self as pg, Col};
use crate::report::{Check, Out, Report, Unit};
use crate::validation::{UsageHoldout, UsageSize};
use chrono::{Datelike, TimeDelta, Timelike, Utc};

const GB: f64 = 1e9;
const MB: f64 = 1e6;
const MIB: f64 = 1024.0 * 1024.0;
const SEGMENT: f64 = 1024.0 * 1024.0 * 1024.0; // relation segment file (1 GiB)
const WAL_SEG: f64 = 16.0 * MIB;
/// PROPOSAL 12's REPACK guard multipliers on the partition before the rewrite: without a WAL archive, under one on the
/// data disk, and at each backup location under one.
pub const REPACK_GUARD_NO_ARCHIVE: f64 = 0.9;
pub const REPACK_GUARD_ARCHIVE: f64 = 2.7;
pub const REPACK_GUARD_BACKUP: f64 = 1.8;
/// autovacuum_naptime: the measured runs and PROPOSAL 12 leave PostgreSQL's default.
const AUTOVACUUM_NAPTIME_S: f64 = 60.0;

/// One output of one evaluation.
struct O {
    key: String,
    section: &'static str,
    label: String,
    unit: Unit,
    value: f64,
    prov: Vec<String>,
}

struct Ev<'a> {
    cfg: &'a Config,
    inline: Option<&'a Fresh>,
    at: At<'a>,
    outs: Vec<O>,
    db_bytes: f64,
}

/// What the backup space depends on: the database at the end, its sensor rows and payload bytes (as the backup sees
/// them), the record tables, WAL per day, the study days, the sensor table's relation groups (heap, TOAST, TOAST
/// index, indexes) at the end, the relations that grow all study (each record family's heap and index, uploads, the
/// small tables), and the WAL the repacks write.
/// A relation that grows all study, as an incremental backup sees it (Neon, 90d6ef01: every one was taken as a
/// vacuumed heap with no rows): a heap is vacuumed on insert at its own rows a day; an index is not vacuumed, and one
/// whose key leads with the device or stream takes inserts in every segment (`spread`); `fixed` bytes do not grow
/// (lookups, catalog, the streams rows).
#[derive(Clone, Copy)]
struct Growing {
    bytes: f64,
    vacuumed: bool,
    spread: bool,
    rows_day: f64,
    /// autovacuum_vacuum_insert_scale_factor that applies to it (the reloption, or the server's setting)
    sf: f64,
}

struct BackupBase {
    db: f64,
    sensor_rows: f64,
    payload: f64,
    records: f64,
    wal_day: f64,
    days: f64,
    sensor_groups: [f64; 4],
    /// TOAST chunk rows of the sensor table at the end
    sensor_chunks: f64,
    growing: Vec<Growing>,
    /// WAL and live-row copies of every repack over the study (spread evenly over it)
    repack_wal: f64,
    repack_copy: f64,
    /// Share of the closed partitions one erasure deletes from (`erasure_reach`)
    erase_reach: f64,
    /// Devices collecting on a day (block incremental's residual is per device-day)
    devices_day: f64,
}

/// Requests one upload interval takes when its bursts go out in send order (each sensor's bursts in turn, `(count,
/// message bytes)` per sensor) and a request holds whole bursts up to `max_items` and `max_bytes`: a request is closed
/// when the next burst would exceed either limit (a burst above the byte limit goes alone). Counts are the interval's
/// expected bursts per sensor, rounded to whole bursts; a fractional remainder is one more burst with that probability,
/// independent of the other sensors', and the expectation is taken over their joint presence. Sol (db279ed1): with bursts of 6, 6, 6 and 2 units and a limit of 10, the mean size (5) gives two
/// requests where three are needed.
pub fn pack_requests(bursts: &[(f64, f64)], max_items: f64, max_bytes: f64) -> f64 {
    let pack = |list: &[(u64, f64)]| -> f64 {
        let (mut reqs, mut items, mut bytes) = (0.0, 0.0, 0.0);
        for &(n, b) in list {
            for _ in 0..n {
                if items > 0.0 && (items + 1.0 > max_items || bytes + b > max_bytes) {
                    reqs += 1.0;
                    items = 0.0;
                    bytes = 0.0;
                }
                items += 1.0;
                bytes += b;
            }
        }
        if items > 0.0 { reqs + 1.0 } else { reqs }
    };
    let whole: Vec<(u64, f64)> = bursts.iter().map(|&(n, b)| (n.max(0.0).floor() as u64, b)).collect();
    // the fractional bursts: each sensor's remainder is one more burst with that probability, independently of the
    // others; the expectation is over every combination of them at once (Sol, 77a9714c: taken one sensor at a time,
    // a 5 B burst with two 5 B bursts each present half the time, under a 10 B limit, gave 1 request where both
    // optional bursts come together a quarter of the time and need a second one: 1.25)
    let frac: Vec<(usize, f64)> = bursts.iter().enumerate()
        .map(|(i, &(n, _))| (i, n.max(0.0) - n.max(0.0).floor())).filter(|x| x.1 > 0.0).collect();
    // shortcut: with more than sixteen optional sensors, close the request between groups to bound enumeration;
    // upgrade if a study needs sharing across those groups.
    const MAX_OPTIONAL: usize = 16;
    if frac.len() > MAX_OPTIONAL {
        return bursts.chunks(MAX_OPTIONAL).map(|group| pack_requests(group, max_items, max_bytes)).sum();
    }
    let k = frac.len();
    let mut total = 0.0;
    for mask in 0u32..(1u32 << k) {
        let mut p = 1.0;
        let mut list = whole.clone();
        for (j, &(i, f)) in frac.iter().enumerate() {
            if mask & (1 << j) != 0 {
                p *= f;
                list[i].0 += 1;
            } else {
                p *= 1.0 - f;
            }
        }
        total += p * pack(&list);
    }
    total
}

/// Share of a relation's pages that its insert-triggered vacuums image (a full-page image at the first change after a
/// checkpoint), as it grows from empty to `x_end` bytes with a checkpoint every `g` bytes of its growth, vacuumed every
/// `t0 + sf x` bytes at size x (1,000 rows + autovacuum_vacuum_insert_scale_factor x the relation). A vacuum images the
/// pages created before the last checkpoint ahead of it; pages created after it are vacuumed before any checkpoint and
/// log no image (Sol, 90d6ef01: the service rule had imaged every page, whatever the order). With checkpoints at a
/// uniform phase, a vacuum interval of T bytes images 1 - g / (2T) of its pages when T >= g and T / (2g) when T < g.
/// The pages after a relation's last insert vacuum (on average half an interval, all of it when the relation never
/// reaches the threshold) are imaged only where a close vacuum is scheduled (`close`: the partition job's VACUUM
/// (FREEZE, ANALYZE) of a closed partition, after checkpoints, PROPOSAL 5.1 and U16); a relation with no close
/// vacuum (an unpartitioned record table) leaves them to a vacuum after the study (Sol, 77a9714c).
pub fn freeze_imaged_share(x_end: f64, t0: f64, sf: f64, g: f64, close: bool) -> f64 {
    if x_end <= 0.0 {
        return 0.0;
    }
    if x_end < t0 {
        return if close { 1.0 } else { 0.0 };
    }
    let tail = ((t0 + sf * x_end) / 2.0).min(x_end - t0);
    let tail_imaged = if close { tail } else { 0.0 };
    if g <= 0.0 {
        return (x_end - tail + tail_imaged) / x_end;
    }
    let f = |t: f64| if t <= 0.0 { 0.0 } else if t >= g { 1.0 - g / (2.0 * t) } else { t / (2.0 * g) };
    let body = x_end - tail;
    let n = 400;
    let mid: f64 = (0..n).map(|i| f(t0 + sf * body * (i as f64 + 0.5) / n as f64)).sum::<f64>() / n as f64;
    (mid * body + tail_imaged) / x_end
}

/// Bytes a day that an insert-triggered vacuum modifies after their first daily backup, in a relation that grows
/// `g` bytes a day and is vacuumed every `t` bytes of growth (1,000 rows + autovacuum_vacuum_insert_scale_factor x
/// the relation): the vacuum sets visibility bits and freezes the pages added since the last vacuum, and those added
/// before a backup that falls between are copied again. With daily backups at an independent phase: t / 2 a day when
/// t <= g (several vacuums a day; the pages since the last one before the backup), g - g^2 / (2 t) when t > g (a
/// page waits for the vacuum t / g days, and is backed up in between unless it came in the last day before it).
pub fn vacuum_rewrite(t: f64, g: f64) -> f64 {
    if g <= 0.0 || t <= 0.0 {
        0.0
    } else if t <= g {
        t / 2.0
    } else {
        g - g * g / (2.0 * t)
    }
}

/// A device's sensor requests over one day (`request_cycle`), for the leaf-split simulation.
struct Cycle {
    requests: Vec<Vec<f64>>,
    devices: f64,
    late_group: u32,
}

struct Split {
    p_max: usize,
    share_ext: f64,
    mean_in: f64,
    mean_ext: f64,
}

/// Standard normal quantile (Acklam's rational approximation, relative error below 1.2e-9).
#[allow(clippy::excessive_precision)] // Acklam's published coefficients, kept as printed
fn norm_ppf(p: f64) -> f64 {
    let p = p.clamp(1e-12, 1.0 - 1e-12);
    const A: [f64; 6] = [-3.969683028665376e1, 2.209460984245205e2, -2.759285104469687e2, 1.383577518672690e2, -3.066479806614716e1, 2.506628277459239];
    const B: [f64; 5] = [-5.447609879822406e1, 1.615858368580409e2, -1.556989798598866e2, 6.680131188771972e1, -1.328068155288572e1];
    const C: [f64; 6] = [-7.784894002430293e-3, -3.223964580411365e-1, -2.400758277161838, -2.549732539343734, 4.374664141464968, 2.938163982698783];
    const D: [f64; 4] = [7.784695709041462e-3, 3.224671290700398e-1, 2.445134137142996, 3.754408661907416];
    let pl = 0.02425;
    if p < pl {
        let q = (-2.0 * p.ln()).sqrt();
        (((((C[0] * q + C[1]) * q + C[2]) * q + C[3]) * q + C[4]) * q + C[5]) / ((((D[0] * q + D[1]) * q + D[2]) * q + D[3]) * q + 1.0)
    } else if p <= 1.0 - pl {
        let q = p - 0.5;
        let r = q * q;
        (((((A[0] * r + A[1]) * r + A[2]) * r + A[3]) * r + A[4]) * r + A[5]) * q / (((((B[0] * r + B[1]) * r + B[2]) * r + B[3]) * r + B[4]) * r + 1.0)
    } else {
        let q = (-2.0 * (1.0 - p).ln()).sqrt();
        -(((((C[0] * q + C[1]) * q + C[2]) * q + C[3]) * q + C[4]) * q + C[5]) / ((((D[0] * q + D[1]) * q + D[2]) * q + D[3]) * q + 1.0)
    }
}

/// Quantile levels at which the payload-size shape is calibrated (`payload.shape.<profile>.u<per mille>`).
pub const SHAPE_LEVELS: [f64; 17] = [0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 0.975, 0.99, 0.995];

/// One sensor's burst payload distribution: payload bytes of a burst at quantile u are mean x (1 + cv x z(u)), where
/// cv is payload.cv.<profile> (k n^beta) and z(u) the profile's standardized quantile measured by the codec probe
/// (payload.shape.<profile>.u<per mille>, interpolated in u; past the outermost levels the tail goes on at the slope
/// of the last two, in normal-quantile units: held flat it put every burst above the 99.5th percentile at that
/// percentile, and a tail that crosses the inline limit only there vanished: V3's TOAST).
struct PayloadDist {
    payload: f64,
    cv: f64,
    z: [f64; SHAPE_LEVELS.len()],
    spread_base: f64,
}

impl PayloadDist {
    fn quantile(&self, u: f64) -> f64 {
        let z = |i: usize| self.z[i];
        let last = SHAPE_LEVELS.len() - 1;
        let zu = if u < SHAPE_LEVELS[0] {
            let (a, b) = (SHAPE_LEVELS[0], SHAPE_LEVELS[1]);
            z(0) + (norm_ppf(u) - norm_ppf(a)) * (z(1) - z(0)) / (norm_ppf(b) - norm_ppf(a))
        } else if u > SHAPE_LEVELS[last] {
            let (a, b) = (SHAPE_LEVELS[last - 1], SHAPE_LEVELS[last]);
            z(last) + (norm_ppf(u) - norm_ppf(b)) * (z(last) - z(last - 1)) / (norm_ppf(b) - norm_ppf(a))
        } else {
            let i = SHAPE_LEVELS.iter().position(|&l| l >= u).unwrap();
            if i == 0 {
                z(0)
            } else {
                let w = (u - SHAPE_LEVELS[i - 1]) / (SHAPE_LEVELS[i] - SHAPE_LEVELS[i - 1]);
                z(i - 1) * (1.0 - w) + z(i) * w
            }
        };
        (self.payload + self.spread_base * self.cv * zu).max(1.0)
    }
}

/// Fisher-Yates with a fixed xorshift seed (a deterministic arrival order).
const PATTERN_ROWS: f64 = 4000.0;

fn shuffle<T>(v: &mut [T], seed: u64) {
    let mut x = seed | 1;
    for i in (1..v.len()).rev() {
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        v.swap(i, (x % (i as u64 + 1)) as usize);
    }
}

fn values_mean(sens: &[SensorDay]) -> f64 {
    let r: f64 = sens.iter().map(|s| s.readings).sum();
    if r > 0.0 { sens.iter().map(|s| s.readings * s.values as f64).sum::<f64>() / r } else { 0.0 }
}

/// Per-sensor derived quantities.
#[derive(Clone, Debug)]
pub struct SensorDay {
    pub name: String,
    pub values: u32,
    pub n: f64,          // readings per burst
    pub bursts: f64,     // bursts per device-day
    pub readings: f64,   // readings per device-day
    pub payload: f64,    // payload bytes per burst
    pub wire: f64,       // wire bytes per burst after DEFLATE
    pub active_s: f64,   // seconds per day the sensor collects
    pub profile: String,
    pub hz: f64,
}

/// Bytes of one table family.
#[derive(Clone, Debug, Default)]
pub struct TableBytes {
    pub heap: f64,
    pub toast: f64,
    pub toast_idx: f64,
    pub idx: f64,
    pub maps: f64,
    pub rows: f64,
    pub toast_chunks: f64,
    pub index_entries: f64,
    /// Bytes of the index tuples behind index_entries where the layout tracks them (the burst table's keys); 0
    /// elsewhere, where the WAL takes 32 B an entry
    pub index_item_bytes: f64,
    pub heap_pages: f64,
    pub index_leaf_pages: f64,
    /// the burst table's leaves index by index (primary key, then the retry index, then a per-burst uuid key) where
    /// the layout tracks them, summed over partitions; empty elsewhere
    pub index_leaves_each: Vec<f64>,
    /// the index tuples' bytes behind each of index_leaves_each, in the same order
    pub index_items_each: Vec<f64>,
    /// insert-order tuple lengths of the heap and of its TOAST chunks (a repeating pattern), for the pages a
    /// checkpoint interval's inserts touch (pglayout::heap_pages_touched_per_interval); empty when not simulated
    pub heap_pattern: Vec<usize>,
    pub chunk_pattern: Vec<usize>,
    pub fillfactor: u32,
}

struct Fresh {
    usage: Option<UsageHoldout>,
    screen_time: Option<ScreenTime>,
}

#[derive(serde::Deserialize)]
struct ScreenTime {
    full: ScreenTimeRun,
    small: ScreenTimeRun,
    wal_10x30: InsertWal,
    wal_200x30: InsertWal,
    backup_wal_50x30: BackupWal,
    backup_wal_200x30: BackupWal,
}

#[derive(serde::Deserialize)]
struct BackupWal {
    source: String,
    bytes: u64,
}

#[derive(serde::Deserialize)]
struct InsertWal {
    rows: u64,
    inline_wal_bytes: u64,
}

#[derive(serde::Deserialize)]
struct ScreenTimeRun {
    rows: u64,
    ios_screen_time_captures: Relation,
    client_record_ids: Relation,
}

#[derive(serde::Deserialize)]
struct Relation {
    heap_forks_bytes: u64,
    index_bytes: u64,
}

impl ScreenTime {
    fn insert_wal(&self, cfg: &Config) -> Option<f64> {
        let study = &cfg.study;
        let pg = &cfg.postgres;
        let devices = study.ios_devices;
        if !(10..=200).contains(&devices) || study.android_devices != 0 || study.concurrent_studies != 1
            || study.collection_days != 30.0 || study.enrollment != Enrollment::Together
            || cfg.upload.ios_interval_min != 60.0 || cfg.schema.record_extra_indexes != 0
            || pg.wal_compression != WalCompression::Zstd || !pg.wal_encrypt || !pg.full_page_writes || pg.wal_level != "replica" {
            return None;
        }
        // The default study also enables Android families, which have no rows on an iOS-only server.
        let mut active = cfg.events.iter().filter(|e| e.on && e.platform != Platform::Android && e.rows_per_device_day != 0.0);
        let event = active.next()?;
        if active.next().is_some() || event.layout != "ios_screen_time_captures" || event.rows_per_device_day != 37734.0 / 8.0 {
            return None;
        }
        let rate = |run: &InsertWal| run.inline_wal_bytes as f64 / run.rows as f64;
        let weight = f64::from(devices - 10) / 190.0;
        let rows = (f64::from(devices) * study.collection_days * event.rows_per_device_day).floor();
        let low = rate(&self.wal_10x30);
        let bytes_per_row = low + weight * (rate(&self.wal_200x30) - low);
        Some((rows * bytes_per_row).round())
    }

    fn project(&self, rows: f64, variant: Variant, relation: fn(&ScreenTimeRun) -> &Relation) -> TableBytes {
        let pages = |bytes: fn(&Relation) -> u64| {
            let scaled = |run: &ScreenTimeRun| (bytes(relation(run)) as f64 / pg::BLCKSZ * rows / run.rows as f64).ceil();
            let full = scaled(&self.full);
            match variant {
                Variant::Mid => full,
                Variant::Lo => full.min(scaled(&self.small)),
                Variant::Hi => full.max(scaled(&self.small)),
            }
        };
        TableBytes::inline_pages(rows, pages(|r| r.heap_forks_bytes), pages(|r| r.index_bytes))
    }
}

impl TableBytes {
    fn inline_relation(size: &UsageSize, rows: f64) -> Self {
        // The calibration's empty TOAST index stays one page regardless of row count.
        let pages = |bytes: u64| (bytes as f64 / pg::BLCKSZ * rows / UsageHoldout::ROWS as f64).ceil();
        Self::inline_pages(rows, pages(size.table_bytes - pg::BLCKSZ as u64), pages(size.index_bytes))
    }

    fn inline_pages(rows: f64, heap_pages: f64, index_pages: f64) -> Self {
        Self {
            heap: heap_pages * pg::BLCKSZ,
            toast_idx: pg::BLCKSZ,
            idx: index_pages * pg::BLCKSZ,
            rows,
            heap_pages,
            index_leaf_pages: index_pages,
            ..Default::default()
        }
    }

    pub fn total(&self) -> f64 {
        self.heap + self.toast + self.toast_idx + self.idx + self.maps
    }
    fn add(&mut self, o: &TableBytes) {
        self.heap += o.heap;
        self.toast += o.toast;
        self.toast_idx += o.toast_idx;
        self.idx += o.idx;
        self.maps += o.maps;
        self.rows += o.rows;
        self.toast_chunks += o.toast_chunks;
        self.index_entries += o.index_entries;
        self.index_item_bytes += o.index_item_bytes;
        self.heap_pages += o.heap_pages;
        self.index_leaf_pages += o.index_leaf_pages;
        if self.index_leaves_each.len() < o.index_leaves_each.len() {
            self.index_leaves_each.resize(o.index_leaves_each.len(), 0.0);
        }
        for (a, b) in self.index_leaves_each.iter_mut().zip(&o.index_leaves_each) {
            *a += b;
        }
        if self.index_items_each.len() < o.index_items_each.len() {
            self.index_items_each.resize(o.index_items_each.len(), 0.0);
        }
        for (a, b) in self.index_items_each.iter_mut().zip(&o.index_items_each) {
            *a += b;
        }
    }
}

fn profile_key(profile: &str) -> String {
    profile.replace('.', "_")
}

impl<'a> Ev<'a> {
    fn c(&self, k: &str) -> f64 {
        self.at.get(k)
    }
    fn tag(&self, k: &str) -> String {
        self.at.tag(k)
    }

    /// Leaf fill of a (group, ascending) key with `streams` groups inserting at once, interpolated in log(streams)
    /// between the two measured points (S4c: 6 streams; K5: 200 streams) and held flat outside them.
    /// Leaf and other pages of a grouped (stream, time) index over one partition's `rows`, written by `devices`
    /// devices with `per_device` streams each, `per_request` rows of a stream per request, heap rows of
    /// `heap_row_bytes`: nbtree's leaf split choice simulated on that insert order (btree_sim.rs).
    fn grouped_btree(&self, rows: f64, item: usize, devices: f64, per_device: f64, per_request: f64, heap_row_bytes: f64) -> (f64, f64) {
        if rows <= 0.0 {
            return (0.0, 1.0);
        }
        let cap = (pg::BTREE_USABLE / item).max(1) as u32;
        if rows <= cap as f64 {
            return (1.0, 1.0);
        }
        let devices = devices.round().max(1.0);
        let per_device = per_device.round().max(1.0);
        let per_stream = (rows / (devices * per_device)).round().max(1.0);
        let pat = btree_sim::Pattern {
            devices: devices as u32,
            per_device: per_device as u32,
            rows: per_stream as u32,
            per_request: per_request.round().clamp(1.0, per_stream) as u32,
            by_stream: self.cfg.upload.burst_order == BurstOrder::Stream,
            phased: !self.cfg.upload.synchronized,
        };
        let heap_rows = if heap_row_bytes > 0.0 { pg::BLCKSZ / heap_row_bytes } else { 1.0 };
        let first: &[f64] = self.cfg.run.as_ref().map(|r| r.first_request_share.as_slice()).unwrap_or(&[]);
        let leaves = btree_sim::grouped_leaves(pat, cap, item <= pg::SPLIT_AFTER_NEW_MAX, heap_rows, 0.90, first) * rows / (per_stream * devices * per_device);
        let leaves = leaves.ceil().max(1.0);
        (leaves, pg::btree_upper(leaves, item))
    }

    /// Leaf and upper pages of a sensor table's grouped index: the split simulation on the request cycle of the
    /// device's sensors (`request_cycle`) for `rounds` upload intervals.
    fn grouped_cycle(&self, rows: f64, item: usize, cycle: &Cycle, rounds: (u32, u32), heap_row_bytes: f64) -> (f64, f64) {
        if rows <= 0.0 {
            return (0.0, 1.0);
        }
        let cap = (pg::BTREE_USABLE / item).max(1) as u32;
        if rows <= cap as f64 {
            return (1.0, 1.0);
        }
        let sim = btree_sim::Sim {
            devices: cycle.devices.round().max(1.0) as u32,
            cycle: &cycle.requests,
            by_stream: self.cfg.upload.burst_order == BurstOrder::Stream,
            phased: !self.cfg.upload.synchronized,
            cap,
            narrow: item <= pg::SPLIT_AFTER_NEW_MAX,
            heap_rows_per_page: if heap_row_bytes > 0.0 { pg::BLCKSZ / heap_row_bytes } else { 1.0 },
            fillfactor: 0.90,
            heap_scale: 1.0,
            first_share: self.cfg.run.as_ref().map(|r| r.first_request_share.as_slice()).unwrap_or(&[]),
            data_rounds: if self.cfg.run.is_some() { self.data_rounds() } else { u32::MAX },
            late_share: self.cfg.upload.late_share.clamp(0.0, 1.0),
            late_max_rounds: self.cfg.upload.late_max_uploads.max(1.0),
            late_group: cycle.late_group,
        };
        let leaves = sim.grouped(rounds.0, rounds.1).ceil().max(1.0);
        (leaves, pg::btree_upper(leaves, item))
    }

    /// One day of a device's sensor requests: `[interval][sensor]` bursts (or readings, `per_reading`) that end in
    /// each Android upload interval. A screen-on window is placed at the start of the day; a sensor that collects
    /// all day spreads its bursts evenly (as driver/capdrive.py's upload plan does). A late burst's rows arrive
    /// together: one row, or a burst's readings.
    fn request_cycle(&self, sens: &[SensorDay], per_reading: bool, devices: f64) -> Cycle {
        let iv = self.cfg.upload.android_interval_min.max(1.0) * 60.0;
        let per_day = (86400.0 / iv).round().max(1.0) as usize;
        let mut cyc = vec![vec![0.0; sens.len()]; per_day];
        for (k, s) in sens.iter().enumerate() {
            let m = if per_reading { s.n } else { 1.0 };
            for (i, row) in cyc.iter_mut().enumerate() {
                row[k] = if s.active_s >= 86400.0 {
                    s.bursts / per_day as f64 * m
                } else {
                    let (a, b) = (i as f64 * iv, (i + 1) as f64 * iv);
                    s.bursts / s.active_s.max(1.0) * (b.min(s.active_s) - a).max(0.0) * m
                };
            }
        }
        let late_group = if per_reading {
            (sens.iter().map(|s| s.readings).sum::<f64>() / sens.iter().map(|s| s.bursts).sum::<f64>().max(1e-9)).round().max(1.0) as u32
        } else {
            1
        };
        Cycle { requests: cyc, devices, late_group }
    }

    /// Upload intervals per day (Android).
    fn intervals_per_day(&self) -> f64 {
        (1440.0 / self.cfg.upload.android_interval_min.max(1.0)).round().max(1.0)
    }

    /// Upload rounds that hold the study's data.
    fn data_rounds(&self) -> u32 {
        (self.intervals_per_day() * self.span_days().max(0.0)).round() as u32
    }

    /// The request rounds `(r0, r1)` of each of `parts` partitions: a run's partition starts (hours from the cycle
    /// origin), else equal shares of the study; the last partition takes the round that carries the last data.
    fn partition_rounds(&self, parts: usize) -> Vec<(u32, u32)> {
        let total = self.data_rounds();
        let per_h = 60.0 / self.cfg.upload.android_interval_min.max(1.0);
        let starts: Vec<u32> = match self.cfg.run.as_ref().map(|r| &r.partition_start_h) {
            Some(v) if v.len() == parts => v.iter().map(|h| (h * per_h).round() as u32).collect(),
            _ => (0..parts).map(|k| (total as f64 * k as f64 / parts.max(1) as f64).round() as u32).collect(),
        };
        (0..parts).map(|k| (starts[k], if k + 1 < parts { starts[k + 1] } else { total + 1 })).collect()
    }

    fn fill_grouped_tag(&self) -> String {
        "rule:nbtsplitloc leaf splits simulated on the write path's insert order (btree_sim.rs; checked against diag/btree_fill.py loads)".into()
    }

    /// Interned-app rows of the study (PROPOSAL 4.1: about 1,000 per device): each referencing family's apps on
    /// every device that sends that family.
    fn lookup_rows(&self) -> f64 {
        self.cfg.events.iter().filter(|e| e.on).map(|e| e.app_components * self.participants_for(e.platform)).sum()
    }

    /// Heap pages of one family's interned apps for one device.
    /// Heap pages of one stream's interned apps: the FK checks lock rows in the heap, so the pages they dirty are
    /// heap pages (rows.lookup_bytes_per_row counts the three indexes too, three times the heap: 38 pages per 1,000
    /// apps against the 12.5 a device's FK locks imaged in the runs).
    fn lookup_pages(&self, apps: f64) -> f64 {
        (apps * self.c("rows.lookup_heap_bytes_per_row") / pg::BLCKSZ).ceil().max(1.0)
    }

    /// FK row locks per device-day: each request locks every distinct interned app its rows reference once
    /// (RI_FKey_check's SELECT ... FOR KEY SHARE; a lock the transaction already holds writes nothing).
    fn fk_locks_per_device_day(&self) -> f64 {
        let dall = (self.devices_for(Platform::Android) + self.devices_for(Platform::Ios)).max(1.0);
        self.cfg.events.iter().filter(|e| e.on && e.app_components > 0.0).map(|e| {
            let per_req = self.rows_per_request(e.rows_per_device_day, e.platform, 24.0);
            let requests = e.rows_per_device_day / per_req;
            let distinct = e.app_components * (1.0 - (-per_req / e.app_components).exp());
            requests * distinct * self.devices_for(e.platform)
        }).sum::<f64>() / dall
    }

    /// Interned-app pages that FK checks lock within `window_s` seconds (each a full-page image in the round after a
    /// checkpoint): per device and family, the pages its referenced apps fall on, uniform over the family's apps.
    fn lookup_pages_touched(&self, window_s: f64) -> f64 {
        let days = self.cfg.study.collection_days.max(1e-9);
        self.cfg.events.iter().filter(|e| e.on && e.app_components > 0.0).map(|e| {
            let pages = self.lookup_pages(e.app_components);
            let refs = e.rows_per_device_day * (window_s / 86400.0).min(days);
            pages * (1.0 - (-refs / pages).exp()) * self.devices_for(e.platform)
        }).sum()
    }

    /// Rows of one stream per request: a family's rows (or a sensor's bursts) per day over the requests that carry
    /// them (one per upload interval in which the stream has rows).
    fn rows_per_request(&self, rows_per_day: f64, platform: Platform, hours: f64) -> f64 {
        let up = &self.cfg.upload;
        let iv = if platform == Platform::Ios { up.ios_interval_min } else { up.android_interval_min };
        let requests = (hours * 60.0 / iv.max(1.0)).max(1.0).min(rows_per_day.max(1.0));
        (rows_per_day / requests).max(1.0)
    }

    fn out(&mut self, key: impl Into<String>, section: &'static str, label: impl Into<String>, unit: Unit, value: f64, mut prov: Vec<String>) {
        // coefficients fitted together carry the same source line; list each source once
        let mut seen = std::collections::HashSet::new();
        prov.retain(|p| seen.insert(p.clone()));
        self.outs.push(O { key: key.into(), section, label: label.into(), unit, value, prov });
    }

    /// Calibrated rates for a profile: the `<prefix>.<profile>.<hz>.` keys present.
    fn rates(&self, prefix: &str, profile: &str) -> Vec<f64> {
        let p = format!("{prefix}.{}.", profile_key(profile));
        let mut v: Vec<f64> = self
            .at
            .c
            .keys_with_prefix(&p)
            .filter_map(|k| k[p.len()..].split('.').next().and_then(|h| h.parse::<f64>().ok()))
            .collect();
        v.sort_by(|a, b| a.partial_cmp(b).unwrap());
        v.dedup();
        v
    }

    /// Coefficient `<prefix>.<profile>.<hz>.<leaf>` interpolated in log(hz) between calibrated rates.
    fn by_rate(&self, prefix: &str, profile: &str, hz: f64, leaf: &str) -> (f64, String) {
        let rates = self.rates(prefix, profile);
        if rates.is_empty() {
            panic!("no calibrated rates for {prefix}.{profile}");
        }
        let key = |h: f64| format!("{prefix}.{}.{}.{leaf}", profile_key(profile), h as i64);
        let hz = hz.max(1e-6);
        if hz <= rates[0] {
            let k = key(rates[0]);
            return (self.c(&k), self.tag(&k));
        }
        if hz >= *rates.last().unwrap() {
            let k = key(*rates.last().unwrap());
            return (self.c(&k), self.tag(&k));
        }
        let i = rates.iter().position(|&r| r >= hz).unwrap();
        let (r0, r1) = (rates[i - 1], rates[i]);
        let w = (hz.ln() - r0.ln()) / (r1.ln() - r0.ln());
        let (k0, k1) = (key(r0), key(r1));
        (self.c(&k0) * (1.0 - w) + self.c(&k1) * w, self.tag(&k0))
    }

    /// pcodec bytes of one array (`part` "value": mean of the x, y, z arrays; "off": the offsets array) of an
    /// n-reading burst: the calibrated burst sizes `payload.pcodec.<profile>.<hz>.<part>.n<N>` interpolated in n
    /// (extended along the end segments' slopes), then between calibrated rates in log(hz).
    fn pco_array(&self, profile: &str, hz: f64, n: f64, part: &str) -> f64 {
        let at_rate = |rate: f64| -> f64 {
            let pre = format!("payload.pcodec.{}.{}.{part}.n", profile_key(profile), rate as i64);
            let mut pts: Vec<(f64, f64)> = self
                .at
                .c
                .keys_with_prefix(&pre)
                .filter_map(|k| k[pre.len()..].parse::<f64>().ok().map(|x| (x, self.c(k))))
                .collect();
            pts.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap());
            match pts.len() {
                0 => panic!("no calibrated burst sizes for {pre}"),
                1 => pts[0].1 * n / pts[0].0,
                _ => {
                    let i = pts.iter().position(|p| p.0 >= n).unwrap_or(pts.len() - 1).max(1);
                    let (a, b) = (pts[i - 1], pts[i]);
                    a.1 + (b.1 - a.1) * (n - a.0) / (b.0 - a.0)
                }
            }
        };
        let rates = self.rates("payload.pcodec", profile);
        let hz = hz.max(1e-6);
        if hz <= rates[0] {
            return at_rate(rates[0]);
        }
        if hz >= *rates.last().unwrap() {
            return at_rate(*rates.last().unwrap());
        }
        let i = rates.iter().position(|&r| r >= hz).unwrap();
        let (r0, r1) = (rates[i - 1], rates[i]);
        let w = (hz.ln() - r0.ln()) / (r1.ln() - r0.ln());
        at_rate(r0) * (1.0 - w) + at_rate(r1) * w
    }

    // ------------------------------------------------------------------------------------------- volume

    fn sensors(&self) -> Vec<SensorDay> {
        let st = &self.cfg.study;
        let active = if st.screen_on_only { st.screen_on_hours.clamp(0.0, 24.0) * 3600.0 } else { 86400.0 };
        self.cfg
            .sensors
            .iter()
            .filter(|s| s.on)
            .map(|s| {
                let (n, bursts, active_s) = match s.mode {
                    SensorMode::Schedule => {
                        let n = (s.hz * s.burst_s).round().max(1.0);
                        let bursts = active / s.every_s.max(s.burst_s).max(1e-9);
                        (n, bursts, active)
                    }
                    // the input is a daily count over the whole day (screen hours do not apply); no readings or no
                    // bursts means no rows (Astra, item 0: a zero-reading sensor had still produced one row a day)
                    SensorMode::OnChange => {
                        if s.readings_per_day <= 0.0 || s.bursts_per_day <= 0.0 {
                            (1.0, 0.0, 86400.0)
                        } else {
                            let b = s.bursts_per_day.min(s.readings_per_day);
                            (s.readings_per_day / b, b, 86400.0)
                        }
                    }
                };
                let hz = match s.mode {
                    SensorMode::Schedule => s.hz,
                    SensorMode::OnChange => n / 300.0,
                };
                let payload = self.payload(&s.data_profile, hz, n, s.values);
                let wire = self.wire(&s.data_profile, hz, n, s.values);
                SensorDay {
                    name: s.name.clone(),
                    values: s.values,
                    n,
                    bursts,
                    readings: n * bursts,
                    payload,
                    wire,
                    active_s,
                    profile: s.data_profile.clone(),
                    hz,
                }
            })
            .collect()
    }

    /// Payload bytes of one burst of `n` readings with `values` values each, for the configured codec.
    fn payload(&self, profile: &str, hz: f64, n: f64, values: u32) -> f64 {
        let v = values as f64;
        match self.cfg.schema.codec {
            Codec::Pcodec => 4.0 + v * self.pco_array(profile, hz, n, "value") + self.pco_array(self.offsets_profile(profile), hz, n, self.off_part()),
            Codec::Zstd19Plain | Codec::Zstd3Shuffle | Codec::Raw => {
                let p = match self.cfg.schema.codec {
                    Codec::Zstd19Plain => "payload.zstd19_plain",
                    Codec::Zstd3Shuffle => "payload.zstd3_shuffle",
                    _ => "payload.raw",
                };
                let (a, _) = self.by_rate(p, profile, hz, "a");
                let (b, _) = self.by_rate(p, profile, hz, "b");
                // calibrated on three values + offsets; other value counts scale by arrays (assumed proportional)
                let bytes = (a + b * n) * (v + 1.0) / 4.0;
                // PostgreSQL compresses a raw-planes payload with lz4 before storing it, inline or out of line, unless
                // the column is STORAGE EXTERNAL (payload.pg_lz4_ratio.raw); zstd and pcodec output does not compress
                if self.cfg.schema.codec == Codec::Raw && self.cfg.schema.payload_storage != PayloadStorage::External {
                    bytes * self.c("payload.pg_lz4_ratio.raw")
                } else {
                    bytes
                }
            }
        }
    }

    /// The recording whose offsets the payload carries: its own, or in a run whose driver synthesised offsets for
    /// every recording (RunConditions::synthetic_offsets) the HAPT accelerometer's, made the same way.
    fn offsets_profile<'p>(&self, profile: &'p str) -> &'p str {
        if self.cfg.run.as_ref().is_some_and(|r| r.synthetic_offsets) && profile.starts_with("tablet_") { "hapt_acc" } else { profile }
    }

    /// The pcodec offsets array of the configured precision (calibration keys `...off.n<N>` / `...off_ns.n<N>`).
    fn off_part(&self) -> &'static str {
        match self.cfg.schema.offsets {
            OffsetPrecision::Ns => "off_ns",
            OffsetPrecision::Us => "off",
        }
    }

    /// The upload message's calibration prefix: `wire_ns` (PROPOSAL 10.2 now: capture_seq, burst_start seconds +
    /// nanos, delta_ns) or `wire` (the message the runs measured: delta_us).
    fn wire_prefix(&self) -> &'static str {
        match self.cfg.schema.offsets {
            OffsetPrecision::Ns => "wire_ns",
            OffsetPrecision::Us => "wire",
        }
    }

    fn wire_deflate_ratio(&self, profile: &str, hz: f64) -> f64 {
        self.by_rate(self.wire_prefix(), profile, hz, "deflate_ratio").0
    }

    fn wire(&self, profile: &str, hz: f64, n: f64, values: u32) -> f64 {
        let p = self.wire_prefix();
        let (a, _) = self.by_rate(p, profile, hz, "a");
        let (b, _) = self.by_rate(p, profile, hz, "b");
        let (r, _) = self.by_rate(p, profile, hz, "deflate_ratio");
        // calibrated with the message's own value count (3 for `wire`, the profile's for `wire_ns`): per reading
        // 4 B per value + the delta + 1 B accuracy; other value counts scale the values part
        let calibrated = if p == "wire" { 3.0 } else { self.c(&format!("profile.{}.values", profile_key(profile))) };
        let per_reading = b + 4.0 * (values as f64 - calibrated);
        (a + per_reading * n) * r
    }

    fn payload_prov(&self, profile: &str, hz: f64, n: f64) -> String {
        let p = match self.cfg.schema.codec {
            Codec::Pcodec => "payload.pcodec",
            Codec::Zstd19Plain => "payload.zstd19_plain",
            Codec::Zstd3Shuffle => "payload.zstd3_shuffle",
            Codec::Raw => "payload.raw",
        };
        if p == "payload.pcodec" {
            let r = self.rates(p, profile);
            let h = r.iter().cloned().fold(r[0], |b, x| if (x.ln() - hz.max(1e-6).ln()).abs() < (b.ln() - hz.max(1e-6).ln()).abs() { x } else { b });
            // the burst-size key nearest the burst size in log(n), the one the payload interpolation leans on most
            let pre = format!("{p}.{}.{}.value.n", profile_key(profile), h as i64);
            let k = self.at.c.keys_with_prefix(&pre)
                .filter_map(|k| k[pre.len()..].parse::<f64>().ok().map(|kn| (k.clone(), (kn.ln() - n.max(1.0).ln()).abs())))
                .min_by(|a, b| a.1.total_cmp(&b.1)).map(|x| x.0).unwrap_or_default();
            return format!("{}; offsets {}", self.tag(&k), if self.cfg.schema.offsets == OffsetPrecision::Ns { "int64 ns (measured)" } else { "us" });
        }
        let (_, t) = self.by_rate(p, profile, hz, "b");
        if self.cfg.schema.offsets == OffsetPrecision::Ns {
            format!("{t}; offsets in microseconds: nanosecond offsets were measured for pcodec only (+1.23-1.25 B/reading there)")
        } else {
            t
        }
    }

    /// Days over which the server receives data: one device's collection_days, or the rolling enrolment's study_days.
    fn span_days(&self) -> f64 {
        let st = &self.cfg.study;
        if st.enrollment == Enrollment::Rolling && st.study_days > st.collection_days { st.study_days } else { st.collection_days }
    }

    /// Share of the enrolled devices collecting on a given day: 1 together; collection_days / study_days rolling.
    fn active_scale(&self) -> f64 {
        self.cfg.study.collection_days.max(0.0) / self.span_days().max(1e-9)
    }

    /// Devices collecting on a given day (rates, peaks, and the study's volume over span_days).
    fn devices_for(&self, p: Platform) -> f64 {
        self.participants_for(p) * self.active_scale()
    }

    /// Devices enrolled over the whole study (streams, interned apps, stream_status rows).
    fn participants_for(&self, p: Platform) -> f64 {
        let st = &self.cfg.study;
        let k = st.concurrent_studies.max(1) as f64;
        match p {
            Platform::Android => st.android_devices as f64 * k,
            Platform::Ios => st.ios_devices as f64 * k,
            Platform::Any => (st.android_devices + st.ios_devices) as f64 * k,
        }
    }

    /// Partition length in days (0 = unpartitioned).
    fn partition_days(&self) -> f64 {
        if self.cfg.schema.sensor_layout != SensorLayout::S5 {
            return 0.0;
        }
        match self.cfg.schema.partition {
            Partition::None => 0.0,
            Partition::Week => 7.0,
            Partition::Month => 30.44,
        }
    }

    fn partition_phase_days(&self) -> f64 {
        let study = &self.cfg.study;
        if self.partition_days() == 7.0 && let Some(start) = study.start_utc {
            let time = start.time();
            return start.weekday().num_days_from_sunday() as f64
                + (time.num_seconds_from_midnight() as f64 + time.nanosecond() as f64 / 1e9) / 86400.0;
        }
        study.partition_phase_days
    }

    fn collection_start_utc(&self) -> chrono::DateTime<Utc> {
        self.cfg.study.start_utc.unwrap_or_else(|| {
            let sunday = crate::backup_calendar::illustrative_start_utc();
            sunday + TimeDelta::milliseconds((self.partition_phase_days().clamp(0.0, 7.0) * 86_400_000.0).round() as i64)
        })
    }

    /// Expected partitions holding the study's rows, and the receive span in days. A cohort that starts on a random
    /// day covers span/len + 1 partitions on average (assumed: devices start together).
    fn partitions(&self) -> (f64, f64) {
        let days = self.cfg.run.as_ref().map(|r| r.receive_span_days).filter(|d| *d > 0.0).unwrap_or(self.span_days());
        if let Some(r) = &self.cfg.run
            && r.partitions > 0 {
                return (r.partitions as f64, days);
            }
        let len = self.partition_days();
        if len <= 0.0 {
            return (1.0, days);
        }
        (days / len + 1.0, days)
    }

    /// Share of the sensor table in the largest partition, for the repack reserve, with data arriving at an even rate
    /// over the span (together or rolling) from study.partition_phase_days into a partition: at the default phase 0
    /// (the worst case) a full partition of a longer span and all of a span no longer than one.
    fn largest_partition_share(&self) -> f64 {
        let len = self.partition_days();
        let days = self.span_days().max(1e-9);
        if len <= 0.0 {
            return 1.0;
        }
        // the first partition holds what arrives before its end; the next ones a full length each
        let ph = self.partition_phase_days().clamp(0.0, len);
        let first = days.min(len - ph);
        let next = (days - first).clamp(0.0, len);
        first.max(next) / days
    }

    // ------------------------------------------------------------------------------------------- disk

    /// Bytes of the sensor table for the whole study.
    fn sensor_table(&self, sens: &[SensorDay], devices: f64, days: f64) -> (TableBytes, Vec<String>) {
        let sch = &self.cfg.schema;
        let mut prov = vec!["rule:pglayout (PG 19 page, tuple, TOAST and B-tree constants)".to_string()];
        let (parts, _) = self.partitions();
        let sid = if sch.stream_id == StreamIdType::Int8 { pg::INT8 } else { pg::INT4 };
        prov.push(self.fill_grouped_tag());
        let hours = if self.cfg.study.screen_on_only { self.cfg.study.screen_on_hours } else { 24.0 };
        let mut out = TableBytes::default();
        match sch.sensor_layout {
            SensorLayout::S4 | SensorLayout::S5 => {
                let partitioned = sch.sensor_layout == SensorLayout::S5 && sch.partition != Partition::None;
                let parts = if partitioned { parts } else { 1.0 };
                // a repeating pattern of rows in insert order: each sensor's payload sizes at the quantiles of their
                // distribution (payload.cv) in a fixed shuffled order, the device's sensors interleaved in time order
                // (or in per-request blocks when sorted by stream); a size past the TOAST threshold is a pointer row
                // plus its chunks. Next-fit packing of the variable sizes gives the heap pages.
                let total_bursts: f64 = sens.iter().map(|s| s.bursts).sum();
                let mut sizes: Vec<Vec<usize>> = Vec::new();
                let mut weights = Vec::new();
                for s in sens {
                    let k = ((s.bursts / total_bursts) * PATTERN_ROWS).round().max(1.0) as usize;
                    let sp = self.payload_split(s);
                    prov.push(format!("{}: {:.1}% of bursts in TOAST ({})", s.name, 100.0 * sp.share_ext, self.tag(&format!("payload.cv.{}.k", profile_key(&s.profile)))));
                    // the pattern's k rows take their sizes at no more distinct quantile levels than keep every level
                    // inside the calibrated shape (SHAPE_LEVELS, 0.005 to 0.995): a longer pattern (PATTERN_ROWS 4000,
                    // for the free-space simulation's sake) must not reach further into an extrapolated tail; at 4000
                    // levels S5's TOAST share rose from RESULTS.md's 0.05 B a reading to 0.18
                    let levels = k.min((0.5 / SHAPE_LEVELS[0]).round() as usize).max(1);
                    let dist = self.payload_dist(s);
                    let mut v: Vec<usize> = (0..k).map(|i| dist.quantile(((i % levels) as f64 + 0.5) / levels as f64).round() as usize).collect();
                    shuffle(&mut v, 0x5EED ^ k as u64);
                    sizes.push(v);
                    weights.push(s.bursts.max(1e-9));
                }
                let mut order: Vec<usize> = Vec::new();
                if self.cfg.upload.burst_order == BurstOrder::Stream {
                    let blocks: Vec<usize> = sens.iter().map(|s| self.rows_per_request(s.bursts, Platform::Android, hours).round().max(1.0) as usize).collect();
                    let total: usize = sizes.iter().map(|v| v.len()).sum();
                    while order.len() < total {
                        for (i, b) in blocks.iter().enumerate() {
                            order.extend(std::iter::repeat_n(i, *b));
                        }
                    }
                } else {
                    // weighted round robin: next the sensor furthest behind its share
                    let total: usize = sizes.iter().map(|v| v.len()).sum();
                    let mut done = vec![0.0f64; sizes.len()];
                    for _ in 0..total {
                        let i = (0..sizes.len()).min_by(|&a, &b| ((done[a] + 0.5) / weights[a]).partial_cmp(&((done[b] + 0.5) / weights[b])).unwrap()).unwrap();
                        done[i] += 1.0;
                        order.push(i);
                    }
                }
                let mut pattern = Vec::with_capacity(order.len());
                let mut chunk_pattern = Vec::new();
                let mut next = vec![0usize; sizes.len()];
                let mut chunks = 0usize;
                for &i in &order {
                    let p = sizes[i][next[i] % sizes[i].len()];
                    next[i] += 1;
                    let (len, ext) = self.burst_tuple(p);
                    pattern.push(len);
                    if ext {
                        let c = pg::toast_chunks(p);
                        chunks += c.len();
                        chunk_pattern.extend(c);
                    }
                }
                let chunks_per_row = chunks as f64 / pattern.len().max(1) as f64;
                out.heap_pattern = pattern.clone();
                out.chunk_pattern = chunk_pattern.clone();
                out.fillfactor = sch.fillfactor;
                let rows = sens.iter().map(|s| s.bursts).sum::<f64>() * devices * days;
                // rows per partition: a run's measured split (receive time decides the partition), else equal
                let shares: Vec<f64> = match self.cfg.run.as_ref().map(|r| &r.partition_rows) {
                    Some(v) if partitioned && v.len() == parts as usize && v.iter().sum::<f64>() > 0.0 => {
                        let t: f64 = v.iter().sum();
                        v.iter().map(|x| x / t).collect()
                    }
                    _ => {
                        // the expected partition count is fractional (span/len + 1); the rows go to a whole number of
                        // partitions, so the shares sum to 1 (test `sensor_bytes_linear_in_length`)
                        let n = parts.round().max(1.0) as usize;
                        vec![1.0 / n as f64; n]
                    }
                };
                let key: Vec<Col> = match (sch.burst_columns, partitioned) {
                    (BurstColumns::Final, _) => vec![sid, pg::TIMESTAMPTZ, pg::INT8, pg::TIMESTAMPTZ],
                    (BurstColumns::Proposal, _) => vec![sid, pg::TIMESTAMPTZ, pg::TIMESTAMPTZ],
                    (BurstColumns::Bench, true) => vec![pg::INT4, pg::TIMESTAMPTZ, pg::DATE],
                    (BurstColumns::Bench, false) => vec![pg::INT4, pg::TIMESTAMPTZ],
                };
                let item = pg::btree_item(&key);
                let cycle = self.request_cycle(sens, false, devices);
                let rounds = self.partition_rounds(shares.len());
                let chunks = rows * chunks_per_row;
                out.toast_chunks = chunks;
                out.rows = rows;
                out.index_entries = rows;
                out.index_item_bytes = rows * item as f64;
                let mut fill_note = None;
                let mut each = [0.0f64; 3];
                let mut items_each = [0.0f64; 3];
                for (pi, sh) in shares.iter().enumerate() {
                    let r = rows * sh;
                    let hp = pg::heap_pages(&pattern, r, sch.fillfactor);
                    out.heap_pages += hp;
                    out.heap += hp * pg::BLCKSZ;
                    out.maps += pg::map_pages(hp, true) * pg::BLCKSZ;
                    // PK (stream_id, burst_start, [capture_seq,] received_at | received_month)
                    let foot = if r > 0.0 { hp * pg::BLCKSZ / r } else { 0.0 };
                    let (leaf, other) = self.grouped_cycle(r, item, &cycle, rounds[pi], foot);
                    if leaf > 1.0 && fill_note.is_none() {
                        fill_note = Some(format!("PK leaves {:.0}% full ({} B items{})", 100.0 * r * item as f64 / (leaf * pg::BTREE_USABLE as f64), item,
                            if item > pg::SPLIT_AFTER_NEW_MAX { ", too wide for nbtree's split after the new item: splits are 50:50" } else { "" }));
                    }
                    out.idx += (leaf + other) * pg::BLCKSZ;
                    out.index_leaf_pages += leaf;
                    each[0] += leaf;
                    items_each[0] += r * item as f64;
                    // PROPOSAL 3.3 and 5.1: the retry index (stream_id, capture_seq) of the final burst row, which a
                    // resent burst hits; capture_seq rises within a stream, so it fills like the primary key. The run
                    // driver's tables have their primary key only, so a measured run is predicted without it
                    if sch.burst_columns == BurstColumns::Final && sch.retry_index && self.cfg.run.is_none() {
                        let retry_item = pg::btree_item(&[sid, pg::INT8]);
                        let (l2, o2) = self.grouped_cycle(r, retry_item, &cycle, rounds[pi], foot);
                        out.idx += (l2 + o2) * pg::BLCKSZ;
                        // one more index record per burst in the WAL (index_per_row), of its own width, and its leaves
                        // among those a checkpoint interval's inserts touch (Neon and Sol, 90d6ef01)
                        out.index_entries += r;
                        out.index_item_bytes += r * retry_item as f64;
                        out.index_leaf_pages += l2;
                        each[1] += l2;
                        items_each[1] += r * retry_item as f64;
                    }
                    if sch.burst_key == BurstKey::UuidPerBurst {
                        let (l2, o2) = pg::btree_pages(r, pg::btree_item(&[pg::UUID]), self.c("btree.leaf_fill.random"));
                        out.idx += (l2 + o2) * pg::BLCKSZ;
                        out.index_leaf_pages += l2;
                        each[2] += l2;
                        items_each[2] += r * pg::btree_item(&[pg::UUID]) as f64;
                    }
                    // TOAST: every relation has a TOAST table and index; chunks fill pages next-fit
                    let c = chunks * sh;
                    if c > 0.0 {
                        let tp = pg::heap_pages(&chunk_pattern, c, 100);
                        out.toast += tp * pg::BLCKSZ + pg::map_pages(tp, true) * pg::BLCKSZ;
                        let (l3, o3) = pg::btree_pages(c, pg::btree_item(&[pg::OID, pg::INT4]), self.c("btree.leaf_fill.ascending"));
                        out.toast_idx += (l3 + o3) * pg::BLCKSZ;
                    } else {
                        out.toast_idx += pg::BLCKSZ; // empty TOAST index: metapage
                    }
                }
                out.index_leaves_each = each.into();
                out.index_items_each = items_each.into();
                if sch.burst_key == BurstKey::UuidPerBurst {
                    out.index_entries += rows;
                    out.index_item_bytes += rows * pg::btree_item(&[pg::UUID]) as f64;
                    prov.push(format!("btree.leaf_fill.random={}", self.tag("btree.leaf_fill.random")));
                }
                if chunks > 0.0 {
                    prov.push(format!("btree.leaf_fill.ascending={}", self.tag("btree.leaf_fill.ascending")));
                }
                prov.extend(fill_note);
            }
            SensorLayout::S6b => {
                // day rows per stream: (first_t, last_t, received_max, stream_id, day, n, payload EXTERNAL)
                let streams_per_device = sens.len() as f64;
                let rows = streams_per_device * devices * days;
                let mut chunk_pattern = Vec::new();
                let mut chunks_per_row = 0.0;
                for s in sens {
                    let per = self.day_payload(&s.profile, s.hz, s.values) * s.readings + 6.0;
                    let p = per.round() as usize;
                    chunk_pattern.extend(pg::toast_chunks(p));
                    chunks_per_row += (p as f64 / pg::TOAST_MAX_CHUNK as f64).ceil() / sens.len() as f64;
                    prov.push(format!("payload.pcodec_day.{}={}", s.profile, self.by_rate("payload.pcodec_day", &s.profile, s.hz, "per_value").1));
                }
                let (_, len) = pg::heap_tuple(&[pg::TIMESTAMPTZ, pg::TIMESTAMPTZ, pg::TIMESTAMPTZ, pg::INT4, pg::DATE, pg::INT4, Col::External]);
                let hp = pg::heap_pages(&[pg::align(len, 8)], rows, 100);
                out.heap = hp * pg::BLCKSZ;
                out.heap_pages = hp;
                out.maps = pg::map_pages(hp, true) * pg::BLCKSZ;
                out.rows = rows;
                let (leaf, other) = self.grouped_btree(rows, pg::btree_item(&[pg::INT4, pg::DATE]), devices, streams_per_device, 1.0, pg::BLCKSZ / 40.0);
                out.idx = (leaf + other) * pg::BLCKSZ;
                out.index_leaf_pages = leaf;
                out.index_entries = rows;
                let chunks = rows * chunks_per_row;
                out.toast_chunks = chunks;
                let tp = pg::heap_pages(&chunk_pattern, chunks, 100);
                out.toast = tp * pg::BLCKSZ + pg::map_pages(tp, true) * pg::BLCKSZ;
                let (l3, o3) = pg::btree_pages(chunks, pg::btree_item(&[pg::OID, pg::INT4]), self.c("btree.leaf_fill.ascending"));
                out.toast_idx = (l3 + o3) * pg::BLCKSZ;
            }
            SensorLayout::S1 => {
                let rows = sens.iter().map(|s| s.readings).sum::<f64>() * devices * days;
                // the bench's S1 has four real columns (RESULTS.md Step 2); a sensor with more values (the rotation
                // vector's five) needs one more column each, NULL on the other sensors' rows, so every selected value
                // is kept
                let ncol = sens.iter().map(|s| s.values).max().unwrap_or(0).max(4);
                let mut pattern = Vec::new();
                for s in sens {
                    let mut cols = vec![pg::TIMESTAMPTZ, sid];
                    for i in 0..ncol {
                        cols.push(if i < s.values { pg::REAL } else { Col::Null });
                    }
                    let k = ((s.readings / sens.iter().map(|x| x.readings).sum::<f64>()) * 100.0).round().max(1.0) as usize;
                    for _ in 0..k {
                        pattern.push(pg::align(pg::heap_tuple(&cols).1, 8));
                    }
                }
                let parts = if sch.partition == Partition::None { 1.0 } else { parts };
                let hp = pg::heap_pages(&pattern, rows / parts, sch.fillfactor) * parts;
                out.heap = hp * pg::BLCKSZ;
                out.heap_pages = hp;
                out.maps = pg::map_pages(hp / parts, true) * parts * pg::BLCKSZ;
                out.rows = rows;
                let foot = if rows > 0.0 { hp * pg::BLCKSZ / rows } else { 0.0 };
                let cycle = self.request_cycle(sens, true, devices);
                // equal partitions in time (a run's S1 is unpartitioned)
                let r0 = self.partition_rounds(parts.round().max(1.0) as usize)[0];
                let (leaf, other) = self.grouped_cycle(rows / parts, pg::btree_item(&[sid, pg::TIMESTAMPTZ]), &cycle, r0, foot);
                out.idx = (leaf + other) * parts * pg::BLCKSZ;
                out.index_leaf_pages = leaf * parts;
                out.index_entries = rows;
                out.toast_idx = parts * pg::BLCKSZ;
            }
            SensorLayout::S2a | SensorLayout::S3a => {
                // measured only at 150 readings per burst on WISDM (RESULTS.md Step 2): per reading, scaled by values
                let k = if sch.sensor_layout == SensorLayout::S2a { "layout.S2a.per_reading" } else { "layout.S3a.per_reading" };
                let per = self.c(k);
                prov = vec![self.tag(k), "assumed:bytes per reading scale with values per reading / 3".into()];
                let total: f64 = sens.iter().map(|s| s.readings * per * s.values as f64 / 3.0).sum::<f64>() * devices * days;
                out.heap = total;
                out.rows = sens.iter().map(|s| s.bursts).sum::<f64>() * devices * days;
            }
        }
        if matches!(sch.sensor_layout, SensorLayout::S4 | SensorLayout::S5) {
            for s in sens {
                prov.push(format!("payload {} {} Hz n={:.0}: {}", s.name, s.hz, s.n, self.payload_prov(&s.profile, s.hz, s.n)));
            }
        }
        prov.dedup();
        (out, prov)
    }

    fn day_payload(&self, profile: &str, hz: f64, values: u32) -> f64 {
        let (per_value, _) = self.by_rate("payload.pcodec_day", profile, hz, "per_value");
        let leaf = if self.cfg.schema.offsets == OffsetPrecision::Ns { "per_offset_ns" } else { "per_offset" };
        let (off, _) = self.by_rate("payload.pcodec_day", profile, hz, leaf);
        values as f64 * per_value + off
    }

    /// Columns and primary key of one class-B table (PROPOSAL 5.2 columns; calc.py's lists).
    fn record_columns(&self, layout: &str) -> (Vec<Col>, Vec<Col>) {
        // PROPOSAL 5.2 as the benchmark built it column for column in R15 order (bench/run_eventbytes.py S52_DDL,
        // RESULTS.md "Items 18, 21: record tables built from PROPOSAL.md 5.2's DDL in R15 order"): the frame's
        // 8-byte and uuid columns (time, upload_id, record_id, stream_id), the family's 8-byte columns, zone_id and
        // offset_seconds with the family's 4-byte columns, build_id and the time's _ns with the 2-byte columns, then
        // booleans. Every further device time carries its own _offset_seconds (int4) and _ns (int2).
        let sid = if self.cfg.schema.stream_id == StreamIdType::Int8 { pg::INT8 } else { pg::INT4 };
        if self.cfg.run.as_ref().is_some_and(|r| r.record_frame == RecordFrame::Driver) {
            return self.driver_record_columns(layout, sid);
        }
        let (ts, i8, i4, i2, b) = (pg::TIMESTAMPTZ, pg::INT8, pg::INT4, pg::INT2, pg::BOOL);
        let head = vec![ts, i8, pg::UUID, sid];
        let n = |c: Col, k: usize| vec![c; k];
        let cols: Vec<Col> = match layout {
            // recorded_at; zone, offset, app_component_id, recorded_offset_seconds, event_type, device_user_id (both
            // integer, M9, M12); build, occurred_ns, recorded_ns, zone_provenance; is_uncertain_reread (the corrected
            // row, RESULTS.md "Reviews (8 Dec): MEASURE 3 and 13", 188.8 B/row against 181.0 as 5.2 was first built)
            "android_usage_events" => [head, vec![ts], n(i4, 6), n(i2, 4), vec![b]].concat(),
            // the observation window and four more times, capture_sequence (int8) and its generation (uuid), set on
            // every row as 5.2 prices them (RESULTS.md "Screen Time with capture_sequence set", run_eventbytes.py
            // --st-full); zone, offset, the window's two offsets, the update time's offset, item, duration, two counts;
            // build, recorded_ns, the window's two _ns and the update time's _ns
            // (first pickup and the longest activity's start and end with their offsets and _ns, and
            // pickups_without_app_count, belong to the capture's one device-hour row; NULL on its app, web and
            // category rows: the benchmark's captures are 34 rows, one of them the device-hour row)
            "ios_screen_time_captures" => [head, n(ts, 2), n(Col::Null, 3), vec![ts, i8, pg::UUID], n(i4, 4), n(Col::Null, 3), n(i4, 5), vec![Col::Null], n(i2, 4), n(Col::Null, 3), vec![i2]].concat(),
            // bucket start and end, rx and tx; zone, offset, the bucket's two offsets, app; build, three _ns, type
            "android_network_usage_buckets" => [head, n(ts, 2), n(i8, 2), n(i4, 5), n(i2, 5)].concat(),
            // zone, offset, app; build, recorded_ns, event type, category, importance; is_ongoing
            "android_notification_events" => [head, n(i4, 3), n(i2, 5), vec![b]].concat(),
            // the stream frame with no zone (item 28): first and last occurrence, diagnostic_day, occurrence_count
            // (integer, M4, M11: it fills the 4 bytes after the date); build, three _ns, family, issue, http status,
            // error type; hold reason (capture_hold_reason NULL unless a capture is held: NULL on every row of the
            // benchmark's sample)
            "upload_diagnostics" => [head, n(ts, 2), vec![pg::DATE, i4], n(i2, 8), vec![Col::Null]].concat(),
            // two storage counters; zone, offset, font_scale real; build, recorded_ns, eleven settings; seven flags
            "android_settings_snapshots" => [head, n(i8, 2), n(i4, 2), vec![pg::REAL], n(i2, 13), n(b, 7)].concat(),
            // zone, offset, level, scale; build, recorded_ns, five codes and readings; is_low_power_mode
            "android_battery_readings" => [head, n(i4, 4), n(i2, 7), vec![b]].concat(),
            other => panic!("unknown record layout {other}"),
        };
        // PRIMARY KEY (stream_id, record_id) on every family
        (cols, vec![sid, pg::UUID])
    }

    /// The run driver's record frame (driver/capdrive.py), which every measured run loaded: predicting a run with
    /// it compares the page arithmetic on the tables the run actually built.
    fn driver_record_columns(&self, layout: &str, sid: Col) -> (Vec<Col>, Vec<Col>) {
        let frame = vec![pg::TIMESTAMPTZ, pg::INT8, pg::UUID, sid, pg::INT4, pg::INT2];
        match layout {
            "android_usage_events" => ([frame, vec![pg::INT4, pg::INT2, pg::INT4, pg::BOOL]].concat(), vec![sid, pg::UUID]),
            "ios_screen_time_captures" => (
                [frame, vec![pg::TIMESTAMPTZ, pg::TIMESTAMPTZ, pg::INT8, pg::UUID, pg::INT4, pg::INT4, pg::INT4, pg::INT4, Col::Null, Col::Null, Col::Null, Col::Null, Col::Null]].concat(),
                vec![sid, pg::UUID],
            ),
            "android_network_usage_buckets" => ([frame, vec![pg::TIMESTAMPTZ, pg::TIMESTAMPTZ, pg::INT8, pg::INT8, pg::INT4, pg::INT2]].concat(), vec![sid, pg::UUID]),
            "android_notification_events" => ([frame, vec![pg::INT4, pg::INT2, pg::INT2, pg::INT2, pg::BOOL]].concat(), vec![sid, pg::UUID]),
            "android_battery_readings" => ([frame, vec![pg::INT2; 7].into_iter().chain([Col::Null]).collect::<Vec<_>>()].concat(), vec![sid, pg::UUID]),
            "android_settings_snapshots" => ([frame, vec![pg::INT8, pg::INT8, pg::REAL], vec![pg::INT2; 11], vec![pg::BOOL; 7]].concat(), vec![sid, pg::UUID]),
            // PRIMARY KEY (device_id, diagnostic_day, module_family, issue_code, upload_id)
            "upload_diagnostics" => (
                vec![pg::TIMESTAMPTZ, pg::TIMESTAMPTZ, pg::INT8, pg::INT4, pg::DATE, pg::INT4, pg::INT2, pg::INT2, Col::Null, Col::Null, Col::Null],
                vec![pg::INT4, pg::DATE, pg::INT2, pg::INT2, pg::INT8],
            ),
            other => panic!("unknown record layout {other}"),
        }
    }

    /// Indexes beyond the primary key that PROPOSAL 5.2 gives a family: Screen Time's (stream_id,
    /// observation_start_at) for the newest-capture reads.
    fn record_family_indexes(&self, layout: &str) -> Vec<Vec<Col>> {
        let sid = if self.cfg.schema.stream_id == StreamIdType::Int8 { pg::INT8 } else { pg::INT4 };
        // the driver's tables have their primary keys only
        if self.cfg.run.as_ref().is_some_and(|r| r.record_frame == RecordFrame::Driver) {
            return vec![];
        }
        match layout {
            "ios_screen_time_captures" => vec![vec![sid, pg::TIMESTAMPTZ]],
            _ => vec![],
        }
    }

    /// Bytes of one class-B table for `rows` rows written by `streams` streams.
    fn record_table(&self, layout: &str, rows: f64, devices: f64, per_request: f64) -> TableBytes {
        let sid = if self.cfg.schema.stream_id == StreamIdType::Int8 { pg::INT8 } else { pg::INT4 };
        let (cols, key) = self.record_columns(layout);
        let (_, len) = pg::heap_tuple(&cols);
        let parts = 1.0;
        let hp = pg::heap_pages(&[pg::align(len, 8)], rows, 100);
        let foot = pg::align(len, 8) as f64 + 4.0;
        let (leaf, other) = self.grouped_btree(rows, pg::btree_item(&key), devices, 1.0, per_request, foot);
        let extra = self.cfg.schema.record_extra_indexes as f64;
        let (l2, o2) = self.grouped_btree(rows, pg::btree_item(&[sid, pg::TIMESTAMPTZ]), devices, 1.0, per_request, foot);
        // the family's own indexes; rows of one capture share Screen Time's key, so B-tree deduplication keeps it
        // small (RESULTS.md items 18, 21: 13.7 B/row); the simulation has no deduplication and counts it as distinct
        let fam = self.record_family_indexes(layout);
        let (mut lf, mut of) = (0.0, 0.0);
        for k in &fam {
            let (a, b2) = self.grouped_btree(rows, pg::btree_item(k), devices, 1.0, per_request, foot);
            lf += a;
            of += b2;
        }
        TableBytes {
            heap: hp * pg::BLCKSZ,
            maps: pg::map_pages(hp, true) * pg::BLCKSZ * parts,
            idx: (leaf + other + lf + of + extra * (l2 + o2)) * pg::BLCKSZ,
            // every PROPOSAL 5.2 column is fixed-width and a row is far below TOAST_TUPLE_THRESHOLD, so PostgreSQL
            // creates no TOAST table (heapam_relation_needs_toast_table); test `record_tables_have_no_varlena`
            toast_idx: 0.0,
            rows,
            index_entries: rows * (1.0 + extra + fam.len() as f64),
            heap_pages: hp,
            index_leaf_pages: leaf + lf + extra * l2,
            ..Default::default()
        }
    }

    /// Requests per device-day: one per family per upload interval (PROPOSAL 5.3: an uploads row carries one
    /// family), and a family with fewer rows than intervals sends only when it has a row (assumed).
    /// Sensor streams carried per Android device-day, summed over its sensor requests: a request carries every
    /// sensor whose bursts ended in its interval, and the write path locks, classifies and updates each stream it
    /// carries (PROPOSAL 5.1). Screen-window sensors ride every request of the window; an all-day sensor with b
    /// bursts a day rides the window's requests and min(1, b / intervals) of the others.
    fn sensor_streams_per_device_day(&self) -> f64 {
        let up = &self.cfg.upload;
        let per_day = 1440.0 / up.android_interval_min.max(1.0);
        let sens = self.sensors();
        let window = if sens.iter().any(|s| s.active_s < 86400.0) {
            (self.cfg.study.screen_on_hours.clamp(0.0, 24.0) * 60.0 / up.android_interval_min.max(1.0) + 1.0).min(per_day)
        } else {
            0.0
        };
        sens.iter().map(|s| {
            let w = window.min(s.bursts);
            if s.active_s >= 86400.0 { w + (per_day - window) * (s.bursts / per_day).min(1.0) } else { w }
        }).sum()
    }

    /// Sensor requests per Android device-day (the sensor part of uploads_per_device_day).
    fn sensor_uploads_per_device_day(&self) -> f64 {
        self.sensor_request_counts(&self.sensors()).0
    }

    /// Sensor requests per Android device-day, and per upload interval of the collection window, under PROPOSAL
    /// 10.4's limits (at most max_items_per_request bursts and max_request_bytes of message before deflate). Each
    /// kind of interval is split on its own: an interval of the collection window carries every window sensor's
    /// bursts plus the all-day sensors' share; an interval outside it carries only all-day sensors, and only when one
    /// of them has a burst there. Whole bursts are packed: a request holds as many mean-sized bursts as both limits
    /// allow. The run driver splits by items only, so a measured run is predicted that way.
    fn sensor_request_counts(&self, sens: &[SensorDay]) -> (f64, f64) {
        if sens.is_empty() {
            return (0.0, 0.0);
        }
        let up = &self.cfg.upload;
        let per_day = 1440.0 / up.android_interval_min.max(1.0);
        let window = if sens.iter().any(|s| s.active_s < 86400.0) {
            (self.cfg.study.screen_on_hours.clamp(0.0, 24.0) * 60.0 / up.android_interval_min.max(1.0) + 1.0).min(per_day)
        } else {
            0.0
        };
        // one burst's message before deflate (wire() is after it)
        let msg = |s: &SensorDay| self.wire(&s.profile, s.hz, s.n, s.values) / self.wire_deflate_ratio(&s.profile, s.hz).max(1e-9);
        let items = up.max_items_per_request.max(1) as f64;
        // the run driver splits by item count only (driver/capdrive.py); the server's limits are both
        let max_bytes = if self.cfg.run.is_some() { f64::INFINITY } else { up.max_request_bytes as f64 };
        // each sensor's bursts in one interval, packed in send order (pack_requests), not at their mean size
        let (mut win, mut out_list) = (Vec::new(), Vec::new());
        for s in sens {
            let m = msg(s);
            if s.active_s < 86400.0 {
                win.push((s.bursts / window.max(1.0), m));
            } else {
                let b = s.bursts / per_day;
                win.push((b, m));
                out_list.push((b, m));
            }
        }
        let split = |list| pack_requests(list, items, max_bytes);
        let win_split = if window > 0.0 { split(win.as_slice()) } else { 0.0 };
        let out_split = if window < per_day { split(out_list.as_slice()) } else { 0.0 };
        // Condition the displayed per-upload value after packing the original joint distribution.
        let (sending, expected) = if window > 0.0 { (&win, win_split) } else { (&out_list, out_split) };
        let p_empty_log: f64 = sending.iter().map(|&(n, _)| (-n.min(1.0)).ln_1p()).sum();
        let p_sending = -p_empty_log.exp_m1();
        let per_upload = if p_sending > 0.0 { expected / p_sending } else { 0.0 };
        (window * win_split + (per_day - window) * out_split, per_upload)
    }

    /// Readings per stored burst, weighted by readings (the burst size the codec's per-value cost is taken at).
    fn mean_burst_n(&self, sens: &[SensorDay]) -> f64 {
        let r: f64 = sens.iter().map(|s| s.readings).sum();
        if r > 0.0 { sens.iter().map(|s| s.readings * s.n).sum::<f64>() / r } else { 1500.0 }
    }

    /// pcodec encode or decode time per value at a burst of `n` readings: the codec probe's per-size medians
    /// (`cpu.pco_<what>_ns_per_value.n<N>`), interpolated in log(n) and held at the ends. The per-value cost falls with
    /// the burst size.
    /// (encode, decode) cost relative to pcodec's Rust rates, and the provenance of the ratio, for the configured
    /// layout and codec. S3a is raw packing; S1 and S2a carry no codec.
    fn codec_cpu_ratios(&self) -> (f64, f64, String) {
        let sch = &self.cfg.schema;
        let codec = match sch.sensor_layout {
            SensorLayout::S1 | SensorLayout::S2a => return (0.0, 0.0, "computed:no codec in this layout".into()),
            SensorLayout::S3a => "raw",
            _ => match sch.codec {
                Codec::Pcodec => return (1.0, 1.0, "codec pcodec: the Rust probe's rates".into()),
                Codec::Zstd19Plain => "zstd19_plain",
                Codec::Zstd3Shuffle => "zstd3_shuffle",
                Codec::Raw => "raw",
            },
        };
        let (e, d) = (format!("cpu.codec_ratio.{codec}.encode"), format!("cpu.codec_ratio.{codec}.decode"));
        (self.c(&e), self.c(&d), format!("{}; {}", self.tag(&e), self.tag(&d)))
    }

    fn pco_ns_per_value(&self, what: &str, n: f64) -> f64 {
        let pre = format!("cpu.pco_{what}_ns_per_value.n");
        let mut pts: Vec<(f64, f64)> = self.at.c.keys_with_prefix(&pre).filter_map(|k| k[pre.len()..].parse::<f64>().ok().map(|x| (x, self.c(k)))).collect();
        pts.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap());
        if pts.is_empty() {
            return self.c(&format!("cpu.pco_{what}_ns_per_value"));
        }
        let n = n.max(1.0);
        if n <= pts[0].0 {
            return pts[0].1;
        }
        if n >= pts[pts.len() - 1].0 {
            return pts[pts.len() - 1].1;
        }
        let i = pts.iter().position(|p| p.0 >= n).unwrap();
        let (a, b) = (pts[i - 1], pts[i]);
        let w = (n.ln() - a.0.ln()) / (b.0.ln() - a.0.ln());
        a.1 + (b.1 - a.1) * w
    }

    fn uploads_per_device_day(&self, platform: Platform) -> f64 {
        let up = &self.cfg.upload;
        let families = |p: Platform, per_day: f64| -> f64 {
            self.cfg.events.iter().filter(|e| e.on && (e.platform == p || e.platform == Platform::Any)).map(|e| e.rows_per_device_day.min(per_day)).sum()
        };
        match platform {
            Platform::Android => {
                let per_day = 1440.0 / up.android_interval_min.max(1.0);
                // a sensor request goes out only in an interval in which a burst ended: a collection window of H hours
                // a day spans H x 60 / interval + 1 upload times on average (assumed: one window a day; scattered
                // screen sessions give more, up to one per interval); a sensor that collects all day (on-change, or
                // no screen condition) with b bursts a day, evenly spread, adds the intervals outside the window that
                // hold one of its bursts
                self.sensor_uploads_per_device_day() + families(Platform::Android, per_day)
            }
            Platform::Ios => {
                let per_day = 1440.0 / up.ios_interval_min.max(1.0);
                families(Platform::Ios, per_day)
            }
            Platform::Any => 0.0,
        }
    }

    // ------------------------------------------------------------------------------------------- run

    fn run(&mut self) {
        let cfg = self.cfg;
        let st = &cfg.study;
        let sens = self.sensors();
        let da = self.devices_for(Platform::Android);
        let di = self.devices_for(Platform::Ios);
        let dall = da + di;
        let days = self.span_days();
        let readings_dd: f64 = sens.iter().map(|s| s.readings).sum();
        // the study collects sensor readings at all: readings_dd is per Android device-day, so a study without
        // Android devices has a nonzero rate and no readings (Neon and Sol, 90d6ef01: an iOS-only study printed
        // 49.2 kB and 247 MB "per reading", 8.87 repacks of an empty table and an infinite headroom)
        let sensing = readings_dd * da > 0.0;
        let bursts_dd: f64 = sens.iter().map(|s| s.bursts).sum();
        let payload_dd: f64 = sens.iter().map(|s| s.payload * s.bursts).sum();
        // streams collecting on a day, and every stream of the study (one stream_status row each)
        let streams = da * sens.len() as f64 + self.cfg.events.iter().filter(|e| e.on).map(|e| self.devices_for(e.platform)).sum::<f64>();
        let streams_total = streams / self.active_scale().max(1e-9);

        // ---------------- volume
        let sec = "Volume";
        self.out("readings_per_device_day", sec, "Sensor readings per Android device-day", Unit::Count, readings_dd, vec!["computed: Hz x burst s x bursts per day (PROPOSAL 3.1)".into()]);
        for s in &sens {
            self.out(format!("sensor.{}.readings_per_device_day", s.name), sec, format!("{} readings per Android device-day ({:.0} per burst)", s.name, s.n), Unit::Count, s.readings, vec!["computed".into()]);
        }
        self.out("bursts_per_device_day", sec, "Sensor burst rows per Android device-day", Unit::Count, bursts_dd, vec!["computed".into()]);
        self.out("readings_total", sec, "Sensor readings, whole study", Unit::Count, readings_dd * da * days, vec!["computed".into()]);
        let payload_per_reading = if readings_dd > 0.0 { payload_dd / readings_dd } else { 0.0 };
        let pprov: Vec<String> = sens.iter().map(|s| format!("{} {:.0} Hz n={:.0}: {}", s.name, s.hz, s.n, self.payload_prov(&s.profile, s.hz, s.n))).collect();
        self.out("payload_bytes_per_reading", sec, "Codec payload per reading", Unit::Bytes, payload_per_reading, pprov.clone());
        let (req_dd, req_window) = self.sensor_request_counts(&sens);
        // without Android devices these say what one Android device would send (no study rows come from them)
        let hyp = if da > 0.0 { "" } else { " (estimated for one Android device)" };
        self.out("upload.sensor_requests_per_upload", sec, format!("Requests per sensor upload in the collection window (PROPOSAL 10.4: at most max_items_per_request bursts and max_request_bytes before deflate){hyp}"), Unit::Count,
            req_window, vec!["computed: an interval's bursts and uncompressed message bytes against both limits, whole bursts packed".into()]);
        self.out("upload.sensor_requests_per_device_day", sec, format!("Sensor requests per Android device-day{hyp}"), Unit::Count,
            req_dd, vec!["computed: collection-window intervals and the intervals outside it that carry an all-day sensor's burst, each split against both limits".into()]);

        // ---------------- disk: tables
        let sec = "Disk: tables at the end of collection";
        let (sensor, sprov) = self.sensor_table(&sens, da, days);
        let sensor_total = sensor.total();
        self.out("disk.sensor.heap", sec, "Sensor table heap", Unit::Bytes, sensor.heap + sensor.maps, sprov.clone());
        self.out("disk.sensor.toast", sec, "Sensor table TOAST (+ its index)", Unit::Bytes, sensor.toast + sensor.toast_idx, sprov.clone());
        self.out("disk.sensor.indexes", sec, "Sensor table indexes", Unit::Bytes, sensor.idx, sprov.clone());
        // a study without sensor rows (no Android devices) keeps the empty partitions' schema overhead here, labelled so
        self.out("disk.sensor.total", sec, if sensing { "Sensor table total" } else { "Sensor table total (no sensor rows: the empty partitions' schema overhead)" },
            Unit::Bytes, sensor_total, sprov.clone());
        if sensing {
            self.out("disk.sensor.per_reading", sec, "Sensor bytes per reading", Unit::Bytes, sensor_total / (readings_dd * da * days).max(1.0), sprov.clone());
        }
        let mut records = TableBytes::default();
        let mut rec_files: Vec<Growing> = Vec::new();
        // PROPOSAL 5.2's shared rules set the record tables' reloption (as the sensor partitions'); their TOAST,
        // uploads and stream_days take the server's setting
        let rel_sf = cfg.postgres.autovacuum_vacuum_insert_scale_factor;
        let srv_sf = cfg.postgres.server_vacuum_insert_scale_factor;
        // each platform's share of the record bytes (a family both platforms send split by their devices)
        let (mut rec_android, mut rec_ios, mut rec_empty) = (0.0, 0.0, 0.0);
        let usage = self.inline.and_then(|f| f.usage.as_ref());
        let screen_time = self.inline.and_then(|f| f.screen_time.as_ref());
        let mut ids = TableBytes::default();
        let mut id_sources = Vec::new();
        let mut add_files = |t: &TableBytes, rows: f64| {
            rec_files.push(Growing { bytes: t.heap + t.maps, vacuumed: true, spread: false, rows_day: rows / days.max(1e-9), sf: rel_sf });
            // The record indexes lead with the stream or device, so inserts reach every segment.
            rec_files.push(Growing { bytes: t.idx, vacuumed: false, spread: true, rows_day: 0.0, sf: 0.0 });
        };
        for e in cfg.events.iter().filter(|e| e.on) {
            let rows = e.rows_per_device_day * self.devices_for(e.platform) * days;
            let (tb, provenance) = if let Some(held) = usage.filter(|_| e.layout == "android_usage_events") {
                let original = TableBytes::inline_relation(&held.client_record_ids, rows);
                self.out("disk.records.android_usage_ids", sec, "Of the original IDs, Android usage", Unit::Bytes, original.total(), vec![INLINE_SOURCE.into()]);
                if rows > 0.0 { rec_android += original.total(); } else { rec_empty += original.total(); }
                ids.add(&original);
                id_sources.push(INLINE_SOURCE.to_string());
                (TableBytes::inline_relation(&held.android_usage_events, rows), vec![INLINE_SOURCE.into()])
            } else if let Some(ios) = screen_time.filter(|_| e.layout == "ios_screen_time_captures") {
                let mut original = ios.project(rows, self.at.v, |r| &r.client_record_ids);
                // Mixed studies already charge the shared ID table's fixed TOAST page to Android.
                if usage.is_some() {
                    original.toast_idx = 0.0;
                }
                self.out("disk.records.ios_screen_time_ids", sec, "Of the original IDs, iOS Screen Time", Unit::Bytes, original.total(), vec![SCREEN_TIME_SOURCE.into()]);
                if rows > 0.0 { rec_ios += original.total(); } else { rec_empty += original.total(); }
                ids.add(&original);
                id_sources.push(SCREEN_TIME_SOURCE.to_string());
                (ios.project(rows, self.at.v, |r| &r.ios_screen_time_captures), vec![SCREEN_TIME_SOURCE.into()])
            } else {
                let b = self.rows_per_request(e.rows_per_device_day, e.platform, 24.0);
                (self.record_table(&e.layout, rows, self.devices_for(e.platform), b),
                 vec!["rule:pglayout on PROPOSAL 5.2 columns".into(), self.fill_grouped_tag()])
            };
            self.out(format!("disk.records.{}", e.layout), sec, format!("{} ({:.0} rows/device-day)", e.name, e.rows_per_device_day), Unit::Bytes, tb.total(),
                provenance);
            self.out(format!("rows.records.{}", e.layout), sec, format!("{}: rows stored ({:?} devices)", e.name, e.platform), Unit::Count, rows,
                vec!["computed:rows per device-day x the platform's devices x days".into()]);
            add_files(&tb, rows);
            let (a, i) = (self.devices_for(Platform::Android), self.devices_for(Platform::Ios));
            // a family with no rows is an empty table (its first pages and index roots): fixed overhead, not a
            // platform's data (Sol, 90d6ef01: an Android-only study put 16.4 kB on its zero iOS devices)
            match e.platform {
                _ if rows <= 0.0 => rec_empty += tb.total(),
                Platform::Android => rec_android += tb.total(),
                Platform::Ios => rec_ios += tb.total(),
                Platform::Any => {
                    let sa = if a + i > 0.0 { a / (a + i) } else { 0.0 };
                    rec_android += tb.total() * sa;
                    rec_ios += tb.total() * (1.0 - sa);
                }
            }
            records.add(&tb);
        }
        let mut rec_prov = vec![
            "rule:pglayout on PROPOSAL 5.2 columns (calc.py tables)".into(),
            self.fill_grouped_tag(),
            "assumed:participants' rates; the defaults are the dedicated server's mean rows per active device-day of each table's platform over the 30 days to 9 Dec (inventory/dedicated-rates-20261209.md; 19 Android and 8 iOS device-days on 6 dogfood and drill devices)".into(),
        ];
        if !id_sources.is_empty() {
            add_files(&ids, ids.rows);
            records.add(&ids);
            rec_prov.extend_from_slice(&id_sources);
            self.out("rows.records.client_record_ids", sec, "One original ID per modeled usage event or Screen Time capture", Unit::Count, ids.rows, id_sources.clone());
            self.out("disk.records.client_record_ids", sec, "Original client record IDs", Unit::Bytes, ids.total(), id_sources);
        }
        self.out("disk.records.total", sec, "Collected record tables (class B)", Unit::Bytes, records.total(), rec_prov.clone());
        self.out("disk.records.android", sec, format!("Of which from Android devices ({:.0})", self.devices_for(Platform::Android)), Unit::Bytes, rec_android, rec_prov.clone());
        self.out("disk.records.ios", sec, format!("Of which from iOS devices ({:.0})", self.devices_for(Platform::Ios)), Unit::Bytes, rec_ios, rec_prov.clone());
        if rec_empty > 0.0 {
            self.out("disk.records.empty", sec, "Of which empty tables (families with no devices in the study)", Unit::Bytes, rec_empty, rec_prov.clone());
        }
        // uploads, streams, stream_status, stream_days, lookups
        let uploads_rows = (self.uploads_per_device_day(Platform::Android) * da + self.uploads_per_device_day(Platform::Ios) * di) * days;
        let (_, ulen) = pg::heap_tuple(&[pg::TIMESTAMPTZ, pg::INT8, pg::INT4, pg::INT4, pg::INT4, pg::INT4, pg::INT4, pg::INT4, pg::INT4, pg::INT4, pg::INT4, pg::INT4, pg::INT2, pg::INT2]);
        let up_hp = pg::heap_pages(&[pg::align(ulen, 8)], uploads_rows, 100);
        let (ul1, uo1) = pg::btree_pages(uploads_rows, pg::btree_item(&[pg::INT8]), self.c("btree.leaf_fill.ascending"));
        let req = if dall > 0.0 { uploads_rows / dall / days.max(1e-9) / (1440.0 / cfg.upload.android_interval_min.max(1.0)) } else { 1.0 };
        let (ul2, uo2) = self.grouped_btree(uploads_rows, pg::btree_item(&[pg::INT4, pg::TIMESTAMPTZ]), dall, 1.0, req.max(1.0), pg::align(ulen, 8) as f64 + 4.0);
        let uploads_bytes = (up_hp + pg::map_pages(up_hp, true) + ul1 + uo1 + ul2 + uo2) * pg::BLCKSZ;
        self.out("disk.uploads", sec, "uploads table (one row per accepted request)", Unit::Bytes, uploads_bytes, vec!["rule:pglayout on PROPOSAL 5.3 columns".into(), "assumed:upload interval Android 15 min, iOS 60 min".into()]);
        let sd_rows = streams * days;
        // PROPOSAL 12 (P:1352): (stream_id, local_day) PK, record_count, burst_count, first and last recorded_at,
        // max_gap_seconds and five quality counts (types assumed: bigint record count, int4 counts); fillfactor 70
        let (_, sdlen) = pg::heap_tuple(&[pg::INT8, pg::DATE, pg::INT8, pg::INT4, pg::TIMESTAMPTZ, pg::TIMESTAMPTZ, pg::INT4, pg::INT4, pg::INT4, pg::INT4, pg::INT4, pg::INT4]);
        let sd_hp = pg::heap_pages(&[pg::align(sdlen, 8)], sd_rows, 70);
        let (sl, so) = self.grouped_btree(sd_rows, pg::btree_item(&[pg::INT8, pg::DATE]), dall, streams / dall.max(1.0), 1.0, pg::align(sdlen, 8) as f64 + 4.0);
        let lookup_rows = self.lookup_rows();
        let lookup_bytes = lookup_rows * self.c("rows.lookup_bytes_per_row");
        let small = (sd_hp + sl + so) * pg::BLCKSZ + streams_total * 200.0 + lookup_bytes + self.c("pg.empty_db_bytes");
        self.out("disk.small", sec, "stream_days, streams, stream_status, lookups, catalog", Unit::Bytes, small, vec![
            self.tag("pg.empty_db_bytes"), "input:events[].app_components".into(), self.tag("rows.lookup_bytes_per_row")]);
        // the interned apps alone (part of disk.small), so a sizing that prices them inside the record tables (calc.py)
        // can be compared on the same relations (Sol, 77a9714c)
        self.out("disk.lookups", sec, "Of the small tables, the interned apps (app_components)", Unit::Bytes, lookup_bytes, vec![
            "input:events[].app_components".into(), self.tag("rows.lookup_bytes_per_row")]);
        // dead space left by erasures in closed partitions (not reused until REPACK)
        let erased = st.erasures_per_month * days / 30.44;
        let (parts, _span) = self.partitions();
        let closed_share = if cfg.schema.partition == Partition::None { 0.0 } else { ((parts - 1.0) / parts).max(0.0) };
        let dead_share_max = cfg.maintenance.repack_dead_share;
        let participants_a = self.participants_for(Platform::Android);
        let per_participant = if participants_a > 0.0 { sensor_total / participants_a } else { 0.0 };
        // an erasure at a uniform time in the study finds on average half of that participant's data stored
        let dead = (erased * per_participant * closed_share * 0.5).min(dead_share_max * sensor_total * closed_share);
        self.out("disk.dead", sec, "Dead space from erasures (closed partitions, below the REPACK threshold)", Unit::Bytes, dead, vec![
            "computed: erasures x one participant's sensor bytes x closed share x half (erasure times uniform over the study); capped at the REPACK threshold".into()]);
        let db = sensor_total + records.total() + uploads_bytes + small + dead;
        self.db_bytes = db;
        self.out("disk.database", sec, "Database total", Unit::Bytes, db, vec!["sum".into()]);

        // ---------------- WAL
        let sec = "WAL and checkpoints";
        let h = self.c("wal.record_overhead");
        let per_upload = self.c("wal.per_upload_bytes");
        let wal_prov = vec![self.tag("wal.record_overhead"), self.tag("wal.per_upload_bytes")];
        // record data per sensor row: tuple without the 24-byte header; per index entry the index tuple
        let sensor_rows_dd = bursts_dd;
        let row_data = if sensor.rows > 0.0 { (sensor.heap_pages * pg::BLCKSZ * 0.97) / sensor.rows } else { 0.0 };
        let _ = row_data;
        let toast_chunks_per_row = if sensor.rows > 0.0 { sensor.toast_chunks / sensor.rows } else { 0.0 };
        let index_per_row = if sensor.rows > 0.0 { sensor.index_entries / sensor.rows } else { 0.0 };
        let (sens_wal_dd, _sens_records_dd) = match cfg.schema.sensor_layout {
            SensorLayout::S1 => {
                // each reading's heap record carries its row as the table has it (time, stream, one real per value of
                // the widest sensor, NULL past the sensor's own: a five-value sensor widens every row, as the heap
                // prices it), and one index record
                let rows = readings_dd;
                let sid = if cfg.schema.stream_id == StreamIdType::Int8 { pg::INT8 } else { pg::INT4 };
                let ncol = sens.iter().map(|s| s.values).max().unwrap_or(0).max(4);
                let data: f64 = sens.iter().map(|s| {
                    let mut cols = vec![pg::TIMESTAMPTZ, sid];
                    cols.extend((0..ncol).map(|i| if i < s.values { pg::REAL } else { Col::Null }));
                    s.readings * (pg::heap_tuple(&cols).1 as f64 - 23.0)
                }).sum::<f64>() / rows.max(1e-9);
                (rows * (h + data) + rows * (h + 24.0), rows * 2.0)
            }
            // a measured S6b run loads the day rows directly (driver/capdrive.py load_s6b, as RESULTS.md's S6b
            // did): one heap tuple, one index entry and the payload's TOAST chunks per stream-day, no burst rows
            SensorLayout::S6b if cfg.run.is_some() => {
                let day_rows = sens.len() as f64;
                let chunks = if sensor.rows > 0.0 { sensor.toast_chunks / sensor.rows } else { 0.0 };
                let (_, len) = pg::heap_tuple(&[pg::TIMESTAMPTZ, pg::TIMESTAMPTZ, pg::TIMESTAMPTZ, pg::INT4, pg::DATE, pg::INT4, Col::External]);
                (day_rows * (h + len as f64 - 23.0 + (h + 24.0) + chunks * (2.0 * h + 2008.0 + 16.0)), day_rows * (2.0 + 2.0 * chunks))
            }
            // S6b in service: bursts arrive as burst rows (their own tuple, index entry and TOAST chunks for the
            // bursts past the inline limit); the nightly rebuild below writes the day rows
            SensorLayout::S6b => {
                let mut bytes = 0.0;
                let mut recs = 0.0;
                for s in &sens {
                    let sp = self.payload_split(s);
                    let chunks = sp.share_ext * (sp.mean_ext / pg::TOAST_MAX_CHUNK as f64).ceil();
                    bytes += s.bursts * (h + self.burst_tuple_wal_bytes(s) + (h + 32.0) + chunks * (2.0 * h + 2008.0 + 16.0));
                    recs += s.bursts * (2.0 + 2.0 * chunks);
                }
                (bytes, recs)
            }
            _ => {
                let mean_tuple: f64 = if sensor_rows_dd > 0.0 {
                    sens.iter().map(|s| s.bursts * self.burst_tuple_wal_bytes(s)).sum::<f64>() / sensor_rows_dd
                } else {
                    0.0
                };
                // an index record carries its tuple and line pointer: the layout's own widths where tracked
                let idx_item = if sensor.index_item_bytes > 0.0 && sensor.index_entries > 0.0 { sensor.index_item_bytes / sensor.index_entries + 4.0 } else { 32.0 };
                let rec = sensor_rows_dd * (1.0 + index_per_row + 2.0 * toast_chunks_per_row);
                let bytes = sensor_rows_dd * (h + mean_tuple + index_per_row * (h + idx_item) + toast_chunks_per_row * (2.0 * h + 2008.0 + 16.0));
                (bytes, rec)
            }
        };
        let rec_rows_dd: f64 = cfg.events.iter().filter(|e| e.on).map(|e| e.rows_per_device_day * self.devices_for(e.platform)).sum::<f64>() / dall.max(1.0);
        let rec_wal_dd = rec_rows_dd * (2.0 * h + 80.0 + 32.0) + self.fk_locks_per_device_day() * (h + 8.0);
        let uploads_dd = (self.uploads_per_device_day(Platform::Android) * da + self.uploads_per_device_day(Platform::Ios) * di) / dall.max(1.0);
        // S6b: the nightly job writes every reading once more and deletes the burst rows
        let rebuild_dd = if cfg.schema.sensor_layout == SensorLayout::S6b && cfg.maintenance.day_row_rebuild && cfg.run.is_none() {
            sens.iter().map(|s| self.day_payload(&s.profile, s.hz, s.values) * s.readings).sum::<f64>() * 1.03 + bursts_dd * (h + 40.0)
        } else {
            0.0
        };
        let wal_no_fpi_day = (sens_wal_dd + rebuild_dd) * da + rec_wal_dd * dall + uploads_dd * dall * per_upload;
        let wal_label = |label: &str| match screen_time {
            Some(_) => format!("{label} (Screen Time write volume unsupported)"),
            None => label.to_owned(),
        };
        self.out("wal.records_total", "WAL and checkpoints", wal_label("WAL without full-page images, whole study"), Unit::Bytes, wal_no_fpi_day * days, wal_prov.clone());
        // FPIs: pages touched again after each checkpoint
        let pgc = &cfg.postgres;
        let ckpt_wal = pgc.max_wal_size_mb * MIB / (1.0 + pgc.checkpoint_completion_target);
        let comp = match pgc.wal_compression {
            WalCompression::Off => "off",
            WalCompression::Pglz => "pglz",
            WalCompression::Lz4 => "lz4",
            WalCompression::Zstd => "zstd",
        };
        let fpi_index = if comp == "off" { 1.0 } else { self.c(&format!("wal.fpi_ratio.{comp}.index")) };
        let fpi_heap = if comp == "off" { 1.0 } else { self.c(&format!("wal.fpi_ratio.{comp}.heap")) };
        // a page of codec payload (TOAST chunks, or payload kept inline in the sensor heap) barely compresses: its own
        // measured ratio. The sensor heap's ratio mixes it with the row headers' by the share of heap bytes that is
        // inline payload (bursts whose payload stays under toast_tuple_target)
        let fpi_payload = if comp == "off" { 1.0 } else { self.c(&format!("wal.fpi_ratio.{comp}.payload")) };
        let inline_payload: f64 = if matches!(cfg.schema.sensor_layout, SensorLayout::S4 | SensorLayout::S5) {
            sens.iter().map(|s| { let sp = self.payload_split(s); s.bursts * (1.0 - sp.share_ext) * sp.mean_in }).sum::<f64>() * da * days
        } else {
            0.0
        };
        let f_inline = if sensor.heap > 0.0 { (inline_payload / sensor.heap).clamp(0.0, 0.98) } else { 0.0 };
        let fpi_sensor_heap = f_inline * fpi_payload + (1.0 - f_inline) * fpi_heap;
        // inserts go to one open partition (receive time), partitioned or not
        let open_parts = 1.0;
        let pk_leaves_open = sensor.index_leaf_pages / parts.max(1.0);
        // pages touched per checkpoint interval: index insertion points, one heap/TOAST target page per relation,
        // uploads heap + indexes, stream_status and today's stream_days pages
        // the sensor indexes (primary key, and the retry index when present) lead with the stream: each interval
        // reaches every active stream's insertion leaf in each; every leaf split also rewrites the right sibling's
        // left link, an older page (one image per new leaf); late uploads land on older leaves of their streams;
        // and the splits reach the internal pages above. Item 98 by relation (bench/logs/mq98_ckpt.byrel.blk.json, 9 Dec):
        // per checkpoint of 167.6 MB, 1,578 leaf-insert, 602 split and 136 upper images for 600 streams, against
        // the 600 insertion leaves alone this counted before (Neon and Sol, 90d6ef01)
        let sensor_indexes = if sensor.index_entries > 0.0 && sensor.rows > 0.0 { (sensor.index_entries / sensor.rows).round().max(1.0) } else { 1.0 };
        let internal_open = ((sensor.idx / pg::BLCKSZ - sensor.index_leaf_pages).max(0.0) / parts.max(1.0)).max(1.0);
        // the sensor streams that insert in a checkpoint interval, sensor by sensor (only sensor streams reach the sensor
        // indexes; Sol, 77a9714c: the record streams had been counted too). A sensor with bursts spread over the day
        // (on change, or collecting all day) inserts in an interval with probability 1 - exp(-bursts in it). A
        // screen-on schedule sensor in service is taken to insert in every interval (an upper bound when a device's
        // screen time is spread over the day). A measured run's driver records every schedule sensor in one window a
        // day from 18:00 (screen_on_hours long), so only the intervals that overlap the window or its uploads reach
        // those sensors' leaves: (window + upload interval + interval) / day. Sensor primary-key images per interval and
        // stream in the runs with forced checkpoints (pg_walinspect): C10-zstd 0.05, V9 0.08, V10 0.16, V12 0.21,
        // where every stream in every interval gave 1
        let session_active_share = cfg.run.as_ref().and_then(|r| r.android_session_active_share).unwrap_or(1.0).clamp(0.0, 1.0);
        let insert_streams = |rounds_day: f64| -> f64 {
            if rounds_day <= 0.0 {
                return 0.0;
            }
            let per_iv = |b: f64| 1.0 - (-b / rounds_day).exp();
            sens.iter().map(|s| {
                let spread = s.active_s >= 86400.0 - 1.0;
                let share = if spread {
                    per_iv(s.bursts)
                } else if cfg.run.is_some() {
                    ((s.active_s + cfg.upload.android_interval_min.max(0.0) * 60.0 + 86400.0 / rounds_day) / 86400.0).min(1.0)
                } else {
                    1.0
                };
                da * share
            }).sum::<f64>() * st.peak_active_share.clamp(0.0, 1.0) * session_active_share
        };
        // the sensor indexes' pages a checkpoint interval images, by kind: (insertion leaves, split leaves, late
        // leaves, upper pages). sensor.index_leaf_pages already sums every sensor index's leaves (the primary key's and
        // the retry index's), so one index has 1 / sensor_indexes of them (Neon, 77a9714c: the insertion and late
        // terms had multiplied the sum by the index count again, up to four indexes' worth)
        let sensor_streams = sens.len() as f64 * da;
        // a leaf's used bytes (page header and special space, then its items) at the index's mean fill, and its
        // insertion leaf's, halfway between the right half a split leaves and a full page
        let head = (pg::PAGE_HEADER + 16) as f64;
        let used_ins_of = |used_old: f64| head + (pg::BTREE_USABLE as f64 + (pg::BLCKSZ - used_old)) / 2.0;
        // stored bytes over used bytes of an index's images under zstd: the primary key's (item 98) and the retry
        // index's, whose (stream_id, capture_seq) entries compress further (the service-cadence run: 0.29 against
        // the primary key's 0.47 there)
        let pk_ratio = if comp == "zstd" { self.c("wal.fpi_index_image_ratio.zstd") } else { 0.0 };
        let retry_ratio = if comp == "zstd" { self.c("wal.fpi_retry_index_image_ratio.zstd") } else { 0.0 };
        let ratio_of = |i: usize| if i == 1 { retry_ratio } else { pk_ratio };
        let index_page_image = if comp == "off" { pg::BLCKSZ * 0.95 } else { pg::BLCKSZ * fpi_index };
        let index_images = |rounds_day: f64| {
            if !sensing || rounds_day <= 0.0 || sensor.rows <= 0.0 {
                return ([0.0; 4], [(0.0, 0.0); 3]);
            }
            let streams_in = insert_streams(rounds_day);
            // a partition's leaves grow from none to the index's full leaf count over its life,
            // and while it has fewer leaves than streams the streams share them: the insertion leaves an interval
            // images average min(streams, leaves so far) over the partition's life (item 98 at the service's cadence,
            // weekly: 143, 267, 334, 525, then 600 primary-key leaf images in each week's intervals)
            let ramp = |l: f64| if l <= streams_in { l / 2.0 } else { streams_in * (1.0 - streams_in / (2.0 * l)) };
            // each index with its own leaves where the layout tracks them (the retry index's narrower entries fill
            // fewer leaves than the primary key's, so its streams share leaves longer)
            // and each index's insertion leaves at its own fill: the retry index's narrow entries split after the new
            // item and leave fuller older leaves, so emptier insertion leaves, than the primary key's
            let per_index = std::array::from_fn(|i| {
                let leaves = sensor.index_leaves_each.get(i).copied().unwrap_or(if i == 0 { sensor.index_leaf_pages } else { 0.0 });
                if leaves <= 0.0 {
                    return (0.0, 0.0, 0.0, 0.0);
                }
                let insertions = ramp((leaves / parts.max(1.0)).max(1.0));
                let (ins_price, old_price) = if comp == "zstd" {
                    let bytes = sensor.index_items_each.get(i).copied().unwrap_or(sensor.index_item_bytes);
                    if bytes > 0.0 {
                        let used_old = (head + bytes / leaves.max(1.0)).min(pg::BLCKSZ);
                        (ratio_of(i) * used_ins_of(used_old), ratio_of(i) * used_old)
                    } else {
                        (index_page_image, index_page_image)
                    }
                } else {
                    (index_page_image, index_page_image)
                };
                (insertions, leaves, ins_price, old_price)
            });
            let insertion: f64 = per_index.iter().map(|x| x.0).sum();
            // a split images the page to the right of the stream's insertion leaf (its left link changes), once an
            // interval: one image for each stream whose insertion leaf splits, at most the new leaves (item 98: 602 a
            // checkpoint at 150 a burst, where every stream splits each interval, 140 at 1,500, where a quarter do)
            let new_leaves = sensor.index_leaf_pages / days.max(1e-9) / rounds_day;
            let split = (streams_in * sensor_indexes).min(new_leaves);
            // late bursts land on their stream's leaves of the last late_max_uploads uploads, not anywhere in the
            // partition (Neon, 77a9714c). A late row h seconds late lands h x rho rows back in its stream (rho the
            // stream's rows a second); it images an older leaf only if that is behind both the rows written since the
            // checkpoint (q, up to the interval's rows) and the insertion leaf's own rows at the checkpoint (f, up to a
            // leaf's): p_old = P(h rho - q - f > 0), h, q and f uniform. The older leaves in reach are the window's,
            // w = window x rho / rows a leaf per stream, and a stream's late rows reach w (1 - exp(-n / w)) of them
            // (item 98: about 980 a checkpoint at 150 a burst, none beyond the insertion leaves at 1,500)
            let late_rows = cfg.upload.late_share.clamp(0.0, 1.0) * sensor.rows / days.max(1e-9) / rounds_day * sensor_indexes;
            let window_s = cfg.upload.late_max_uploads.max(1.0) * cfg.upload.android_interval_min.max(1.0) * 60.0;
            let rho = sensor.rows / days.max(1e-9) / 86400.0 / sensor_streams.max(1.0);
            let per_leaf = sensor.rows * sensor_indexes / sensor.index_leaf_pages.max(1.0);
            let (span_w, span_q) = (window_s * rho, 86400.0 / rounds_day * rho);
            let p_old = {
                const N: usize = 24;
                let mut hit = 0usize;
                for i in 0..N {
                    for j in 0..N {
                        for k in 0..N {
                            let (h, q, f) = ((i as f64 + 0.5) / N as f64 * span_w, (j as f64 + 0.5) / N as f64 * span_q, (k as f64 + 0.5) / N as f64 * per_leaf);
                            if h - q - f > 0.0 {
                                hit += 1;
                            }
                        }
                    }
                }
                hit as f64 / (N * N * N) as f64
            };
            let pool = (sensor_streams * sensor_indexes * span_w / per_leaf.max(1e-9)).min(pk_leaves_open.max(1.0));
            let late = if pool > 0.0 { pool * (1.0 - (-late_rows * p_old / pool).exp()) } else { 0.0 };
            // the internal pages above the split leaves
            let upper = internal_open * (1.0 - (-split / internal_open).exp());
            // Splits and late arrivals are distributed by leaf count; upper images follow insertion leaves.
            let leaf_total: f64 = per_index.iter().map(|x| x.1).sum();
            let amounts = per_index.map(|(ins, leaves, ins_price, old_price)| {
                let older = (split + late) * leaves / leaf_total.max(f64::MIN_POSITIVE);
                let recent = ins + upper * ins / insertion.max(f64::MIN_POSITIVE);
                ((recent + older) * open_parts, (recent * ins_price + older * old_price) * open_parts)
            });
            ([insertion * open_parts, split * open_parts, late * open_parts, upper * open_parts], amounts)
        };
        let record_index = cfg.events.iter().filter(|e| e.on).map(|e| self.devices_for(e.platform)).sum::<f64>().min(records.index_leaf_pages.max(1.0));
        // pages every interval touches (insertion targets of each heap, the uploads indexes' right edges), and pages
        // that depend on which streams uploaded: index leaves, stream_status and stream_days pages. The second set is
        // bounded by the uploads in the interval times the pages one upload dirties (wal.fpi_pages_per_upload).
        // the sensor heap and its TOAST: pages from before the checkpoint that the interval's inserts reach through
        // the free space map (simulated on the insert pattern); the other heaps (records, uploads, catalog) take
        // their rows at one target page each
        // (no sensor heap target page, and no sensor page touched at all, in a study without sensor rows: Sol, 77a9714c)
        let shared_heap = if sensing { open_parts } else { 0.0 } + cfg.events.iter().filter(|e| e.on).count() as f64 + 3.0;
        let sensor_rows_day_all = sensor.rows / days.max(1e-9);
        let chunks_per_row = if sensor.rows > 0.0 { sensor.toast_chunks / sensor.rows } else { 0.0 };
        let sensor_touched = |rounds_day: f64| -> f64 {
            if !sensing {
                return 0.0;
            }
            let rows_iv = sensor_rows_day_all / rounds_day.max(1e-9);
            let heap = if sensor.heap_pattern.is_empty() { 1.0 } else { pg::heap_pages_touched_per_interval(&sensor.heap_pattern, rows_iv, sensor.fillfactor).max(1.0) };
            let toast = if sensor.chunk_pattern.is_empty() || chunks_per_row == 0.0 { 0.0 } else { pg::heap_pages_touched_per_interval(&sensor.chunk_pattern, rows_iv * chunks_per_row, 100).max(1.0) };
            // the simulation's free-space search takes the best-fitting gap anywhere; PostgreSQL's searches from the
            // map's next slot onward and reaches fewer pages from before the checkpoint: measured images / simulated
            // pages on the calibration runs with forced checkpoints (wal.fsm_reuse.*)
            let (heap, toast) = (heap * self.c("wal.fsm_reuse.heap"), toast * self.c("wal.fsm_reuse.toast"));
            // image bytes, in page sizes
            (heap * fpi_sensor_heap + toast * fpi_payload) * open_parts
        };
        let uploads_day_all = uploads_dd * dall;
        let p_up = self.c("wal.fpi_pages_per_upload");
        // the pages that depend on which streams and devices uploaded (record index leaves, stream_status and
        // stream_days pages) are bounded by the uploads in the interval x wal.fpi_pages_per_upload; the sensor indexes'
        // pages are counted from the rows (an upload carries several streams' bursts, each to its own leaf)
        // As with the late rows and the upper pages, the distinct pages n touches reach out of L pages are
        // L (1 - exp(-n / L)), not min(L, n): V10 and V12 (121 and 100 uploads an interval) imaged 0.45 and 0.31
        // record-index pages per upload where the C runs (40 an interval) imaged 0.6-0.8
        let upload_bound = |rounds_day: f64| {
            let l = (record_index + (streams / 60.0).ceil() + (streams / 80.0).ceil()).max(1.0);
            l * (1.0 - (-(uploads_day_all / rounds_day.max(1e-9) * p_up) / l).exp())
        };
        // the sensor indexes' images under zstd: the page's used bytes (pd_lower + the space after pd_upper) times
        // wal.fpi_index_image_ratio.zstd, item 98's stored bytes over used bytes at 150 a burst (pg_get_wal_block_info's
        // restored images: 0.427, alike from 1 kB to 8 kB used; the 1,500 run's 0.477 is its high end). A leaf's used
        // bytes follow from the model's own fill: an older leaf (split, or reached by a late row) holds the
        // partition's mean, sensor.index_item_bytes / its leaves; a stream's insertion leaf, and the upper page above
        // it, are taken halfway between the right half a split leaves and a full page (Sol and Neon, 77a9714c: one
        // 2,043 B price from the 150 run underpriced the 1,500 run's images, 2,735 B, by 25%: its images are mostly
        // insertion leaves, three quarters full, where the 150 run's are mostly older half-full leaves). The other
        // indexes at their measured ratio of a page (wal.fpi_ratio.<comp>.index), and the sensor indexes too under
        // lz4 and pglz and in layouts that do not track their items. Uncompressed, an image is the page less its hole
        let sensor_index_bytes = |rounds_day| index_images(rounds_day).1.iter().map(|x| x.1).sum::<f64>();
        let index_image_bytes = |rounds_day: f64| sensor_index_bytes(rounds_day) + upload_bound(rounds_day) * index_page_image;
        // without compression an image is the page less its hole; interned-app pages are full
        let lookup_page = if comp == "off" { pg::BLCKSZ } else { self.c(&format!("wal.fpi_lookup_page_bytes.{comp}")) };
        let fpi_for = |rounds_day: f64| -> f64 {
            if !pgc.full_page_writes || rounds_day <= 0.0 {
                return 0.0;
            }
            (shared_heap * fpi_heap + sensor_touched(rounds_day)) * pg::BLCKSZ + index_image_bytes(rounds_day) + self.lookup_pages_touched(86400.0 / rounds_day) * lookup_page
        };
        let mut fpi_bytes_per_ckpt = 0.0;
        let mut wal_day = wal_no_fpi_day;
        let mut ckpts_day = 86400.0 / pgc.checkpoint_timeout_s;
        let span = cfg.run.as_ref().map(|r| r.load_wall_s).filter(|s| *s > 0.0);
        // a measured run starts from a CHECKPOINT, so its first touch of every page already counts once
        let mut fpi_rounds_day = 0.0;
        // a measured run starts from a CHECKPOINT on a database whose pages it mostly creates: pages created after a
        // checkpoint log no image, so its first round is the pages that existed before it and that the load
        // modifies, the interned apps its FK checks lock (over the whole load) and the catalog and statistics pages
        // the DDL left without hint bits (wal.run_start_bytes; pg_walinspect per relation in result.json)
        let run_start = match span {
            Some(_) if pgc.full_page_writes => self.lookup_pages_touched(86400.0 * days) * lookup_page + self.c("wal.run_start_bytes"),
            _ => 0.0,
        };
        // Freezing (RESULTS.md MEASURE 10, 777.6 M readings under PROPOSAL 12's settings): the first vacuum to reach a
        // page after a checkpoint that followed the page's creation logs one full image of it, under either
        // vacuum_freeze_min_age in MEASURE 10's runs (with the default it still froze 802,857 of 811,915 pages, because
        // PostgreSQL freezes a page whose image it is writing anyway). Item 98 found repeated images of 0.3% of
        // main-fork sensor heap blocks at both burst sizes without a preliminary full scan. The earlier count scan
        // set hint bits before vacuuming (77a9714c). In service whether a page is
        // imaged depends on the order of its creation, the checkpoints and its insert vacuum (below). A measured run starts from a
        // CHECKPOINT on pages it creates: only pages created before an in-load checkpoint and reached by an in-load
        // autovacuum are imaged. Which relations autovacuum reached is the run's record (run conditions vacuumed_heap
        // and vacuumed_toast); when each ran is recorded from 9 Dec (vacuum_at_heap, vacuum_at_toast), and for earlier runs the model
        // takes the expectation over autovacuum's naptime phase, which the server's start sets: one wake at a uniform
        // time in a load shorter than the naptime, otherwise the last wake uniform over the final naptime. TOAST pages
        // hold the codec's payload, which does not compress (wal.fpi_ratio.<comp>.payload); the sensor heap's pages mix
        // inline payload and row headers (fpi_sensor_heap); the record heaps compress as wal.fpi_ratio.<comp>.heap.
        // In service a page is imaged when a checkpoint falls between its creation and its insert vacuum
        // (freeze_imaged_share, relation by relation: each sensor partition's heap and its TOAST at their reloptions,
        // with the partition job's close vacuum; each record table's heap at its own size, rows and reloption, with
        // no close vacuum), at the checkpoints a day of the study. MEASURE 10's +0.9% and -3.0% check the images of one
        // vacuum order (a whole load, autovacuum, a checkpoint, VACUUM, VACUUM (FREEZE)) against all the WAL its vacuum
        // phases wrote, not this cadence
        let part_days = self.partition_days();
        let closed = self.closed_days(days);
        let first = if closed > 0.0 { (part_days - self.partition_phase_days().clamp(0.0, part_days)).min(closed) } else { 0.0 };
        let growth_span = days.max(1e-9);
        let freeze_service = |ckpts_day: f64| -> f64 {
            let per_ckpt = |bytes: f64| if ckpts_day > 0.0 { bytes / growth_span / ckpts_day } else { 0.0 };
            let sensor_freeze = |bytes: f64, rows: f64, sf: f64| {
                let t0 = 1000.0 * bytes / rows.max(1.0);
                let imaged = |length, close| {
                    length * freeze_imaged_share(bytes / growth_span * length, t0, sf, per_ckpt(bytes), close)
                };
                let full = if closed > first { (closed - first) / part_days * imaged(part_days, true) } else { 0.0 };
                bytes / growth_span * (imaged(first, true) + full + imaged(days - closed, false))
            };
            let rel_sf = pgc.autovacuum_vacuum_insert_scale_factor.max(0.0);
            let toast_sf = pgc.toast_vacuum_insert_scale_factor.max(0.0);
            let heap_freeze = sensor_freeze(sensor.heap, sensor.rows, rel_sf);
            let toast_freeze = sensor_freeze(sensor.toast, sensor.toast_chunks, toast_sf);
            let rec: f64 = rec_files.iter().filter(|r| r.vacuumed && r.bytes > 0.0 && r.rows_day > 0.0).map(|r| {
                let t0 = 1000.0 * r.bytes / (r.rows_day * days.max(1e-9));
                r.bytes * freeze_imaged_share(r.bytes, t0, r.sf, per_ckpt(r.bytes), false)
            }).sum();
            heap_freeze * fpi_sensor_heap + rec * fpi_heap + toast_freeze * fpi_payload
        };
        let freeze_for = |in_load_ckpts: f64| -> f64 {
            if !pgc.full_page_writes {
                return 0.0;
            }
            let Some(r) = cfg.run.as_ref() else { return freeze_service(in_load_ckpts / days.max(1e-9)) };
            let n = r.partitions.max(1) as usize;
            let tot: f64 = r.partition_rows.iter().sum();
            let w = |p: usize| if r.partition_rows.len() == n && tot > 0.0 { r.partition_rows[p] / tot } else { 1.0 / n as f64 };
            // the share of the load's pages created before the last checkpoint ahead of the vacuum; the load's
            // checkpoints fall evenly through it (forced ones by uploads, the rest by WAL volume)
            let k1 = in_load_ckpts.max(0.0).floor() + 1.0;
            let imaged = |f: f64| (f * k1).floor() / k1;
            let expected = {
                let lo = if r.load_wall_s > AUTOVACUUM_NAPTIME_S { 1.0 - AUTOVACUUM_NAPTIME_S / r.load_wall_s } else { 0.0 };
                (0..1000).map(|i| imaged(lo + (1.0 - lo) * (i as f64 + 0.5) / 1000.0)).sum::<f64>() / 1000.0
            };
            // each relation's own vacuum time where the run recorded it
            let share = |at: &[Option<f64>], p: usize| at.get(p).copied().flatten().map(imaged).unwrap_or(expected);
            (0..n).map(|p| {
                let h = if r.vacuumed_heap.get(p).copied().unwrap_or(false) { sensor.heap * fpi_sensor_heap * share(&r.vacuum_at_heap, p) } else { 0.0 };
                let t = if r.vacuumed_toast.get(p).copied().unwrap_or(false) { sensor.toast * fpi_payload * share(&r.vacuum_at_toast, p) } else { 0.0 };
                w(p) * (h + t)
            }).sum::<f64>()
        };
        let mut freeze_fpi = freeze_for(0.0);
        for _ in 0..3 {
            ckpts_day = match span {
                // a measured run: checkpoints during its wall time (time or WAL triggered, plus forced ones), per
                // "day" of data it loaded
                Some(w) => {
                    let r = cfg.run.as_ref().unwrap();
                    // only the first client session issues them, after every forced_checkpoint_every of its own
                    // uploads; it loads the devices whose index is a multiple of the sessions, ceil(devices /
                    // sessions) of them (V10: 6 of 12, 120 checkpoints; V12: 4 of 10, 101)
                    let n_dev = (cfg.study.android_devices + cfg.study.ios_devices).max(1) as f64;
                    let first = (n_dev / r.clients.max(1) as f64).ceil() / n_dev;
                    // the session's own count when the run recorded it: Android and iOS devices upload different
                    // counts, so a mixed run's first session is not ceil(devices / sessions) / devices of them
                    let own = if r.first_session_uploads > 0.0 { r.first_session_uploads } else { r.statements * first };
                    let forced = if r.forced_checkpoint_every > 0 { (own / r.forced_checkpoint_every as f64).floor() } else { 0.0 };
                    ((w / pgc.checkpoint_timeout_s).floor().max((wal_day * days / ckpt_wal).floor()) + forced) / days.max(1e-9)
                }
                None => (86400.0 / pgc.checkpoint_timeout_s).max(wal_day / ckpt_wal),
            };
            fpi_rounds_day = ckpts_day;
            fpi_bytes_per_ckpt = fpi_for(fpi_rounds_day);
            freeze_fpi = freeze_for(ckpts_day * days);
            wal_day = wal_no_fpi_day + fpi_rounds_day * fpi_bytes_per_ckpt + (run_start + freeze_fpi) / days.max(1e-9);
        }
        // the images' parts over the study (validation diagnosis; the report hides internal.*)
        {
            let r = fpi_rounds_day * days;
            let rows_iv = sensor_rows_day_all / fpi_rounds_day.max(1e-9);
            let heap_pages = if !sensing || sensor.heap_pattern.is_empty() || fpi_rounds_day <= 0.0 { 0.0 } else { pg::heap_pages_touched_per_interval(&sensor.heap_pattern, rows_iv, sensor.fillfactor).max(1.0) * self.c("wal.fsm_reuse.heap") };
            let toast_pages = if !sensing || sensor.chunk_pattern.is_empty() || chunks_per_row == 0.0 || fpi_rounds_day <= 0.0 { 0.0 } else { pg::heap_pages_touched_per_interval(&sensor.chunk_pattern, rows_iv * chunks_per_row, 100).max(1.0) * self.c("wal.fsm_reuse.toast") };
            let (kind, idx) = index_images(fpi_rounds_day);

            for (k, v) in [
                ("sensor_heap", r * heap_pages * fpi_sensor_heap * pg::BLCKSZ * open_parts),
                ("sensor_toast", r * toast_pages * fpi_payload * pg::BLCKSZ * open_parts),
                ("shared_heaps", r * shared_heap * fpi_heap * pg::BLCKSZ),
                ("indexes_and_streams", if fpi_rounds_day > 0.0 { r * index_image_bytes(fpi_rounds_day) } else { 0.0 }),
                // the sensor indexes' part of it, images and bytes, for the component checks (Sol, 77a9714c)
                ("sensor_index", r * idx.iter().map(|x| x.1).sum::<f64>()),
                ("sensor_index_images", r * kind.iter().sum::<f64>()),
                ("sensor_pk", r * idx[0].1),
                ("sensor_pk_images", r * idx[0].0),
                ("sensor_retry", r * idx[1].1),
                ("sensor_retry_images", r * idx[1].0),
                ("sensor_uuid", r * idx[2].1),
                ("sensor_uuid_images", r * idx[2].0),
                ("sensor_index_insertion_images", r * kind[0]),
                ("sensor_index_split_images", r * kind[1]),
                ("sensor_index_late_images", r * kind[2]),
                ("sensor_index_upper_images", r * kind[3]),
                ("lookups", if fpi_rounds_day > 0.0 { r * self.lookup_pages_touched(86400.0 / fpi_rounds_day) * lookup_page } else { 0.0 }),
                ("run_start", run_start),
                ("freeze", freeze_fpi),
                // every sensor and record page imaged once: a vacuum after the whole load and a checkpoint (the
                // benchmark's order in MEASURE 10)
                ("freeze_all_pages", if pgc.full_page_writes { sensor.heap * fpi_sensor_heap + records.heap * fpi_heap + sensor.toast * fpi_payload } else { 0.0 }),
            ] {
                let unit = if k.ends_with("_images") { Unit::Count } else { Unit::Bytes };
                self.out(format!("internal.fpi.{k}"), "Internal", format!("full-page images: {k}"), unit, v, vec![]);
            }
        }
        let mut wprov = wal_prov.clone();
        wprov.push(self.tag("wal.fpi_pages_per_upload"));
        wprov.push(format!("wal.fpi_ratio.{comp}: {}", if comp == "off" { "page size".into() } else { self.tag(&format!("wal.fpi_ratio.{comp}.index")) }));
        if comp != "off" {
            wprov.push(format!("wal.fpi_ratio.{comp}.payload: {}; sensor heap pages {:.0}% inline payload, imaged at {:.2} of a page", self.tag(&format!("wal.fpi_ratio.{comp}.payload")), 100.0 * f_inline, fpi_sensor_heap));
        }
        if comp == "zstd" && pgc.full_page_writes && sensor.index_item_bytes > 0.0 {
            wprov.push(format!("fit: primary-key index image price uses {:.3} times the page's used bytes; {}", ratio_of(0), self.tag("wal.fpi_index_image_ratio.zstd")));
            if sensor.index_leaves_each.get(1).is_some_and(|&l| l > 0.0) {
                wprov.push(format!("fit: retry index image price uses {:.3} times the page's used bytes; {}", ratio_of(1), self.tag("wal.fpi_retry_index_image_ratio.zstd")));
            }
        }
        self.out("wal.per_day", sec, wal_label("WAL written per day of collection"), Unit::BytesPerDay, wal_day, wprov.clone());
        self.out("wal.total", sec, wal_label("WAL written over the study"), Unit::Bytes, wal_day * days, wprov.clone());
        if sensing {
            self.out("wal.per_reading", sec, wal_label("WAL per reading"), Unit::Bytes, wal_day / (readings_dd * da).max(1.0), wprov.clone());
        }
        if comp != "off" {
            wprov.push(self.tag(&format!("wal.fpi_lookup_page_bytes.{comp}")));
        }
        if span.is_some() {
            wprov.push(self.tag("wal.run_start_bytes"));
        }
        wprov.push("rule: a checkpoint between page creation and vacuum makes new heap and TOAST pages eligible for a full-page image. See MEASURE 10 and item 98's same-block overlap checks.".into());
        self.out("wal.fpi_per_day", sec, wal_label("Of which full-page images"), Unit::BytesPerDay, fpi_rounds_day * fpi_bytes_per_ckpt + (run_start + freeze_fpi) / days.max(1e-9), wprov.clone());
        self.out("wal.fpi_total", sec, wal_label("Full-page images over the study"), Unit::Bytes, fpi_rounds_day * fpi_bytes_per_ckpt * days + run_start + freeze_fpi, wprov.clone());
        self.out("wal.checkpoints_per_day", sec, wal_label("Checkpoints per day"), Unit::Count, ckpts_day, vec!["rule: max(86400/checkpoint_timeout, WAL/(max_wal_size/(1+completion_target)))".into()]);
        // The insert LSN deltas already include full-page images. Keep them outside the generic WAL accounting.
        if let Some(ios) = screen_time && let Some(bytes) = ios.insert_wal(cfg) {
            self.out("wal.ios_screen_time_insert_total", sec, "Separate PG19 comparison, cumulative WAL for Screen Time and original ID inserts", Unit::Bytes, bytes, vec![
                "inputs/bench/logs/ios-screen-time.json: interpolate bytes per row by device count between 10 and 200 devices over 30 days".into(),
                "Synthetic daily batches with fixture checkpoint settings. Excludes setup, uploads and commits. This point estimate does not measure disk occupancy or change the study totals.".into(),
            ]);
            let devices = f64::from(cfg.study.ios_devices);
            if devices >= 50.0 && cfg.backup.engine == BackupEngine::PgdumpRestic {
                let low = &ios.backup_wal_50x30;
                let high = &ios.backup_wal_200x30;
                let weight = (devices - 50.0) / 150.0;
                let per_device = (1.0 - weight) * low.bytes as f64 / 50.0 + weight * high.bytes as f64 / 200.0;
                self.out("wal.ios_screen_time_backup_total", sec, "Separate PG19 comparison, cumulative WAL for one Screen Time restic backup and verification", Unit::Bytes, (devices * per_device).round(), vec![
                    format!("Interpolate WAL per device between {} and {}.", low.source, high.source),
                    "One encrypted fixture backup and verification after 30 days. Excluded from study totals and disk space requirements.".into(),
                ]);
            }
        }
        let wal_rate_s = match span {
            Some(w) => wal_day * days / w,
            None => wal_day / 86400.0 * if st.screen_on_only { 24.0 / st.screen_on_hours.max(0.5) * st.peak_active_share } else { 1.0 },
        };
        let cycle = (wal_rate_s * pgc.checkpoint_timeout_s).min(ckpt_wal);
        // segments exist only once written: a study (or run) that writes less WAL than min_wal_size never reaches it
        let written = wal_day * days + 2.0 * WAL_SEG;
        let pg_wal = match cfg.run.as_ref() {
            // a measured run holds a physical slot over its load (for pg_walinspect), so every segment it wrote stays,
            // plus the open one and the next, whatever min_wal_size is (V11: 620.8 MB with a 512 MiB minimum)
            Some(_) => (((wal_day * days) / WAL_SEG).ceil() + 2.0).max(3.0) * WAL_SEG,
            None => (cycle * (2.0 + pgc.checkpoint_completion_target) + 2.0 * WAL_SEG).max(pgc.min_wal_size_mb * MIB).min(written),
        };
        self.out("disk.pg_wal", "Disk: data disk", wal_label("pg_wal at the busiest hour"), Unit::Bytes, pg_wal, vec!["rule: WAL of (2 + completion target) checkpoint cycles, at least min_wal_size".into()]);

        // ---------------- disk: data disk
        let sec = "Disk: data disk";
        // a measured run says which partition it repacked; otherwise the largest closed partition
        // a study without sensor rows has nothing to repack: no reserve, guard or repack time (Sol, 77a9714c)
        let largest_part = cfg.run.as_ref().map(|r| r.repack_partition_bytes).filter(|b| *b > 0.0)
            .unwrap_or(if sensing { sensor_total * self.largest_partition_share() } else { 0.0 });
        let largest_index = sensor.idx / parts.max(1.0);
        let temp = (largest_index - pgc.maintenance_work_mem_mb * MIB).max(0.0) * self.c("maint.sort_temp_factor");
        self.out("disk.temp", sec, "Temp files (largest index sort beyond maintenance_work_mem)", Unit::Bytes, temp, vec![self.tag("maint.sort_temp_factor")]);
        // REPACK writes a copy of the live rows: after one erasure in a measured run, otherwise at the REPACK threshold
        let dead = match cfg.run.as_ref().filter(|r| r.repack_partition_bytes > 0.0) {
            Some(_) => 1.0 / da.max(1.0),
            None => cfg.maintenance.repack_dead_share,
        };
        let live_copy = largest_part * (1.0 - dead);
        let (reserve, repack_wal, rprov) = match cfg.maintenance.repack_tool {
            // pg_repack: a copy plus its indexes and log table at its peak (measured as extra disk / copy); its WAL
            // goes through pg_wal (recycled at checkpoints, inside disk.pg_wal) and to the archive
            RepackTool::PgRepack => {
                let wal = live_copy * self.c("maint.pg_repack_wal_per_byte");
                (live_copy * self.c("maint.pg_repack_extra_per_byte"), wal,
                    vec![self.tag("maint.pg_repack_extra_per_byte"), self.tag("maint.pg_repack_wal_per_byte"), "rule: the pg_repack client writes a full copy; no replication slot".into()])
            }
            RepackTool::RepackConcurrently => {
                let wal = live_copy * self.c("maint.repack_wal_per_byte");
                (live_copy + wal.min(pgc.max_slot_wal_keep_size_mb * MIB), wal,
                    vec![self.tag("maint.repack_wal_per_byte"), "rule: REPACK (CONCURRENTLY) writes a full copy and holds a replication slot".into()])
            }
        };
        // no sensor partition, no repack and no copy to reserve (Neon and Sol, 77a9714c: an all-iOS study reported one
        // for its empty table)
        if largest_part > 0.0 {
            self.out("disk.repack_reserve", sec, "Repack reserve (largest partition's copy at its peak)", Unit::Bytes, reserve, rprov.clone());
        }
        // PROPOSAL 12's guard for the post-erasure REPACK is a policy on the partition's size before the rewrite:
        // free data disk >= 0.9 x the partition without a WAL archive (A, A + B), 2.7 x under a WAL archive
        // (pgBackRest, option C), and 1.8 x free at each backup location under it. The multipliers are the measured
        // per-byte factors (RESULTS.md items 38, 39: 1.027 extra disk and 1.978 WAL per byte of the rewritten copy) on
        // a partition 10% dead, rounded; they are applied to the whole partition whatever the erasure trigger
        // (maintenance.repack_dead_share), so a higher trigger does not lower the guard (Sol, db279ed1). The
        // measured space a rewrite takes is a separate estimate, disk.repack_reserve.
        let archive = cfg.backup.engine == BackupEngine::Pgbackrest && cfg.backup.wal_archive;
        let (m_data, m_backup) = if archive { (REPACK_GUARD_ARCHIVE, REPACK_GUARD_BACKUP) } else { (REPACK_GUARD_NO_ARCHIVE, 0.0) };
        // the guards are policy: their provenance is the rule alone (Neon, 77a9714c: the measured factors behind the
        // rounding had been attached as if the figure read them, so the page called one guard measured and the other
        // assumed). REPACK (CONCURRENTLY) holds a replication slot whatever the archive, so without one its WAL up to
        // max_slot_wal_keep_size stays on the data disk too (pg_repack's is recycled at checkpoints)
        let slot = if cfg.maintenance.repack_tool == RepackTool::RepackConcurrently && !archive {
            (largest_part * REPACK_GUARD_NO_ARCHIVE * self.c("maint.repack_wal_per_byte")).min(pgc.max_slot_wal_keep_size_mb * MIB)
        } else {
            0.0
        };
        let mut guard_prov = vec![format!("rule: PROPOSAL 12 post-erasure REPACK guard {}: free data disk >= {m_data} x the largest closed partition before the rewrite", if archive { "under a WAL archive" } else { "without a WAL archive" })];
        if slot > 0.0 {
            guard_prov.push(format!("rule: plus REPACK (CONCURRENTLY)'s slot-held WAL, up to max_slot_wal_keep_size ({})", self.tag("maint.repack_wal_per_byte")));
        }
        if largest_part > 0.0 {
            self.out("maint.repack_guard_data_disk", sec, format!("REPACK guard: free data disk a rewrite of the largest partition needs (PROPOSAL 12, {m_data} x the partition{})", if slot > 0.0 { " and the slot's WAL" } else { "" }), Unit::Bytes,
                largest_part * m_data + slot, guard_prov);
        }
        if archive && largest_part > 0.0 {
            let bprov = vec![format!("rule: PROPOSAL 12 post-erasure REPACK guard under a WAL archive: free space at each backup location >= {m_backup} x the partition before the rewrite")];
            self.out("maint.repack_guard_backup", sec, format!("REPACK guard: free space each backup location needs for the rewrite's archived WAL (PROPOSAL 12, {m_backup} x the partition)"), Unit::Bytes,
                largest_part * m_backup, bprov);
        }
        // partitions that reach the repack threshold over the study: each erasure leaves 1 / (participants in it) of
        // a closed partition dead; a partition is repacked when that reaches repack_dead_share
        // with rolling enrolment an erasure deletes from the few partitions its participant uploaded into, each shared
        // by fewer participants; together, from every closed partition, each shared by all
        let (reach, per_part_participants) = self.erasure_reach(parts);
        let closed_parts = (parts - 1.0).max(0.0);
        let repacks = if sensing && closed_share > 0.0 { (erased * reach / (dead_share_max.max(1e-9) * per_part_participants)).floor() * closed_parts } else { 0.0 };
        self.out("maint.repacks_in_study", sec, "Partition repacks the erasures trigger over the study", Unit::Count, repacks,
            vec!["computed: per closed partition, the erasures that reach it x the dead share each leaves (1 / its participants), over the repack threshold".into()]);
        let repack_wal_total = repacks * repack_wal;
        let repack_copy_total = repacks * live_copy;
        let payload_total = match cfg.schema.sensor_layout {
            SensorLayout::S1 => readings_dd * da * days * 4.0 * values_mean(&sens),
            // one stream-day payload per stream and day (the day-row layout stores no burst payloads)
            SensorLayout::S6b => sens.iter().map(|s| self.day_payload(&s.profile, s.hz, s.values) * s.readings + 6.0).sum::<f64>() * da * days,
            _ => payload_dd * da * days,
        };
        // a measured run backs up after its maintenance phase erased one participant and repacked one partition,
        // which gives back that participant's share of the partition
        let (db_backup, kept) = match cfg.run.as_ref() {
            // the driver repacks the partition with the most rows; the erased participant's rows of the other
            // partitions are dead space in the files (pgBackRest copies them) but not in a pg_dump
            Some(r) if r.repack_partition_bytes > 0.0 => {
                let t: f64 = r.partition_rows.iter().sum();
                let share = if t > 0.0 { r.partition_rows.iter().cloned().fold(0.0, f64::max) / t } else { 1.0 };
                (db - sensor_total * share / da.max(1.0), 1.0 - 1.0 / da.max(1.0))
            }
            // a run without a repack still erased one participant before its backup (C1, C2: the dump coefficients'
            // fit had set the dump against the whole load, which put pg_dump -Fc at 0.90 of the payload)
            Some(_) => (db, 1.0 - 1.0 / da.max(1.0)),
            None => (db, 1.0),
        };
        // uploads: the heap (vacuumed on insert), the ascending upload id key and the (device, time) key; stream_days
        // (heap and its (stream, day) key, which every stream reaches); the rest of disk.small does not grow
        let growing: Vec<Growing> = rec_files.iter().cloned().chain([
            Growing { bytes: (up_hp + pg::map_pages(up_hp, true)) * pg::BLCKSZ, vacuumed: true, spread: false, rows_day: uploads_rows / days.max(1e-9), sf: srv_sf },
            Growing { bytes: (ul1 + uo1) * pg::BLCKSZ, vacuumed: false, spread: false, rows_day: 0.0, sf: 0.0 },
            Growing { bytes: (ul2 + uo2) * pg::BLCKSZ, vacuumed: false, spread: true, rows_day: 0.0, sf: 0.0 },
            Growing { bytes: sd_hp * pg::BLCKSZ, vacuumed: true, spread: false, rows_day: sd_rows / days.max(1e-9), sf: srv_sf },
            Growing { bytes: (sl + so) * pg::BLCKSZ, vacuumed: false, spread: true, rows_day: 0.0, sf: 0.0 },
        ]).collect();
        let backup = self.backups(&BackupBase {
            db: db_backup, sensor_rows: sensor.rows * kept, payload: payload_total * kept, records: records.total() * kept, wal_day, days,
            sensor_groups: [sensor.heap + sensor.maps, sensor.toast, sensor.toast_idx, sensor.idx], sensor_chunks: sensor.toast_chunks * kept, growing, repack_wal: repack_wal_total,
            repack_copy: repack_copy_total, erase_reach: reach, devices_day: dall,
        });
        let on_data = cfg.host.backup_disk_gb <= 0.0;
        let fixed = cfg.host.fixed_disk_gb * GB;
        let data_disk_used = fixed + db + pg_wal + temp + if on_data { backup.0 } else { 0.0 };
        self.out("disk.data_disk_used", sec, wal_label("Data disk used at the end (fixed + database + pg_wal + temp)"), Unit::Bytes, data_disk_used, vec!["sum; fixed = host.fixed_disk_gb".into()]);
        let free = cfg.host.data_disk_gb * GB - data_disk_used;
        self.out("disk.data_disk_free", sec, wal_label("Data disk free at the end"), Unit::Bytes, free, vec!["host.data_disk_gb - used".into()]);
        self.out("disk.data_disk_free_after_reserve", sec, wal_label("Data disk free with the REPACK reserve held"), Unit::Bytes, free - reserve, vec!["free - reserve".into()]);
        // PROPOSAL 12: the restore drill restores the latest backup into a scratch database, and ./chronicle update
        // takes a pg_dump first; both land on the data disk unless pointed elsewhere
        self.out("disk.restore_drill_scratch", sec, "Restore drill: the scratch database (a copy of the database)", Unit::Bytes, db, vec!["rule: a full restore of the database (PROPOSAL 12, P:1481)".into()]);
        let (ds, dr) = self.dump_parts(sensor.rows, payload_total, records.total());
        self.out("disk.pre_update_dump", sec, "Pre-update dump (./chronicle update, P:1478)", Unit::Bytes, ds + dr, vec![self.tag("dump.per_row_bytes"), self.tag("dump.payload_factor"), self.tag("dump.records_ratio")]);
        self.out("internal.backup.dump_sensor", "Internal", "Generic pg_dump sensor bytes", Unit::Bytes, ds, vec![]);
        self.out("internal.backup.dump_records", "Internal", "Generic pg_dump record and lookup bytes", Unit::Bytes, dr, vec![]);

        // ---------------- backups
        let sec = "Backups";
        let (per_location, bprov, full_bytes, after_expire) = backup;
        // the peak's reason depends on the engine (an all-iOS page showed pgBackRest's wording under A + B)
        let peak_label = match cfg.backup.engine {
            BackupEngine::Pgbackrest => "Backup space per location at the end (the peak: pgBackRest holds one more full until expire)",
            BackupEngine::PgdumpRestic if cfg.run.is_none() && self.partition_days() <= 7.0 => "Estimated peak backup space per location before nightly retention",
            _ => "Backup space per location at the end (retained dump files)",
        };
        self.out("backup.per_location", sec, peak_label, Unit::Bytes, per_location, bprov.clone());
        let after_label = if cfg.backup.engine == BackupEngine::PgdumpRestic {
            "Backup space per location after final nightly retention"
        } else {
            "Backup space per location after the last backup's expire"
        };
        self.out("backup.per_location_after_expire", sec, after_label, Unit::Bytes, after_expire, bprov.clone());
        self.out("backup.full_copy", sec, "One full backup", Unit::Bytes, full_bytes, bprov.clone());
        let locations = cfg.backup.locations.max(1) as f64;
        self.out("backup.all_locations", sec, "Backup space, all locations", Unit::Bytes, per_location * locations, bprov.clone());
        if !on_data {
            let label = if cfg.backup.engine == BackupEngine::PgdumpRestic && cfg.run.is_none() && self.partition_days() <= 7.0 {
                "Backup disk free at the estimated pre-retention peak"
            } else {
                "Backup disk free at estimated usage"
            };
            self.out("backup.disk_free", sec, label, Unit::Bytes, cfg.host.backup_disk_gb * GB - per_location, vec!["host.backup_disk_gb - per location".into()]);
        }
        if cfg.host.monitoring {
            let vm = self.c("mon.bytes_per_sample") * cfg.containers.metrics_series / cfg.containers.metrics_scrape_s * (cfg.containers.metrics_retention_days + 1.0) * 86400.0 * 1.25;
            self.out("disk.monitoring", "Disk: data disk", "VictoriaMetrics + VictoriaLogs (admin monitoring)", Unit::Bytes, vm + 5.0 * 1024.0 * MIB, vec![self.tag("mon.bytes_per_sample"), "source:VictoriaMetrics sizing guide formula x1.25; VictoriaLogs cap 5 GiB (monitoring.yml)".into()]);
        }

        // ---------------- network
        let sec = "Network";
        let wire_dd: f64 = sens.iter().map(|s| s.wire * s.bursts).sum();
        // record rows per device-day of each platform (Screen Time only from iPhones, the Android families only from
        // Android devices; a mixed study's blended rate would put iOS rows in the Android row)
        let rec_rows_for = |p: Platform| -> f64 {
            cfg.events.iter().filter(|e| e.on && (e.platform == p || e.platform == Platform::Any)).map(|e| e.rows_per_device_day).sum()
        };
        let rec_wire_per_row = self.c("net.record_wire_bytes") * self.c("net.record_deflate_ratio");
        let rec_wire = rec_rows_for(Platform::Android) * rec_wire_per_row;
        let rec_wire_ios = rec_rows_for(Platform::Ios) * rec_wire_per_row;
        let req_dd = self.uploads_per_device_day(Platform::Android);
        let up_android = wire_dd + rec_wire + req_dd * cfg.upload.request_overhead_bytes;
        let mut nprov: Vec<String> = sens.iter().map(|s| format!("{}: {}", s.name, self.by_rate(self.wire_prefix(), &s.profile, s.hz, "deflate_ratio").1)).collect();
        nprov.dedup();
        nprov.push(self.tag("net.record_wire_bytes"));
        self.out("net.upload_per_android_device_day", sec, "Upload bytes per Android device-day (DEFLATE protobuf + HTTP)", Unit::Bytes, up_android, nprov.clone());
        self.out("net.sensor_upload_per_device_day", sec, "Of which sensor bursts", Unit::Bytes, wire_dd, nprov.clone());
        let up_ios = rec_wire_ios + self.uploads_per_device_day(Platform::Ios) * cfg.upload.request_overhead_bytes;
        let mut iprov = vec![self.tag("net.record_wire_bytes"), self.tag("net.record_deflate_ratio")];
        iprov.push(format!("rule: {:.0} record rows per iOS device-day (Screen Time and any family both platforms send); no sensor bursts from iOS", rec_rows_for(Platform::Ios)));
        self.out("net.upload_per_ios_device_day", sec, "Upload bytes per iOS device-day (DEFLATE protobuf + HTTP)", Unit::Bytes, up_ios, iprov);
        self.out("net.records_upload_per_android_device_day", sec, format!("Of the Android bytes, records ({:.0} rows a device-day)", rec_rows_for(Platform::Android)), Unit::Bytes, rec_wire, vec![self.tag("net.record_wire_bytes"), self.tag("net.record_deflate_ratio")]);
        self.out("net.server_ingress_per_day", sec, "Server ingress per day, all devices", Unit::BytesPerDay, up_android * da + up_ios * di, nprov);

        // ---------------- throughput
        let sec = "Throughput";
        let interval_s = cfg.upload.android_interval_min * 60.0;
        let per_device_rate: f64 = sens.iter().map(|s| s.readings / s.active_s.max(1.0)).sum();
        let mut peak = per_device_rate * da * st.peak_active_share.clamp(0.0, 1.0);
        if cfg.upload.synchronized {
            peak *= interval_s / cfg.upload.arrival_spread_s.max(1.0);
        }
        self.out("tput.peak_readings_s", sec, "Peak upload arrival, readings/s", Unit::PerSecond, peak, vec![
            if cfg.upload.synchronized { "computed: synchronized uploads: an interval's data arrives within the spread".into() } else { "computed: devices upload at their own phase".into() },
            "assumed:study.peak_active_share of devices collecting at once".into()]);
        // The write path's work per day: every upload (sensor and record), the sensor rows and payload bytes, the record
        // rows and the sensor streams, priced by the coefficients fitted on the runs' load wall time (one session),
        // the same terms as a run's load below. A sensor upload runs more statements than a record upload (lock the
        // streams, the duplicate probe, the insert, stream_status, stream_days: tput.svc_s_per_sensor_upload on top).
        let rows_day_t = if cfg.schema.sensor_layout == SensorLayout::S1 { readings_dd } else { bursts_dd };
        let payload_db_dd = if cfg.schema.sensor_layout == SensorLayout::S1 { 0.0 } else { payload_dd };
        let sensor_up_dd = self.sensor_uploads_per_device_day();
        let up_day = self.uploads_per_device_day(Platform::Android) * da + self.uploads_per_device_day(Platform::Ios) * di;
        let rec_day: f64 = cfg.events.iter().filter(|e| e.on).map(|e| e.rows_per_device_day * self.devices_for(e.platform)).sum::<f64>();
        let work_day = up_day * self.c("tput.svc_s_per_upload") + sensor_up_dd * da * self.c("tput.svc_s_per_sensor_upload")
            + rows_day_t * da * self.c("tput.svc_s_per_row") + payload_db_dd * da * self.c("tput.svc_s_per_byte")
            + rec_day * self.c("tput.svc_s_per_record") + self.sensor_streams_per_device_day() * da * self.c("tput.svc_s_per_stream");
        let speed = cfg.host.cpu_speed_factor.max(0.05);
        let readings_day = readings_dd * da;
        // one session's sustained rate on the study's mix of uploads
        let x1 = if work_day > 0.0 { readings_day / (work_day / speed) } else { f64::INFINITY };
        let nconc = match cfg.run.as_ref().map(|r| r.clients).filter(|c| *c > 0) {
            Some(c) => c as f64,
            None => (cfg.containers.pool_size.min(cfg.postgres.max_connections) as f64).min(cfg.host.cpu_cores as f64).max(1.0),
        };
        let sigma = self.c("tput.usl_sigma");
        let kappa = self.c("tput.usl_kappa");
        let usl = |n: f64| n / (1.0 + sigma * (n - 1.0) + kappa * n * (n - 1.0));
        let nbest = if cfg.run.as_ref().is_some_and(|r| r.clients > 0) {
            nconc
        } else {
            (1..=nconc as usize).map(|n| n as f64).fold(1.0, |b, n| if usl(n) > usl(b) { n } else { b })
        };
        // the server re-encodes every burst (codec encode on the backend's cores) beside the database's sessions: the
        // capacity is the lower of the two. The JVM's own request handling is not built and not included.
        let enc_ns_c = self.pco_ns_per_value("encode", self.mean_burst_n(&sens)) * self.codec_cpu_ratios().0;
        let vpr = if readings_dd > 0.0 { sens.iter().map(|s| s.readings * (s.values as f64 + 1.0)).sum::<f64>() / readings_dd } else { 0.0 };
        let encode_per_reading = vpr * enc_ns_c * 1e-9;
        let cap_db = x1 * usl(nbest);
        // every core's work per reading of the study's mix: codec encode, inflating the request, PostgreSQL's CPU for
        // the sensor rows, payload, sensor uploads and streams, and the record uploads that come with them (Neon's
        // re-audit: encode alone was given all the cores)
        let pg_up = self.c("cpu.pg_s_per_upload");
        let sensor_cpu_dd = rows_day_t * self.c("cpu.pg_s_per_row") + payload_db_dd * self.c("cpu.pg_s_per_byte")
            + sensor_up_dd * (pg_up + self.c("cpu.pg_s_per_sensor_upload")) + self.sensor_streams_per_device_day() * self.c("cpu.pg_s_per_stream")
            + wire_dd * self.c("cpu.inflate_ns_per_byte") * 1e-9;
        let record_cpu_day = (up_day - sensor_up_dd * da) * pg_up + rec_day * self.c("cpu.pg_s_per_record");
        let cpu_per_reading = if readings_dd > 0.0 { encode_per_reading + sensor_cpu_dd / readings_dd + record_cpu_day / readings_day.max(1e-9) } else { 0.0 };
        let cap_cpu = if cpu_per_reading > 0.0 { cfg.host.cpu_cores as f64 * speed / cpu_per_reading } else { f64::INFINITY };
        let cap = cap_db.min(cap_cpu);
        let tprov = vec![self.tag("tput.svc_s_per_upload"), self.tag("tput.svc_s_per_sensor_upload"), self.tag("tput.svc_s_per_row"), self.tag("tput.usl_sigma"),
            format!("USL at {nbest:.0} sessions (pool, cores); every upload of the study's mix, sensor and record; codec encode, inflate and PostgreSQL's CPU on {} cores bound it at {:.3e} readings/s; JVM request handling not built, not included", cfg.host.cpu_cores, cap_cpu)];
        if sensing {
            self.out("tput.insert_capacity_readings_s", sec, "Insert capacity, readings/s (write path, all sessions, the study's upload mix)", Unit::PerSecond, cap, tprov.clone());
        }
        if sensing {
            self.out("tput.single_session_readings_s", sec, "Insert rate of one session, readings/s (the study's upload mix)", Unit::PerSecond, x1, tprov.clone());
        }
        if cfg.run.as_ref().is_some_and(|r| r.clients > 0) {
            // a measured run's load: every upload of the study through `clients` sessions
            let wall = work_day * days / speed / usl(nconc);
            self.out("tput.load_wall_s", sec, "Wall time of the run's load (all uploads, the run's sessions)", Unit::Seconds, wall, tprov.clone());
            if readings_dd > 0.0 {
                self.out("tput.load_readings_s", sec, "Readings/s during the run's load", Unit::PerSecond, readings_day * days / wall.max(1e-9), tprov.clone());
            }
        }
        if sensing && peak > 0.0 {
            self.out("tput.headroom", sec, "Headroom: capacity / peak arrival", Unit::Ratio, cap / peak, tprov.clone());
        }

        // ---------------- CPU
        let sec = "CPU";
        let nb = self.mean_burst_n(&sens);
        // pcodec's Rust rates; another codec is charged them times its measured ratio to pcodec (cpu.codec_ratio.*),
        // and a layout with no codec (S1 rows, S2a arrays) encodes and decodes nothing
        let (enc_r, dec_r, codec_tag) = self.codec_cpu_ratios();
        let enc_ns = self.pco_ns_per_value("encode", nb) * enc_r;
        let dec_ns = self.pco_ns_per_value("decode", nb) * dec_r;
        let values_per_reading = if readings_dd > 0.0 { sens.iter().map(|s| s.readings * (s.values as f64 + 1.0)).sum::<f64>() / readings_dd } else { 0.0 };
        let encode_s_dd = readings_dd * values_per_reading * enc_ns * 1e-9;
        let sensor_rows_day = if cfg.schema.sensor_layout == SensorLayout::S1 { readings_dd } else { bursts_dd };
        // PostgreSQL's CPU per Android device-day for its sensor part (rows, payload bytes, sensor uploads, streams)
        // (a sensor upload pays the per-upload cost too, then its own on top)
        let sensor_pg_dd = sensor_rows_day * self.c("cpu.pg_s_per_row") + payload_db_dd * self.c("cpu.pg_s_per_byte")
            + self.sensor_uploads_per_device_day() * (self.c("cpu.pg_s_per_upload") + self.c("cpu.pg_s_per_sensor_upload")) + self.sensor_streams_per_device_day() * self.c("cpu.pg_s_per_stream");
        // the whole study's PostgreSQL CPU per day: every upload (Android and iOS), sensor and record rows
        let pg_day = (up_day - self.sensor_uploads_per_device_day() * da) * self.c("cpu.pg_s_per_upload") + sensor_pg_dd * da + rec_day * self.c("cpu.pg_s_per_record");
        let inflate_s_dd = wire_dd * self.c("cpu.inflate_ns_per_byte") * 1e-9;
        let cpu_prov = vec![self.tag("cpu.pco_encode_ns_per_value"), self.tag("cpu.pg_s_per_row"), self.tag("cpu.pg_s_per_record"), self.tag("cpu.inflate_ns_per_byte"),
            format!("codec cost per value at {nb:.0} readings per burst"), codec_tag.clone(), "not validated: JVM request handling not built".into()];
        let ingest_day = (encode_s_dd * da + pg_day + inflate_s_dd * da) / speed;
        self.out("cpu.ingest_core_s_per_day", sec, "Ingest CPU per day (codec encode + inflate + PostgreSQL, every upload)", Unit::CoreSeconds, ingest_day, cpu_prov.clone());
        self.out("cpu.encode_core_s_per_day", sec, "Of which codec encode", Unit::CoreSeconds, encode_s_dd * da / speed, vec![self.tag("cpu.pco_encode_ns_per_value"), format!("at {nb:.0} readings per burst"), codec_tag.clone()]);
        self.out("cpu.insert_core_s_per_day", sec, "Of which PostgreSQL (sensor and record rows, every upload)", Unit::CoreSeconds, pg_day / speed,
            vec![self.tag("cpu.pg_s_per_row"), self.tag("cpu.pg_s_per_byte"), self.tag("cpu.pg_s_per_record"), self.tag("cpu.pg_s_per_upload")]);
        self.out("cpu.insert_core_s_total", sec, "PostgreSQL CPU to ingest the whole study (sensor + record rows)", Unit::CoreSeconds, pg_day * days / speed,
            vec![self.tag("cpu.pg_s_per_row"), self.tag("cpu.pg_s_per_record"), self.tag("cpu.pg_s_per_upload"), self.tag("cpu.pg_s_per_sensor_upload")]);
        // at the peak, sensor data arrives at `peak` readings/s; the record uploads run all day at their mean rate
        let sensor_cpu_per_reading = if readings_dd > 0.0 { (encode_s_dd + sensor_pg_dd + inflate_s_dd) / readings_dd } else { 0.0 };
        let record_cores = (up_day - self.sensor_uploads_per_device_day() * da) * self.c("cpu.pg_s_per_upload") / 86400.0 + rec_day * self.c("cpu.pg_s_per_record") / 86400.0;
        let peak_cores = (peak * sensor_cpu_per_reading + record_cores) / speed;
        self.out("cpu.peak_ingest_cores", sec, "Cores busy at peak upload (sensor data at the peak rate, record uploads at their mean)", Unit::Cores, peak_cores, cpu_prov.clone());
        let csv_per_reading = self.c("cpu.csv_ns_per_reading") + self.c("cpu.csv_ns_per_value") * (values_per_reading - 1.0).max(0.0);
        let decode_per_reading = values_per_reading * dec_ns * 1e-9 + csv_per_reading * 1e-9;
        self.out("cpu.export_core_s_per_million", sec, "Export CPU per million readings (decode + CSV)", Unit::CoreSeconds, decode_per_reading * 1e6 / speed,
            vec![self.tag("cpu.pco_decode_ns_per_value"), self.tag("cpu.csv_ns_per_reading"), self.tag("cpu.csv_ns_per_value"), codec_tag.clone()]);
        let dump_cpu = db * self.c("cpu.pg_dump_s_per_byte") / speed;
        self.out("cpu.backup_core_s", sec, "Backup CPU (one full backup)", Unit::CoreSeconds, match cfg.backup.engine {
            BackupEngine::Pgbackrest => full_bytes * self.c("cpu.pgbackrest_s_per_byte") / speed,
            _ => dump_cpu,
        }, vec![self.tag("cpu.pg_dump_s_per_byte"), self.tag("cpu.pgbackrest_s_per_byte")]);

        // ---------------- latency
        let sec = "Latency";
        let rho = (peak_cores / cfg.host.cpu_cores.max(1) as f64).min(0.95);
        let q0 = self.c("lat.query_s");
        let t_row = self.c("lat.read_s_per_row");
        let t_byte = self.c("lat.read_s_per_byte");
        let lprov = vec![self.tag("lat.query_s"), self.tag("lat.read_s_per_byte"), self.tag("cpu.pco_decode_ns_per_value")];
        // participant-week of one sensor stream (RESULTS.md Step 2's download): the first enabled sensor. A week holds
        // at most the days collected (a study or run shorter than a week returns what there is)
        let cd = st.collection_days.max(1e-9);
        let wk = cd.clamp(1e-9, 7.0);
        if let Some(s) = sens.first().filter(|_| sensing) {
            let rows = s.bursts * wk;
            let bytes = s.payload * rows;
            let t = (q0 + rows * t_row + bytes * t_byte + s.readings * wk * (s.values as f64 + 1.0) * self.pco_ns_per_value("decode", s.n) * dec_r * 1e-9) / speed;
            self.out("lat.download_week_stream", sec, format!("Participant-week download of one stream ({}), idle", s.name), Unit::Seconds, t, lprov.clone());
            self.out("lat.download_week_stream_peak", sec, "The same at peak upload", Unit::Seconds, t / (1.0 - rho), vec!["M/M/1 factor 1/(1-utilisation)".into()]);
        }
        // sensor downloads and exports exist only in a study that collects readings (the read workload's sensor part
        // is zero in an iOS-only one)
        let all_week = if sensing { (q0 * sens.len() as f64 + bursts_dd * wk * t_row + payload_dd * wk * t_byte + readings_dd * wk * decode_per_reading) / speed } else { 0.0 };
        let export_participant = all_week * cd / wk;
        let export_study = export_participant * self.participants_for(Platform::Android);
        if sensing {
            self.out("lat.download_week_all", sec, "Participant-week, every sensor, decoded and written as CSV", Unit::Seconds, all_week, lprov.clone());
            self.out("lat.export_participant", sec, "Export of one participant's whole collection", Unit::Seconds, export_participant, lprov.clone());
            self.out("lat.export_study", sec, "Export of the whole study (one worker)", Unit::Seconds, export_study, lprov.clone());
        }
        // a CSV line: sample id, stream, time and brackets (fixed per reading) plus each value
        if sensing {
            self.out("lat.export_study_bytes", sec, "Size of the whole-study sensor CSV", Unit::Bytes,
                readings_dd * da * days * (self.c("lat.csv_bytes_per_reading") + self.c("lat.csv_bytes_per_value") * (values_per_reading - 1.0).max(0.0)),
                vec![self.tag("lat.csv_bytes_per_reading"), self.tag("lat.csv_bytes_per_value")]);
        }
        let dash = (self.c("lat.dash_s") + streams_total * self.c("lat.dash_s_per_stream") + sd_rows * self.c("lat.daycount_s_per_row")) / speed;
        self.out("lat.dashboard", sec, "Dashboard: last upload per stream + day counts", Unit::Seconds, dash, vec![self.tag("lat.dash_s_per_stream"), self.tag("lat.daycount_s_per_row")]);
        // the read workload a day (workload inputs): dashboard loads, participant-week downloads, whole-study exports
        let w = &cfg.workload;
        let read_day = w.dashboard_queries_per_min * 1440.0 * dash + w.participant_week_downloads_per_day * all_week + w.study_exports_per_month / 30.44 * export_study;
        self.out("cpu.read_core_s_per_day", "CPU", "Reads a day: dashboard loads, participant-week downloads and study exports (workload inputs; wall time of one worker, as core-seconds)", Unit::CoreSeconds, read_day,
            vec!["computed: workload rates x lat.dashboard, lat.download_week_all, lat.export_study".into()]);

        // ---------------- maintenance
        let sec = "Maintenance";
        let part_heap_pages = sensor.heap_pages / parts.max(1.0);
        let rows_per_page = if sensor.heap_pages > 0.0 { sensor.rows / sensor.heap_pages } else { 1.0 };
        let share = if da > 0.0 { 1.0 / da } else { 0.0 };
        let pages_hit = part_heap_pages * (1.0 - (1.0 - share).powf(rows_per_page));
        let toast_pages_part = sensor.toast / pg::BLCKSZ / parts.max(1.0);
        let idx_pages_part = (sensor.idx + sensor.toast_idx) / pg::BLCKSZ / parts.max(1.0);
        let vac = (pages_hit + toast_pages_part * share * 1.2) * self.c("maint.vacuum_s_per_heap_page") + idx_pages_part * self.c("maint.vacuum_s_per_index_page");
        let erased_parts = parts.max(1.0);
        // a fixed part per VACUUM call (one per partition the participant's rows are in) plus the pages it reads
        if sensing {
            self.out("maint.vacuum_after_erasure", sec, "Sensor table VACUUM after erasing one participant", Unit::Seconds, (vac + self.c("maint.vacuum_fixed_s")) * erased_parts / speed,
                vec![self.tag("maint.vacuum_fixed_s"), self.tag("maint.vacuum_s_per_heap_page"), self.tag("maint.vacuum_s_per_index_page")]);
        }
        let repack_t = match cfg.maintenance.repack_tool {
            RepackTool::PgRepack => live_copy * self.c("maint.pg_repack_s_per_byte") / speed,
            RepackTool::RepackConcurrently => (self.c("maint.repack_fixed_s") + largest_part * self.c("maint.repack_s_per_byte")) / speed,
        };
        let rt_prov = match cfg.maintenance.repack_tool {
            RepackTool::PgRepack => vec![self.tag("maint.pg_repack_s_per_byte")],
            RepackTool::RepackConcurrently => vec![self.tag("maint.repack_fixed_s"), self.tag("maint.repack_s_per_byte")],
        };
        if largest_part > 0.0 {
            self.out("maint.repack_partition", sec, "Repack of the largest closed partition", Unit::Seconds, repack_t, rt_prov);
            self.out("maint.repack_free_needed", sec, "Free space a repack needs", Unit::Bytes, reserve, rprov);
        }
        let (bt, rt) = self.backup_times(db, full_bytes, wal_day, days);
        let physical = cfg.backup.engine == BackupEngine::Pgbackrest;
        let replay_wal = physical && cfg.run.is_none() && cfg.backup.wal_archive;
        let backup_rate = if physical { "maint.pgbackrest_bytes_per_s" } else { "maint.pg_dump_bytes_per_s" };
        let (restore_label, mut restore_prov) = if physical {
            ("Projected pgBackRest file restore", vec![format!("pgBackRest file-copy rate: {}", self.tag("maint.pgbackrest_restore_bytes_per_s"))])
        } else {
            ("Projected local PostgreSQL import from staged dump files",
                vec![format!("pg_restore import rate: {}", self.tag("maint.pg_restore_s_per_byte")), "rule: bounded by target-disk write speed; excludes backup retrieval, preparation, verification and cutover".into()])
        };
        let restore_label = if replay_wal {
            restore_prov.push(self.tag("maint.wal_replay_bytes_per_s"));
            "Projected pgBackRest file restore and WAL replay"
        } else {
            restore_label
        };
        self.out("maint.backup_time", sec, "Full backup time", Unit::Seconds, bt, vec![self.tag(backup_rate)]);
        self.out("maint.restore_time", sec, restore_label, Unit::Seconds, rt, restore_prov);
        let copy_rate = cfg.run.as_ref().map(|r| r.copy_bytes_per_s).filter(|c| *c > 0.0)
            .unwrap_or((cfg.host.data_disk_read_mb_s.min(cfg.host.data_disk_write_mb_s) * MB).max(1.0));
        // the move copies and checksums the whole data volume: the database, pg_wal and the cluster's other files
        // (template databases, global; backup.pgbackrest_cluster_bytes). Copying the database alone and checksumming
        // only it left the runs' moves 10-43% short.
        let volume_est = db + pg_wal + self.c("backup.pgbackrest_cluster_bytes");
        self.out("disk.move_volume", "Disk: data disk", wal_label("Data volume a storage move copies (database, pg_wal, cluster files)"), Unit::Bytes, volume_est,
            vec![self.tag("backup.pgbackrest_cluster_bytes"), "rule: database + pg_wal + the cluster's other files".into()]);
        // a measured run's move is replayed on the bytes it copied and its copy rate, so the comparison checks the
        // checksum and start terms; the volume estimate is compared on its own (disk.move_volume; Sol, db279ed1:
        // V12's estimate was 695 MB against 1,002 MB copied)
        let measured = cfg.run.as_ref().map(|r| r.move_bytes).filter(|b| *b > 0.0);
        let volume = measured.unwrap_or(volume_est);
        let label = "Storage move downtime (stop, copy, checksum both sides, start)";
        let move_t = volume / copy_rate + self.c("maint.checksum_fixed_s") + 2.0 * volume / self.c("maint.sha256_bytes_per_s") + self.c("maint.move_fixed_s");
        self.out("maint.storage_move_downtime", sec, if measured.is_some() { label.to_owned() } else { wal_label(label) }, Unit::Seconds, move_t, vec!["host disk throughput (input)".into(), self.tag("maint.checksum_fixed_s"), self.tag("maint.sha256_bytes_per_s"), self.tag("maint.move_fixed_s")]);

        // ---------------- RAM
        self.ram(rho);

        // cross-check values used by checks
        self.out("internal.peak_cores_share", "Internal", "Peak ingest share of cores", Unit::Ratio, rho, vec![]);
    }

    /// Columns of one burst row (PROPOSAL 5.1, or the benchmark's S4c/S5 columns) with the payload as given.
    fn burst_row(&self, pay: Col) -> Vec<Col> {
        let sch = &self.cfg.schema;
        let sid = if sch.stream_id == StreamIdType::Int8 { pg::INT8 } else { pg::INT4 };
        let partitioned = sch.sensor_layout == SensorLayout::S5 && sch.partition != Partition::None;
        let mut c = match sch.burst_columns {
            // PROPOSAL 5.1 in its column order: received_at, burst_start, burst_end, upload_id, stream_id, capture_seq,
            // zone_id, offset_seconds, build_id, reading_count, value_count, codec, quality_flags
            BurstColumns::Final => vec![pg::TIMESTAMPTZ, pg::TIMESTAMPTZ, pg::TIMESTAMPTZ, pg::INT8, sid, pg::INT8, pg::INT4, pg::INT4, pg::INT2, pg::INT2, pg::INT2, pg::INT2, pg::INT2],
            BurstColumns::Proposal => vec![pg::TIMESTAMPTZ, pg::TIMESTAMPTZ, pg::TIMESTAMPTZ, pg::INT8, sid, pg::INT2, pg::INT2, pg::INT4, pg::INT2, pg::INT2, pg::INT2],
            BurstColumns::Bench => {
                let mut c = vec![pg::TIMESTAMPTZ, pg::TIMESTAMPTZ, pg::INT4];
                if partitioned {
                    c.push(pg::DATE);
                }
                c.push(pg::INT2);
                c
            }
        };
        if sch.burst_key == BurstKey::UuidPerBurst {
            c.push(pg::UUID);
        }
        c.push(pay);
        c
    }

    /// (aligned tuple length on the heap page, payload moved to TOAST) for a payload of `p` bytes: the toaster runs
    /// on tuples wider than TOAST_TUPLE_THRESHOLD (2032) and moves the payload out when the tuple is wider than
    /// toast_tuple_target (STORAGE MAIN: only past a full page). EXTENDED and EXTERNAL differ here only in the
    /// compression EXTENDED tries first, which `payload` applies to the payload's size (payload.pg_lz4_ratio.raw for
    /// raw planes; pcodec and zstd output does not compress).
    fn burst_tuple(&self, p: usize) -> (usize, bool) {
        let sch = &self.cfg.schema;
        let (_, inline_len) = pg::heap_tuple(&self.burst_row(Col::Var(p)));
        let target = match sch.payload_storage {
            PayloadStorage::Main => 8160,
            _ => sch.toast_tuple_target.clamp(128, 8160) as usize,
        };
        let external = inline_len > 2032 && inline_len > target;
        let len = if external { pg::heap_tuple(&self.burst_row(Col::External)).1 } else { inline_len };
        (pg::align(len, 8), external)
    }

    fn burst_tuple_wal_bytes(&self, s: &SensorDay) -> f64 {
        // the heap insert record carries the tuple from its null bitmap on: length minus the 23-byte fixed header
        let sp = self.payload_split(s);
        let (li, _) = self.burst_tuple(sp.mean_in.round() as usize);
        let (le, _) = self.burst_tuple(sp.mean_ext.round().max(sp.p_max as f64 + 1.0) as usize);
        (1.0 - sp.share_ext) * li as f64 + sp.share_ext * le as f64 - 23.0
    }

    /// The largest payload that stays inline, and the share of bursts above it, with the payload normal around its
    /// mean with sd = cv x mean, cv = k n^beta (payload.cv.<profile>, fitted on the probe's per-burst sizes).
    /// Payload bytes of one burst at quantile `u`: mean x (1 + cv x z(u)), where cv is payload.cv.<profile> (k n^beta)
    /// and z(u) the profile's standardized quantile measured by the codec probe (payload.shape.<profile>.u<per
    /// mille>, interpolated in u, held at the end levels).
    /// The coefficients a burst's payload quantile reads for one sensor (PayloadDist), read once (the profile of `predict` had the payload
    /// split's 2,000 quantiles at about a fifth of the model's time, each formatting and looking up its keys again).
    fn payload_dist(&self, s: &SensorDay) -> PayloadDist {
        let pk = profile_key(&s.profile);
        let mut cv = self.c(&format!("payload.cv.{pk}.k")) * s.n.max(1.0).powf(self.c(&format!("payload.cv.{pk}.beta")));
        // another codec: its spread relative to pcodec's and its own shape, measured on the same bursts (zstd's
        // upper tail is bounded near the plain bytes; pcodec's is long)
        let codec = match self.cfg.schema.codec {
            Codec::Pcodec => None,
            Codec::Zstd19Plain => Some("zstd19_plain"),
            Codec::Zstd3Shuffle => Some("zstd3_shuffle"),
            Codec::Raw => Some("raw"),
        }
        .filter(|c| self.at.c.has(&format!("payload.codec_cv_ratio.{c}")));
        if let Some(c) = codec {
            cv *= self.c(&format!("payload.codec_cv_ratio.{c}"));
        }
        let mut z = [0.0; SHAPE_LEVELS.len()];
        for (i, zi) in z.iter_mut().enumerate() {
            let lvl = (SHAPE_LEVELS[i] * 1000.0).round() as i64;
            *zi = match codec {
                Some(c) => self.c(&format!("payload.codec_shape.{c}.u{lvl}")),
                None => self.c(&format!("payload.shape.{pk}.u{lvl}")),
            };
        }
        // the spread was measured on bursts with microsecond offsets, except the tablet's (its own nanosecond
        // times): the nanosecond digits add a near-constant to every burst, not to its spread, so the spread is
        // the microsecond payload's
        let spread_base = if codec.is_none() && self.cfg.schema.offsets == OffsetPrecision::Ns && !s.profile.starts_with("tablet_") {
            4.0 + s.values as f64 * self.pco_array(&s.profile, s.hz, s.n, "value") + self.pco_array(self.offsets_profile(&s.profile), s.hz, s.n, "off")
        } else {
            s.payload
        };
        PayloadDist { payload: s.payload, cv, z, spread_base }
    }

    fn payload_split(&self, s: &SensorDay) -> Split {
        let mut lo = 0usize;
        let mut hi = 1usize << 20;
        if !self.burst_tuple(hi).1 {
            lo = hi;
        } else {
            while hi - lo > 1 {
                let mid = (lo + hi) / 2;
                if self.burst_tuple(mid).1 { hi = mid } else { lo = mid }
            }
        }
        let p_max = lo;
        // burst payload bytes follow the profile's measured shape, scaled to the mean and spread at this burst size
        const K: usize = 2000;
        let dist = self.payload_dist(s);
        let (mut n_in, mut sum_in, mut sum_ext) = (0usize, 0.0, 0.0);
        for i in 0..K {
            let p = dist.quantile((i as f64 + 0.5) / K as f64);
            if p <= p_max as f64 + 0.5 { n_in += 1; sum_in += p } else { sum_ext += p }
        }
        let share_in = n_in as f64 / K as f64;
        let share_ext = 1.0 - share_in;
        let mean_in = if n_in > 0 { sum_in / n_in as f64 } else { p_max as f64 };
        let mean_ext = if n_in < K { sum_ext / (K - n_in) as f64 } else { s.payload.max(p_max as f64 + 1.0) };
        Split { p_max, share_ext, mean_in: mean_in.max(0.0), mean_ext }
    }

    /// (share of the closed partitions one erasure deletes from, participants with rows in one partition). Devices
    /// enrolled together share every partition; with rolling enrolment a participant's collection_days of uploads fall
    /// in collection / partition length + 1 partitions, which hold the participants of (partition length +
    /// collection) days of the span.
    fn erasure_reach(&self, parts: f64) -> (f64, f64) {
        let st = &self.cfg.study;
        let all = (self.participants_for(Platform::Android)).max(1.0);
        let len = self.partition_days();
        if len <= 0.0 || parts <= 1.0 || st.enrollment == Enrollment::Together {
            return (1.0, all);
        }
        let span = self.span_days().max(1e-9);
        let cd = st.collection_days.max(1e-9);
        let reach = ((cd / len + 1.0) / (parts - 1.0)).min(1.0);
        let members = (all * ((len + cd) / span).min(1.0)).max(1.0);
        (reach, members)
    }

    /// Days of the sensor table in closed partitions at day t of the span, for a study that starts
    /// `partition_phase_days` into a partition; 0 when unpartitioned.
    fn closed_days(&self, t: f64) -> f64 {
        let p = self.partition_days();
        if p <= 0.0 || self.cfg.schema.sensor_layout != SensorLayout::S5 {
            return 0.0;
        }
        let ph = self.partition_phase_days().clamp(0.0, p);
        (((t + ph) / p).floor() * p - ph).clamp(0.0, t.max(0.0))
    }

    /// pg_dump -Fc bytes of the sensor table and of the rest (record tables and the interned apps' text rows).
    fn dump_parts(&self, sensor_rows: f64, payload: f64, records: f64) -> (f64, f64) {
        (sensor_rows * self.c("dump.per_row_bytes") + payload * self.c("dump.payload_factor"),
            records * self.c("dump.records_ratio") + self.lookup_rows() * self.c("dump.lookup_bytes_per_row"))
    }

    fn item115_motion_day(&self) -> Option<(f64, f64)> {
        let c = self.cfg;
        if c.schema != Schema::default() || !c.study.screen_on_only || c.study.screen_on_hours != 8.0 {
            return None;
        }
        let motions = |s: &&Sensor| s.on && s.mode == SensorMode::Schedule;
        let defaults = Sensor::defaults();
        if !c.sensors.iter().filter(motions).eq(defaults.iter().filter(motions)) {
            return None;
        }
        let da = self.devices_for(Platform::Android);
        let mut readings = 0.0;
        let mut rows = 0.0;
        let mut payload = 0.0;
        for s in self.sensors().into_iter().filter(|s| s.active_s < 86400.0) {
            readings += s.readings * da;
            rows += s.bursts * da;
            payload += s.payload * s.bursts * da;
        }
        Some((readings, self.dump_parts(rows, payload, 0.0).0))
    }

    /// (bytes per location: the most the end of the study holds; provenance; one full backup; bytes after the last
    /// backup's expire, which pgBackRest's peak exceeds by a full and its chain)
    fn backups(&self, base: &BackupBase) -> (f64, Vec<String>, f64, f64) {
        let BackupBase { db, sensor_rows, payload, records, wal_day, days, sensor_groups, sensor_chunks, ref growing, repack_wal, repack_copy, erase_reach, devices_day } = *base;
        let b = &self.cfg.backup;
        let (dump_sensor, dump_rec) = self.dump_parts(sensor_rows, payload, records);
        let dump_full = dump_sensor + dump_rec;
        let grow = |t: f64| (t / days.max(1e-9)).clamp(0.0, 1.0);
        // a dump leaves out the participants erased before it: erasures at the study's rate, each taking a
        // participant's rows out of every later set (a file-level copy still holds them until a repack)
        let participants = (self.participants_for(Platform::Android) + self.participants_for(Platform::Ios)).max(1.0);
        let erase_rate = self.cfg.study.erasures_per_month / 30.44;
        let kept = |t: f64| (1.0 - erase_rate * t.max(0.0) / participants).clamp(0.0, 1.0);
        let mut prov = vec![self.tag("dump.per_row_bytes"), self.tag("dump.payload_factor"), self.tag("dump.records_ratio"), self.tag("dump.lookup_bytes_per_row")];
        let partition_days = self.partition_days();
        if b.engine == BackupEngine::PgdumpRestic && self.cfg.run.is_none() && partition_days <= 7.0 {
            let start = self.collection_start_utc();
            match crate::backup_calendar::nightly_schedule(start, days, [b.keep_days, b.keep_weeks, b.keep_months], partition_days > 0.0) {
                Ok(schedule) => {
                    let per_day = dump_sensor / days.max(1e-9);
                    let r = self.c("backup.restic_vs_retained");
                    let closed_key = "backup.item115_motion_closed_repo_bytes_per_reading";
                    let open_key = "backup.item115_motion_open_repo_bytes_per_reading";
                    let (closed_per_day, open_per_day) =
                        if let Some((closed_motion, open_motion)) = self.at.try_get(closed_key).zip(self.at.try_get(open_key))
                            && closed_motion > 0.0 && open_motion > 0.0
                            && let Some((readings, generic)) = self.item115_motion_day()
                            && readings > 0.0
                        {
                            let other = (per_day - generic).max(0.0) * r;
                            prov.push(self.tag(closed_key));
                            prov.push(self.tag(open_key));
                            prov.push("rule: item 115 prices the matching six motion streams; other sensors and records use the generic dump coefficients. Each retained open dump is priced at fresh repository growth.".into());
                            (other + readings * closed_motion, other + readings * open_motion)
                        } else {
                            (per_day * r, per_day * r)
                        };
                    let record_key = "backup.item115_android_record_repo_bytes_per_device_day";
                    let record_day = if self.cfg.study.ios_devices == 0
                        && self.cfg.schema.record_extra_indexes == 0
                        && self.cfg.events == EventTable::defaults()
                        && let Some(rate) = self.at.try_get(record_key).filter(|&rate| rate > 0.0)
                    {
                        const FIXTURE_UPLOADS_PER_DEVICE_DAY: f64 = 635.0;
                        let modeled_uploads = self.uploads_per_device_day(Platform::Android);
                        let adjustment = (modeled_uploads / FIXTURE_UPLOADS_PER_DEVICE_DAY).max(1.0);
                        prov.push(self.tag(record_key));
                        prov.push(format!("planning allowance: the all-Android V23 record archive had {FIXTURE_UPLOADS_PER_DEVICE_DAY:.0} uploads per device-day. The study schedules {modeled_uploads:.1}; scale the entire archive upward when its upload rate is higher."));
                        rate * adjustment * self.devices_for(Platform::Android)
                    } else {
                        dump_rec * r / days.max(1e-9)
                    };
                    let nightly: Vec<_> = schedule.snapshots.iter().map(|s| {
                        (open_per_day * s.open_days + record_day * s.covered_days) * kept(s.covered_days)
                    }).collect();
                    let peak = schedule.snapshots.iter().enumerate().map(|(i, s)| {
                        let closed = closed_per_day * s.closed_days * kept(s.covered_days);
                        closed + nightly[i] + s.prior_retained.iter().map(|&j| nightly[j]).sum::<f64>()
                    }).fold(0.0, f64::max);
                    let terminal = closed_per_day * schedule.terminal_closed_days * kept(days)
                        + schedule.snapshots.iter().zip(&nightly).filter(|(s, _)| s.retained).map(|(_, &n)| n).sum::<f64>();
                    prov.push(self.tag("backup.restic_vs_retained"));
                    let origin = if self.cfg.study.start_utc.is_some() { "configured" } else { "illustrative" };
                    prov.push(format!("computed: nightly 03:00 UTC after completed weeks are closed; retain daily, ISO-week and monthly snapshots; {origin} collection start {start}"));
                    prov.push("planning estimate: before retention includes the new nightly set and the previous night's retained sets; restic prune workspace needs a separate allowance".into());
                    return (peak, prov, dump_full, terminal);
                }
                Err(e) => prov.push(format!("assumed: exact nightly schedule unavailable ({e}); uses average retention intervals")),
            }
        }
        // Average retention intervals for the other logical backup options and historical replays.
        let mut sets: Vec<f64> = (0..b.keep_days).map(|k| k as f64)
            .chain((0..b.keep_weeks).map(|j| if j == 0 { 0.0 } else { 7.0 * j as f64 - 3.0 }))
            .chain((0..b.keep_months).map(|j| if j == 0 { 0.0 } else { (30.44 * j as f64 - 15.22).round() }))
            .collect();
        sets.sort_by(|a, b| a.total_cmp(b));
        sets.dedup();
        match b.engine {
            BackupEngine::PgdumpFull => {
                let total: f64 = sets.iter().map(|&back| dump_full * grow(days - back) * kept(days - back)).sum();
                prov.push("rule: one full -Fc per retained set (15/5/4), each the size of the database at its date".into());
                (total, prov, dump_full, total)
            }
            BackupEngine::PgdumpPartitioned | BackupEngine::PgdumpRestic => {
                // a set taken at day t holds the open partition's sensor data (t - closed_days(t) days of it) and the
                // records; partitions closed by the end were dumped once and kept. An unpartitioned table never
                // closes, so every set holds all of it (as PgdumpFull)
                let per_day = dump_sensor / days.max(1e-9);
                // a closed partition's file is dumped again after an erasure deletes from it (bench item 42), so the kept
                // file is the latest
                let closed = per_day * self.closed_days(days) * kept(days);
                let per_set: f64 = sets.iter().map(|&back| {
                    let t = days - back;
                    if t <= 0.0 { 0.0 } else { (per_day * (t - self.closed_days(t)) + dump_rec * grow(t)) * kept(t) }
                }).sum();
                prov.push("rule: closed partitions dumped once and kept; each retained set (15/5/4) holds the open partition's days and the records".into());
                if b.engine == BackupEngine::PgdumpPartitioned {
                    (closed + per_set, prov, dump_full, closed + per_set)
                } else {
                    let r = self.c("backup.restic_vs_retained");
                    prov.push(self.tag("backup.restic_vs_retained"));
                    prov.push("rule: restic repository = the same retained files x the measured repository / retained ratio".into());
                    ((closed + per_set) * r, prov, dump_full, (closed + per_set) * r)
                }
            }
            BackupEngine::Pgbackrest => {
                let ratio = self.c("backup.pgbackrest_ratio");
                let cluster = self.c("backup.pgbackrest_cluster_bytes");
                prov.push(self.tag("backup.pgbackrest_ratio"));
                prov.push(self.tag("backup.pgbackrest_cluster_bytes"));
                prov.push(self.tag("backup.wal_archive_ratio"));
                // day d = 1..days: a full on day 1 and every full_every_days, an incremental on the other days
                let f = b.full_every_days.max(1.0).round();
                let n = days.max(1.0).round();
                let is_full = |d: f64| ((d - 1.0) % f).abs() < 0.5;
                let full_at = |d: f64| db * grow(d) * ratio + cluster;
                // An incremental copies what changed since the last backup. Every growing relation adds the day's
                // growth, and an insert-triggered vacuum modifies pages added before the backup (vacuum_rewrite, with
                // autovacuum_vacuum_insert_scale_factor of the relation's size: the open partition's heap and TOAST,
                // each record table). Without block incremental it copies each changed 1 GiB segment file whole:
                // from the segment holding the oldest rewritten page to the end; the sensor primary key, whose
                // inserts land throughout it (stream first), whole; a relation that started since (a new partition)
                // whole; and every segment of the closed partitions on a day an erasure deletes from them. With
                // block incremental (repo-block=y; it works on pg_tde's encrypted pages: the 30-day Percona run cut
                // incrementals from 276 to 47 MB a day) it copies the changed blocks: growth + rewrite + the index
                // and visibility-map pages, measured per device-day (backup.block_incr_residual_per_device_day), and
                // never more than the whole-segment copy.
                // the partitions' reloptions: the heap's, and the TOAST relation's own (toast.*; a table's reloption
                // does not reach its TOAST table), on its chunk rows
                let sf = self.cfg.postgres.autovacuum_vacuum_insert_scale_factor.max(0.0);
                let toast_sf = self.cfg.postgres.toast_vacuum_insert_scale_factor.max(0.0);
                let rows_day = sensor_rows / days.max(1e-9);
                let chunks_day = sensor_chunks / days.max(1e-9);
                let residual = if b.block_incremental {
                    prov.push(self.tag("backup.block_incr_residual_per_device_day"));
                    self.c("backup.block_incr_residual_per_device_day") * devices_day
                } else {
                    0.0
                };
                // (whole-segment copy, changed blocks) of a relation that holds `now` bytes and held `before` at the last
                // backup; `vacuumed`: the relation's pages are vacuumed on insert (heaps), `spread`: inserts reach
                // every segment (the sensor primary key)
                let changed = |now: f64, before: f64, vacuumed: bool, spread: bool, rows_day: f64, sf: f64| -> (f64, f64) {
                    if now <= 0.0 || now == before {
                        (0.0, 0.0)
                    } else if now < before {
                        (now, now)
                    } else {
                        let g = now - before;
                        let rw = if vacuumed { vacuum_rewrite(sf * (before + g / 2.0) + if rows_day > 0.0 { 1000.0 * g / rows_day } else { 0.0 }, g).min(before) } else { 0.0 };
                        let whole = if spread { now } else { now - ((before - rw).max(0.0) / SEGMENT).floor() * SEGMENT };
                        (whole, g + rw)
                    }
                };
                let sensor_total: f64 = sensor_groups.iter().sum();
                let open_at = |d: f64| (d - self.closed_days(d)) / days.max(1e-9);
                let incr_at = |d: f64| {
                    let (open, prev) = (open_at(d), open_at(d - 1.0));
                    // a partition boundary inside the interval (d - 1, d]: the partition open at the last backup took
                    // writes up to the boundary and then closed, and the new one started (Sol, db279ed1: a weekly
                    // partition closing on an incremental day had lost its last day's writes). Changes are counted
                    // per partition: the old one from its size at the last backup to its final size, the new one whole.
                    let (c0, c1) = (self.closed_days(d - 1.0), self.closed_days(d));
                    let crossed = c1 > c0 + 1e-9;
                    let old_end = (c1 - c0) / days.max(1e-9);
                    let mut whole = 0.0;
                    let mut blocks = 0.0;
                    // bytes written that day, which a block incremental copies at the least
                    let mut grown = 0.0;
                    for (i, g) in sensor_groups.iter().enumerate() {
                        // heap and TOAST are vacuumed (the heap on its rows at the reloption, the TOAST on its chunks at
                        // the server's setting); the TOAST index appends (chunk ids rise); the primary key is spread
                        let (rd, f) = match i { 0 => (rows_day, sf), 1 => (chunks_day, toast_sf), _ => (0.0, 0.0) };
                        let parts = if crossed {
                            let (w1, k1) = changed(g * old_end, g * prev, i < 2, i == 3, rd, f);
                            let new = g * open;
                            grown += g * (old_end - prev).max(0.0) + new;
                            (w1 + new, k1 + new)
                        } else {
                            grown += g * (open - prev).max(0.0);
                            changed(g * open, g * prev, i < 2, i == 3, rd, f)
                        };
                        whole += parts.0;
                        blocks += parts.1;
                    }
                    for r in growing.iter() {
                        let (w, k) = changed(r.bytes * grow(d), r.bytes * grow(d - 1.0), r.vacuumed, r.spread, r.rows_day, r.sf);
                        whole += w;
                        blocks += k;
                        grown += r.bytes * (grow(d) - grow(d - 1.0)).max(0.0);
                    }
                    // the closed partitions an erasure deleted from that day, and the partitions repacked that day
                    let erased = erase_rate * erase_reach * sensor_total * self.closed_days(d) / days.max(1e-9) + repack_copy / days.max(1e-9);
                    // the residual's low end is negative (one chain's mean, Neon 90d6ef01): an incremental still copies
                    // every page written since the last backup, so it is at least the day's growth
                    if b.block_incremental { (blocks + residual).max(grown).min(whole) + erased } else { whole + erased }
                };
                // the repository on day t after expire: the last retention_full fulls, the incrementals since the
                // oldest of them, and WAL from the oldest's start; at a full, before expire, one more full and its
                // chain are still there (pgBackRest expires after a successful backup)
                let fulls: Vec<f64> = (1..=n as i64).map(|d| d as f64).filter(|d| is_full(*d)).collect();
                let state = |t: f64, keep: usize| -> f64 {
                    let done: Vec<f64> = fulls.iter().cloned().filter(|d| *d <= t).collect();
                    let kept: Vec<f64> = done.iter().rev().take(keep).cloned().collect();
                    let oldest = kept.last().cloned().unwrap_or(1.0);
                    let fb: f64 = kept.iter().map(|d| full_at(*d)).sum();
                    let ib: f64 = (oldest as i64..=t as i64).map(|d| d as f64).filter(|d| !is_full(*d)).map(incr_at).sum();
                    // archived WAL since the oldest kept full, the repacks' share of it included
                    let wal = if b.wal_archive { ((t - oldest + 1.0) * wal_day + repack_wal * ((t - oldest + 1.0) / days.max(1e-9)).min(1.0)) * self.c("backup.wal_archive_ratio") } else { 0.0 };
                    fb + ib + wal
                };
                let keep = b.retention_full.max(1) as usize;
                let last_full = fulls.last().cloned().unwrap_or(1.0);
                let peak = state(n, keep).max(state(last_full, keep + 1));
                prov.push(if b.block_incremental { "rule: retained fulls + block incrementals (the day's growth, the pages an insert-triggered vacuum rewrote after their backup, and an index and map residual per device-day fitted against item 41's repository growth (backup.block_incr_residual_per_device_day: the repository's compressed bytes less the modeled growth and vacuum rewrites, not observed page changes), at most the whole-segment copy; an erasure's partitions and a repacked partition whole) + archived WAL since the oldest full; the peak holds one more full before expire" } else { "rule: retained fulls + incrementals (the changed 1 GiB segment files, whole, from the oldest page a vacuum rewrote; the sensor primary key whole) + archived WAL since the oldest full; the peak holds one more full before expire" }.into());
                if repack_wal > 0.0 && b.wal_archive {
                    prov.push("rule: the repacks' WAL is archived, and a repacked partition is copied again by the next incremental; both counted inside the retention window".into());
                }
                (peak, prov, full_at(n), state(n, keep))
            }
        }
    }

    fn backup_times(&self, db: f64, full: f64, wal_day: f64, days: f64) -> (f64, f64) {
        let h = &self.cfg.host;
        let speed = h.cpu_speed_factor.max(0.05);
        let disk = (h.backup_disk_write_mb_s * MB).max(1.0);
        match self.cfg.backup.engine {
            BackupEngine::Pgbackrest => {
                let rate = (self.c("maint.pgbackrest_bytes_per_s") * speed).min(disk).min(h.data_disk_read_mb_s * MB);
                let rrate = (self.c("maint.pgbackrest_restore_bytes_per_s") * speed).min(h.data_disk_write_mb_s * MB);
                // a measured run restores the files only; a real restore also replays the WAL since the full
                let replay = if self.cfg.run.is_none() && self.cfg.backup.wal_archive { wal_day * self.cfg.backup.full_every_days.min(days) * 0.5 / (self.c("maint.wal_replay_bytes_per_s") * speed) } else { 0.0 };
                (full / rate, full / rrate + replay)
            }
            _ => {
                let dump = (self.c("maint.pg_dump_bytes_per_s") * speed).min(disk);
                let import = db * self.c("maint.pg_restore_s_per_byte") / speed;
                (db / dump, import.max(db / (h.data_disk_write_mb_s * MB).max(1.0)))
            }
        }
    }

    fn ram(&mut self, rho: f64) {
        let sec = "RAM";
        let p = &self.cfg.postgres;
        let c = &self.cfg.containers;
        let shm = p.shared_buffers_mb * MIB + p.wal_buffers_mb * MIB + self.c("ram.shm_base") + self.c("ram.shm_per_connection") * p.max_connections as f64;
        let conns = match self.cfg.run.as_ref().filter(|r| r.idle_connections > 0) {
            Some(r) => r.idle_connections as f64,
            None => (c.pool_size as f64 + 4.0).min(p.max_connections as f64),
        };
        let idle = conns * self.c("ram.backend_idle_bytes");
        let heavy = self.cfg.workload.concurrent_heavy_queries as f64;
        let active = heavy * (self.c("ram.backend_active_bytes") + self.c("ram.heavy_query_work_mems") * p.work_mem_mb * MIB);
        let avwm = if p.autovacuum_work_mem_mb < 0.0 { p.maintenance_work_mem_mb } else { p.autovacuum_work_mem_mb } * MIB;
        let maint = p.maintenance_work_mem_mb * MIB + avwm * p.autovacuum_max_workers as f64;
        let pg_peak = shm + idle + active + maint;
        let rp = vec![self.tag("ram.shm_base"), self.tag("ram.backend_idle_bytes"), self.tag("ram.backend_active_bytes"), self.tag("ram.heavy_query_work_mems"), "planning bound: work_mem allocations per heavy query, autovacuum workers x their work memory".into()];
        self.out("ram.pg.shared_memory", sec, "PostgreSQL shared memory (shared_buffers + WAL buffers + fixed)", Unit::Bytes, shm, vec![self.tag("ram.shm_base"), self.tag("ram.shm_per_connection")]);
        self.out("ram.pg.idle_backends", sec, format!("PostgreSQL idle backends ({conns:.0})"), Unit::Bytes, idle, vec![self.tag("ram.backend_idle_bytes")]);
        self.out("ram.pg.active_queries", sec, "Heavy queries (work_mem x 3 each, PGTune's planning count)", Unit::Bytes, active, vec![self.tag("ram.backend_active_bytes")]);
        self.out("ram.pg.maintenance", sec, "maintenance_work_mem + autovacuum workers' work memory", Unit::Bytes, maint, vec!["settings".into()]);
        self.out("ram.pg.peak", sec, "PostgreSQL planning bound (every heavy query at 3 x work_mem, all maintenance at once)", Unit::Bytes, pg_peak, rp.clone());
        // shared buffers are resident once touched: the data written or read, up to shared_buffers
        let touched = (p.shared_buffers_mb * MIB).min(self.db_bytes) + p.wal_buffers_mb * MIB + self.c("ram.shm_base") + self.c("ram.shm_per_connection") * p.max_connections as f64;
        let pg_typ = touched + idle + heavy * self.c("ram.backend_active_bytes");
        self.out("ram.pg.shm_touched", sec, "PostgreSQL shared memory resident (buffers touched)", Unit::Bytes, touched, vec![self.tag("ram.shm_base"), "rule: min(shared_buffers, database bytes)".into()]);
        self.out("ram.pg.typical", sec, format!("PostgreSQL under load ({heavy:.0} concurrent exports + idle pool)"), Unit::Bytes, pg_typ, vec![self.tag("ram.backend_active_bytes"), self.tag("ram.backend_idle_bytes")]);
        let backend = self.c("ram.container_idle.backend");
        self.out("ram.backend", sec, "Backend (JVM) container, idle as measured", Unit::Bytes, backend, vec![self.tag("ram.container_idle.backend"), "not validated under load: the redesigned backend is not built".into()]);
        self.out("ram.backend_limit", sec, "Backend container limit (worst case)", Unit::Bytes, c.backend_mem_limit_mb * MIB, vec!["setting".into()]);
        self.out("ram.web", sec, "Web (Caddy) container, idle as measured", Unit::Bytes, self.c("ram.container_idle.web"), vec![self.tag("ram.container_idle.web")]);
        self.out("ram.backup_container", sec, "Backup container, idle as measured", Unit::Bytes, self.c("ram.container_idle.backup"), vec![self.tag("ram.container_idle.backup")]);
        let mon: f64 = if self.cfg.host.monitoring { c.monitoring_mem_limits_mb.iter().sum::<f64>() * MIB } else { 0.0 };
        if self.cfg.host.monitoring {
            self.out("ram.monitoring", sec, "Monitoring overlay (sum of limits)", Unit::Bytes, mon, vec!["assumed:limits from selfhost/overlays/monitoring.yml".into()]);
        }
        // the backend's heap can grow to Xmx; its container needs room above that for metaspace, threads and buffers
        self.out("ram.backend_xmx_share", sec, "Backend Xmx as a share of its container limit", Unit::Ratio, c.backend_xmx_mb / c.backend_mem_limit_mb.max(1.0), vec!["settings".into()]);
        let total_peak = pg_peak + c.backend_mem_limit_mb * MIB + c.web_mem_limit_mb * MIB + c.backup_mem_limit_mb * MIB + mon;
        let total_typ = pg_typ + backend + self.c("ram.container_idle.web") + self.c("ram.container_idle.backup") + mon * self.c("ram.monitoring_typical_share");
        self.out("ram.total_typical", sec, "All containers, typical", Unit::Bytes, total_typ, vec!["sum".into(), self.tag("ram.monitoring_typical_share")]);
        self.out("ram.total_worst", sec, "PostgreSQL's planning bound plus every other container's limit", Unit::Bytes, total_peak, vec!["sum: ram.pg.peak (not PostgreSQL's container limit) + backend, web, backup and monitoring limits".into()]);
        let _ = rho;
    }
}

/// Layout helpers for tests and the page: the burst row and the record tables as the model builds them.
pub mod layout {
    use super::*;
    fn ev<'a>(cfg: &'a Config, c: &'a Coefficients) -> Ev<'a> {
        Ev { cfg, inline: None, at: At::new(c, Variant::Mid), outs: Vec::new(), db_bytes: 0.0 }
    }
    /// Columns of a burst row with the payload as given.
    pub fn burst_row(cfg: &Config, pay: Col) -> Vec<Col> {
        let c = Coefficients::from_vec(vec![], "none");
        ev(cfg, &c).burst_row(pay)
    }
    /// (aligned heap tuple length, payload in TOAST) for a payload of `p` bytes.
    pub fn burst_tuple(cfg: &Config, p: usize) -> (usize, bool) {
        let c = Coefficients::from_vec(vec![], "none");
        ev(cfg, &c).burst_tuple(p)
    }
    /// (columns, primary key) of a record table.
    pub fn record_columns(cfg: &Config, layout: &str) -> (Vec<Col>, Vec<Col>) {
        let c = Coefficients::from_vec(vec![], "none");
        ev(cfg, &c).record_columns(layout)
    }
}

/// Key bytes per reading, used by the page grid.
pub fn key_cost(kind: &str, share: f64, indexes: u32, coef: &Coefficients) -> f64 {
    let at = At::new(coef, Variant::Mid);
    let (heap, col, fill) = match kind {
        "4" => (4.0, pg::INT4, at.get("btree.leaf_fill.ascending")),
        "8" => (8.0, pg::INT8, at.get("btree.leaf_fill.ascending")),
        "16v4" => (16.0, pg::UUID, at.get("btree.leaf_fill.random")),
        "16v7" => (16.0, pg::UUID, at.get("btree.leaf_fill.ascending")),
        _ => (37.0, Col::Var(36), at.get("btree.leaf_fill.random")),
    };
    let item = pg::btree_item(&[col]) as f64 * pg::BLCKSZ / pg::BTREE_USABLE as f64;
    (heap + indexes as f64 * item / fill) / share.max(1.0)
}

/// RESULTS.md Step 2 rows the model is tested against (data/results-checks.toml), as JSON.
pub fn results_checks_json() -> String {
    let v: toml::Value = toml::from_str(include_str!("../data/results-checks.toml")).unwrap_or(toml::Value::Table(Default::default()));
    serde_json::to_string(&v).unwrap_or_default()
}

/// Evaluate the model on a configuration.
pub fn evaluate(cfg: &Config, coef: &Coefficients) -> Report {
    evaluate_study(cfg, coef, None)
}

pub const INLINE_SOURCE: &str = "Projection from inputs/bench/logs/usage_holdout.json, 59,100 synthetic events with one original UUID each. Table and index rates assume similar text widths and page occupancy.";
pub const INLINE_SCOPE: &str = "Inline Android usage projection. Whole installations, WAL, backups and recovery peaks remain unvalidated. WAL uses generic record assumptions.";

pub const SCREEN_TIME_SOURCE: &str = "Projection from inputs/bench/logs/ios-screen-time.json, 28,300,500 synthetic Screen Time captures with one ID each. The range uses the lower and higher rates for each heap and index across this run and an 18,867-row run. Actual sizes can fall outside it.";
pub const SCREEN_TIME_SCOPE: &str = "Screen Time captures and original IDs only. Mixed studies assign the shared ID TOAST page to Android. Whole installations, backups and recovery peaks remain unvalidated. Whole-study Screen Time WAL is unsupported. The WAL totals use generic record assumptions.";

pub fn models_screen_time(cfg: &Config) -> bool {
    cfg.study.ios_devices > 0 && cfg.events.iter().any(|e| e.on && e.layout == "ios_screen_time_captures")
}

pub fn evaluate_fresh(cfg: &Config, coef: &Coefficients) -> Result<Report, String> {
    if cfg.run.is_some() {
        return Err("Use a study configuration without recorded run conditions".into());
    }
    if cfg.maintenance.repack_tool == RepackTool::RepackConcurrently {
        return Err("REPACK (CONCURRENTLY) left a TOAST index unencrypted in the PG19 rehearsal. Use pg_repack for fresh projections.".into());
    }
    let problems = cfg.problems();
    if !problems.is_empty() {
        return Err(problems.join("\n"));
    }
    let android = models_usage(cfg);
    let ios = models_screen_time(cfg);
    if !android && !ios {
        return Ok(evaluate(cfg, coef));
    }
    let mut study = cfg.clone();
    for (enabled, layout, platform) in [
        (android, "android_usage_events", Platform::Android),
        (ios, "ios_screen_time_captures", Platform::Ios),
    ] {
        if !enabled {
            continue;
        }
        let mut events = study.events.iter_mut().filter(|e| e.on && e.layout == layout);
        let event = events.next().unwrap();
        if events.next().is_some() || event.platform != platform
            || !event.rows_per_device_day.is_finite() || event.rows_per_device_day < 0.0 {
            return Err(format!("Expected one {layout} family on {platform:?} with a finite, nonnegative daily rate"));
        }
        event.app_components = 0.0;
    }
    let fresh = Fresh {
        usage: android.then(UsageHoldout::load).transpose()?,
        screen_time: ios.then(|| serde_json::from_str(include_str!("../inputs/bench/logs/ios-screen-time.json")))
            .transpose().map_err(|e| e.to_string())?,
    };
    Ok(evaluate_study(&study, coef, Some(&fresh)))
}

fn evaluate_study(cfg: &Config, coef: &Coefficients, inline: Option<&Fresh>) -> Report {
    let mut runs: Vec<(Variant, Vec<O>, Vec<String>)> = Vec::new();
    for v in [Variant::Mid, Variant::Lo, Variant::Hi] {
        let mut ev = Ev { cfg, inline, at: At::new(coef, v), outs: Vec::new(), db_bytes: 0.0 };
        ev.run();
        let used = ev.at.used.borrow().iter().cloned().collect();
        runs.push((v, ev.outs, used));
    }
    let validation = crate::validation::status();
    let (mid, rest) = runs.split_first().unwrap();
    let mut outputs = Vec::new();
    for (i, o) in mid.1.iter().enumerate() {
        let mut lo = o.value;
        let mut hi = o.value;
        for r in rest {
            if let Some(x) = r.1.get(i)
                && x.key == o.key {
                    lo = lo.min(x.value);
                    hi = hi.max(x.value);
                }
        }
        outputs.push(Out {
            key: o.key.to_string(),
            section: o.section.to_string(),
            label: o.label.clone(),
            unit: o.unit,
            value: o.value,
            lo,
            hi,
            prov: o.prov.clone(),
            validation: if inline.is_some() {
                "Unvalidated for this inline study".into()
            } else {
                validation.get(o.key.as_str()).cloned().unwrap_or_else(|| "not validated: no run measured this output".into())
            },
        });
    }
    let checks = checks(cfg, &outputs);
    let t = crate::pgtune::web(cfg.postgres.mem_limit_mb, cfg.postgres.max_connections, cfg.host.cpu_cores.min(512));
    let p = &cfg.postgres;
    let recommended = vec![
        ("shared_buffers".into(), format!("{} MB", p.shared_buffers_mb), format!("{} MB", t.shared_buffers_mb)),
        ("effective_cache_size".into(), format!("{} MB", p.effective_cache_size_mb), format!("{} MB", t.effective_cache_size_mb)),
        ("work_mem".into(), format!("{} MB", p.work_mem_mb), format!("{} MB", t.work_mem_mb)),
        ("maintenance_work_mem".into(), format!("{} MB", p.maintenance_work_mem_mb), format!("{} MB", t.maintenance_work_mem_mb)),
        ("wal_buffers".into(), format!("{} MB", p.wal_buffers_mb), format!("{} MB", t.wal_buffers_mb)),
        ("max_wal_size".into(), format!("{} MB", p.max_wal_size_mb), format!("{} MB", t.max_wal_size_mb)),
    ];
    Report {
        title: format!(
            "Chronicle capacity report: {} Android + {} iOS devices, {} days, {}",
            cfg.study.android_devices,
            cfg.study.ios_devices,
            cfg.study.collection_days,
            if cfg.study.screen_on_only { format!("sensors while the screen is on {} h/day", cfg.study.screen_on_hours) } else { "sensors all day".into() }
        ),
        coefficients_generated: coef.generated.clone(),
        outputs,
        checks,
        recommended,
    }
}

pub const USAGE_SCOPE: &str = "These estimates use historical app lookups. Whole-installation sizing for inline Android usage is unsupported. The usage-forecast command estimates only the event and original ID tables, including their indexes and TOAST.";

pub fn models_usage(cfg: &Config) -> bool {
    cfg.study.android_devices > 0 && cfg.events.iter().any(|e| e.on && e.layout == "android_usage_events")
}

/// The status lines of a report: input problems, disk fit and free space, the REPACK guard, backup disks, memory and
/// throughput, from the outputs and the configuration (the page grid calls it once per disk choice).
pub fn checks(cfg: &Config, o: &[Out]) -> Vec<Check> {
    let g = |k: &str| o.iter().find(|x| x.key == k);
    let mut v = Vec::new();
    let mut push = |level: &str, text: String| v.push(Check { level: level.into(), text });
    if g("disk.records.client_record_ids").is_some() {
        if models_usage(cfg) {
            push("warn", INLINE_SCOPE.into());
        }
        if models_screen_time(cfg) {
            push("warn", SCREEN_TIME_SCOPE.into());
        }
    } else if models_usage(cfg) {
        push("warn", USAGE_SCOPE.into());
    }
    for p in cfg.problems() {
        push("fail", format!("Input: {p}"));
    }
    if let Some(f) = g("disk.data_disk_free") {
        let disk = cfg.host.data_disk_gb * GB;
        let used = disk - f.value;
        let level = if f.value < 0.0 { "fail" } else if used > 0.8 * disk { "warn" } else { "ok" };
        push(level, format!("Data disk: {} used of {} at the end ({:.0}%), {} free", crate::report::fmt_bytes(used), crate::report::fmt_bytes(disk), 100.0 * used / disk, crate::report::fmt_bytes(f.value)));
    }
    if let (Some(f), Some(sc), Some(du)) = (g("disk.data_disk_free"), g("disk.restore_drill_scratch"), g("disk.pre_update_dump")) {
        for (what, x) in [("Restore drill scratch copy", sc.value), ("Pre-update dump", du.value)] {
            let level = if x > f.value { "warn" } else { "ok" };
            push(level, format!("{what}: needs {} on the data disk, {} free at the end{}", crate::report::fmt_bytes(x), crate::report::fmt_bytes(f.value),
                if level == "warn" { "; it does not fit unless pointed at another disk" } else { "" }));
        }
    }
    if let Some(f) = g("disk.data_disk_free_after_reserve").filter(|_| g("maint.repack_partition").is_some()) {
        let level = if f.value < 0.0 { "warn" } else { "ok" };
        push(level, if f.value < 0.0 {
            format!("Copy space for a REPACK (the measured space a rewrite of the largest partition takes, disk.repack_reserve; not PROPOSAL 12's guard, checked below): {} short", crate::report::fmt_bytes(-f.value))
        } else {
            format!("Copy space for a REPACK (the measured space a rewrite of the largest partition takes, disk.repack_reserve; not PROPOSAL 12's guard, checked below): {} free with it held", crate::report::fmt_bytes(f.value))
        });
    }
    // PROPOSAL 12's REPACK guard, apart from whether the collection fits: when it does not hold, the post-erasure
    // REPACK does not run and doctor reports the space it needs
    if let (Some(n), Some(f)) = (g("maint.repack_guard_data_disk"), g("disk.data_disk_free")) {
        // backups on the data disk: the archive's share of the guard lands there too
        let need = n.value + if cfg.host.backup_disk_gb <= 0.0 { g("maint.repack_guard_backup").map(|b| b.value).unwrap_or(0.0) } else { 0.0 };
        let level = if need > f.value { "warn" } else { "ok" };
        push(level, if level == "warn" {
            format!("REPACK guard (PROPOSAL 12) not met on the data disk: a rewrite of the largest partition needs {} free, {} free at the end ({} short); the post-erasure REPACK will not run and erased bytes stay until space is added",
                crate::report::fmt_bytes(need), crate::report::fmt_bytes(f.value), crate::report::fmt_bytes(need - f.value))
        } else {
            format!("REPACK guard (PROPOSAL 12) met on the data disk: needs {}, {} free at the end", crate::report::fmt_bytes(need), crate::report::fmt_bytes(f.value))
        });
    }
    if let (Some(need), Some(b)) = (g("maint.repack_guard_backup"), g("backup.per_location")) {
        let mut locs = Vec::new();
        if cfg.host.backup_disk_gb > 0.0 {
            locs.push(("backup location", cfg.host.backup_disk_gb * GB - b.value));
        }
        if cfg.backup.locations >= 2 && cfg.host.second_backup_disk_gb > 0.0 {
            locs.push(("second backup location", cfg.host.second_backup_disk_gb * GB - b.value));
        }
        // a location whose size is not given cannot be checked: said so, not passed
        if cfg.backup.locations >= 2 && cfg.host.second_backup_disk_gb <= 0.0 {
            push("warn", format!("REPACK guard (PROPOSAL 12) at the second backup location: not checked, its disk size is not given (host.second_backup_disk_gb); the rewrite's archived WAL needs {} free there", crate::report::fmt_bytes(need.value)));
        }
        for (what, free) in locs {
            let level = if need.value > free { "warn" } else { "ok" };
            push(level, format!("REPACK guard (PROPOSAL 12) {} at the {what}: the rewrite's archived WAL needs {}, {} free at the end",
                if level == "warn" { "not met" } else { "met" }, crate::report::fmt_bytes(need.value), crate::report::fmt_bytes(free)));
        }
    }
    if let (Some(b), true) = (g("backup.per_location"), cfg.host.backup_disk_gb > 0.0) {
        let disk = cfg.host.backup_disk_gb * GB;
        let level = if b.value > disk { "fail" } else if b.value > 0.8 * disk { "warn" } else { "ok" };
        push(level, format!("Backup disk: {} of {} ({:.0}%)", crate::report::fmt_bytes(b.value), crate::report::fmt_bytes(disk), 100.0 * b.value / disk));
    } else if cfg.host.backup_disk_gb <= 0.0 {
        push("warn", "Backups share the data disk: they do not cover a disk failure (3-2-1)".into());
    }
    if let Some(b) = g("backup.per_location").filter(|_| cfg.backup.locations >= 2) {
        if cfg.host.second_backup_disk_gb > 0.0 {
            let disk = cfg.host.second_backup_disk_gb * GB;
            let level = if b.value > disk { "fail" } else if b.value > 0.8 * disk { "warn" } else { "ok" };
            push(level, format!("Second backup location: {} of {} ({:.0}%)", crate::report::fmt_bytes(b.value), crate::report::fmt_bytes(disk), 100.0 * b.value / disk));
        } else {
            push("warn", format!("Second backup location: its disk size is not given (host.second_backup_disk_gb); it needs {}", crate::report::fmt_bytes(b.value)));
        }
    }
    if let Some(r) = g("ram.pg.peak") {
        let lim = cfg.postgres.mem_limit_mb * MIB;
        let level = if r.value > lim { "fail" } else if r.value > 0.75 * lim { "warn" } else { "ok" };
        push(level, format!("PostgreSQL planning scenario (every heavy query at 3 x work_mem, all maintenance at once; hash_mem_multiplier and parallel workers not counted) {} against its {} limit ({:.0}%): {}", crate::report::fmt_bytes(r.value), crate::report::fmt_bytes(lim), 100.0 * r.value / lim,
            if level == "fail" { "OOM kill possible" } else if level == "warn" { "above the 75% planning ceiling" } else { "fits for this query shape" }));
    }
    if let Some(t) = g("ram.total_worst") {
        let host = cfg.host.ram_gb * GB;
        let level = if t.value > host { "warn" } else { "ok" };
        push(level, format!("PostgreSQL's planning scenario plus every other container's limit, {} against {} of host RAM (not validated above a 0.5 GB database)", crate::report::fmt_bytes(t.value), crate::report::fmt_bytes(host)));
    }
    if let Some(h) = g("tput.headroom") {
        let level = if h.value < 1.0 { "fail" } else if h.value < 3.0 { "warn" } else { "ok" };
        push(level, format!("Insert headroom {:.1}x the peak arrival: PostgreSQL's write path only, as a Python client drove it in the runs (the backend's request handling, TLS and protobuf decode are not built or measured; the validation loads took up to 3.5 times this model's wall time, V12 31.4 s against 8.8 s, and pg_stat_statements puts PostgreSQL's statement time at 3-17% of each load's wall time)", h.value));
    }
    if let Some(c) = g("cpu.peak_ingest_cores") {
        let share = c.value / cfg.host.cpu_cores.max(1) as f64;
        let level = if share > 1.0 { "fail" } else if share > 0.7 { "warn" } else { "ok" };
        push(level, format!("Peak ingest uses {:.2} of {} cores ({:.0}%; 70% planning ceiling)", c.value, cfg.host.cpu_cores, 100.0 * share));
    }
    v
}

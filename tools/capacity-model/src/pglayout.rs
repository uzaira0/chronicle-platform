//! PostgreSQL on-disk layout, computed from the documented constants (PostgreSQL 19 docs: storage-page-layout,
//! storage-toast; source constants named below). Nothing here is fitted: these are the rules the server applies.
//!
//! - Page: 8192 B, header 24 B, line pointer 4 B per item.
//! - Heap tuple: header 23 B + null bitmap, rounded to MAXALIGN (8); columns aligned by typalign.
//! - Varlena: 1-byte header when the stored value is at most 126 B (unaligned), else 4-byte header (int-aligned);
//!   an out-of-line TOAST pointer is 18 B (VARHDRSZ_EXTERNAL 2 + varatt_external 16).
//! - TOAST: out of line when the tuple is wider than toast_tuple_target (default TOAST_TUPLE_THRESHOLD 2032 on 8 kB
//!   pages); chunks of at most TOAST_MAX_CHUNK_SIZE 1996 B, four chunk rows per page; the TOAST index is unique on
//!   (chunk_id oid, chunk_seq int4).
//! - Heap insert: the tuple goes to the current target page if PageGetHeapFreeSpace >= MAXALIGN(len) + the
//!   fillfactor reserve, else to a new page (next-fit; the free space map is empty until VACUUM).
//!   MaxHeapTuplesPerPage = 291.
//! - B-tree page: 8192 - 24 header - 16 special = 8152 B usable; leaf item = IndexTuple header 8 B + key, MAXALIGNed,
//!   plus a 4 B line pointer; rightmost leaf splits leave the left page at fillfactor 90 (BTREE_DEFAULT_FILLFACTOR),
//!   internal pages 70 (BTREE_NONLEAF_FILLFACTOR).
//! - Free space map: 3 pages for a relation of up to ~4,000 pages once VACUUM has run, one more page per ~4,069 heap
//!   pages; visibility map: one page per 32,672 heap pages.

pub const BLCKSZ: f64 = 8192.0;
pub const PAGE_HEADER: usize = 24;
pub const LP: usize = 4;
pub const MAXALIGN: usize = 8;
pub const TOAST_MAX_CHUNK: usize = 1996;
pub const MAX_HEAP_TUPLES: usize = 291;
pub const BTREE_USABLE: usize = 8192 - 24 - 16;
pub const TOAST_POINTER: usize = 18;
/// nbtsplitloc.c _bt_afternewitemoff: no "split after new item" for an item (with its line pointer) wider than
/// MAXALIGN(sizeof(IndexTupleData) + 2 * sizeof(int64)) + sizeof(ItemIdData) = 28 bytes.
pub const SPLIT_AFTER_NEW_MAX: usize = 28;

pub fn align(x: usize, a: usize) -> usize {
    x.div_ceil(a) * a
}

#[derive(Debug, Clone, Copy)]
pub enum Col {
    /// Fixed-width type: (length, alignment).
    Fixed(usize, usize),
    /// Variable-length value stored inline with this many data bytes.
    Var(usize),
    /// Variable-length value moved to TOAST: an 18-byte pointer in the row.
    External,
    Null,
}

pub const TIMESTAMPTZ: Col = Col::Fixed(8, 8);
pub const INT8: Col = Col::Fixed(8, 8);
pub const INT4: Col = Col::Fixed(4, 4);
pub const INT2: Col = Col::Fixed(2, 2);
pub const REAL: Col = Col::Fixed(4, 4);
pub const DATE: Col = Col::Fixed(4, 4);
pub const BOOL: Col = Col::Fixed(1, 1);
pub const UUID: Col = Col::Fixed(16, 1);
pub const OID: Col = Col::Fixed(4, 4);

/// (header bytes t_hoff, total tuple length before MAXALIGN) of a heap tuple with these columns.
pub fn heap_tuple(cols: &[Col]) -> (usize, usize) {
    let mut off = 0usize;
    let mut nulls = false;
    for c in cols {
        match *c {
            Col::Null => nulls = true,
            Col::Fixed(len, a) => off = align(off, a) + len,
            Col::Var(n) => {
                if n < 127 {
                    off += 1 + n
                } else {
                    off = align(off, 4) + 4 + n
                }
            }
            Col::External => off += TOAST_POINTER,
        }
    }
    let hdr = 23 + if nulls { cols.len().div_ceil(8) } else { 0 };
    let hoff = align(hdr, MAXALIGN);
    (hoff, hoff + off)
}

/// Bytes an index tuple takes on a leaf page with these key columns, line pointer included.
pub fn btree_item(cols: &[Col]) -> usize {
    let mut off = 8usize; // IndexTupleData header
    for c in cols {
        match *c {
            Col::Fixed(len, a) => off = align(off, a) + len,
            Col::Var(n) => off += if n < 127 { 1 + n } else { 4 + n },
            Col::External | Col::Null => {}
        }
    }
    align(off, MAXALIGN) + LP
}

/// Places `n` rows of the repeating tuple-length pattern `lens` as PostgreSQL does (RelationGetBufferForTuple: the
/// target page, then the free space map, else a new page) and calls `placed(row, page, pages before the row)`. Returns the pages'
/// free bytes.
fn place_rows(lens: &[usize], n: usize, fillfactor: u32, mut placed: impl FnMut(usize, usize, usize)) -> Vec<usize> {
    // when a row does not fit, the target page's free space goes into the free space map (categories of 32 bytes,
    // rounded down) and a page the map says has room (a request rounded up to a category) is taken, else the
    // relation is extended. Small rows so fill the gaps that large ones leave.
    const CAT: usize = 32;
    let reserve = (8192 * (100 - fillfactor.min(100)) as usize) / 100;
    let empty = 8192 - PAGE_HEADER;
    let mut free: Vec<usize> = vec![empty];
    let mut items: Vec<usize> = vec![0];
    let mut fsm: Vec<Vec<usize>> = vec![Vec::new(); 8192 / CAT + 1];
    let mut target = 0usize;
    let fits = |free: usize, items: usize, len: usize| items < MAX_HEAP_TUPLES && free.saturating_sub(LP) >= len + if items == 0 { 0 } else { reserve };
    for i in 0..n {
        let len = lens[i % lens.len()];
        let before = free.len();
        if !fits(free[target], items[target], len) {
            fsm[free[target] / CAT].push(target);
            let need = (len + LP + reserve).div_ceil(CAT);
            let mut found = None;
            'search: for c in need.min(fsm.len() - 1)..fsm.len() {
                while let Some(pg) = fsm[c].pop() {
                    // the map can be stale: a page that has since been used is checked again
                    if free[pg] / CAT != c {
                        continue;
                    }
                    if fits(free[pg], items[pg], len) {
                        found = Some(pg);
                        break 'search;
                    }
                    fsm[free[pg] / CAT].push(pg);
                    break;
                }
            }
            target = match found {
                Some(pg) => pg,
                None => {
                    free.push(empty);
                    items.push(0);
                    free.len() - 1
                }
            };
        }
        free[target] -= len + LP;
        items[target] += 1;
        placed(i, target, before);
    }
    free
}

/// Heap pages for rows inserted in order with the given MAXALIGNed tuple lengths, at this fillfactor, placed as
/// PostgreSQL places them (target page, then the free space map).
/// `lens` is a repeating pattern standing for the whole table; the result scales it to `rows`.
pub fn heap_pages(lens: &[usize], rows: f64, fillfactor: u32) -> f64 {
    if rows <= 0.0 || lens.is_empty() {
        return 0.0;
    }
    let sim = (rows.ceil() as usize).clamp(1, 20_000);
    let free = place_rows(lens, sim, fillfactor, |_, _, _| {});
    let empty = 8192 - PAGE_HEADER;
    // the last page is partly filled; scale the pages and keep one partial page
    let full = (free.len() - 1) as f64 + (empty - free[free.len() - 1]) as f64 / empty as f64;
    let per_row = full / sim as f64;
    (per_row * rows).ceil().max(1.0)
}

/// Pages that existed before a checkpoint and receive a row before the next one, per checkpoint interval of
/// `interval` rows: each logs a full-page image on its first change after the checkpoint (pages the interval
/// creates log none). With rows of varied length the free space map sends rows back into older pages' gaps, so this
/// is far more than the one target page (V9: 42 TOAST and 20 heap images per checkpoint). Averaged over the
/// intervals of a long load after the first.
pub fn heap_pages_touched_per_interval(lens: &[usize], interval: f64, fillfactor: u32) -> f64 {
    if lens.is_empty() || interval <= 0.0 {
        return 0.0;
    }
    use crate::memo::{KeyBuilder, kind};
    let k = KeyBuilder::new(kind::PAGES_TOUCHED).us(lens).u(interval.round() as u64).u(fillfactor as u64).key();
    crate::memo::get_or(k, || pages_touched_run(lens, interval, fillfactor))
}

fn pages_touched_run(lens: &[usize], interval: f64, fillfactor: u32) -> f64 {
    // An interval longer than the simulation's third is simulated at that length (Neon, 90d6ef01: above 200,000 rows
    // the simulation ran under two intervals and returned 0, one page in the caller). The free space map hands out the
    // pages most recently closed with room, so the older pages an interval reaches are those closed late in the one
    // before it: the count stops growing with the interval once it is long (tests: pages_touched_saturate).
    const MAX_SIM: usize = 400_000;
    let iv = (interval.round() as usize).clamp(1, MAX_SIM / 3);
    let n = (iv * 12).clamp(20_000, MAX_SIM);
    let intervals = n / iv;
    if intervals < 2 {
        return 0.0;
    }
    // the distinct older pages each interval reaches: a page counts once per interval (the interval that last
    // touched it is kept per page)
    let mut last: Vec<usize> = Vec::new();
    let mut seen = 0usize;
    let mut cur = 0usize;
    let mut pages_at_start = 1usize;
    let mut touched: Vec<usize> = Vec::new();
    place_rows(lens, intervals * iv, fillfactor, |i, page, npages| {
        if i % iv == 0 {
            if i > 0 {
                touched.push(seen);
            }
            seen = 0;
            cur += 1;
            pages_at_start = npages;
        }
        if page < pages_at_start {
            if last.len() <= page {
                last.resize(page + 1, 0);
            }
            if last[page] != cur {
                last[page] = cur;
                seen += 1;
            }
        }
    });
    touched.push(seen);
    let rest = &touched[1..];
    rest.iter().sum::<usize>() as f64 / rest.len().max(1) as f64
}

/// TOAST chunk tuple lengths (MAXALIGNed) for one out-of-line value of `n` bytes.
pub fn toast_chunks(n: usize) -> Vec<usize> {
    let mut v = Vec::new();
    let mut left = n;
    while left > 0 {
        let c = left.min(TOAST_MAX_CHUNK);
        // chunk tuple: header 24 + chunk_id oid 4 + chunk_seq int4 4 + chunk_data bytea (4-byte header unless short)
        let (_, len) = heap_tuple(&[OID, INT4, Col::Var(c)]);
        v.push(align(len, MAXALIGN));
        left -= c;
    }
    v
}

/// Size of one B-tree: (leaf pages, internal pages + metapage). `fill` is the leaf fill after the insert pattern.
/// Internal pages above `leaves` leaf pages, plus the metapage.
pub fn btree_upper(leaves: f64, item: usize) -> f64 {
    let per_internal = ((BTREE_USABLE as f64 * 0.70) / item as f64).floor().max(2.0);
    let mut level = leaves;
    let mut internal = 0.0;
    while level > 1.0 {
        level = (level / per_internal).ceil();
        internal += level;
    }
    internal + 1.0
}

pub fn btree_pages(entries: f64, item: usize, fill: f64) -> (f64, f64) {
    if entries <= 0.0 {
        return (0.0, 1.0); // metapage only
    }
    let per_leaf = ((BTREE_USABLE as f64 * fill) / item as f64).floor().max(1.0);
    let leaves = (entries / per_leaf).ceil();
    // internal levels: pivots are about the key's size (suffix truncation makes them smaller; ignored)
    let per_internal = ((BTREE_USABLE as f64 * 0.70) / item as f64).floor().max(2.0);
    let mut level = leaves;
    let mut internal = 0.0;
    while level > 1.0 {
        level = (level / per_internal).ceil();
        internal += level;
    }
    (leaves, internal + 1.0)
}

/// Free space map and visibility map pages of a heap after VACUUM.
pub fn map_pages(heap_pages: f64, vacuumed: bool) -> f64 {
    if !vacuumed || heap_pages <= 0.0 {
        return 0.0;
    }
    let fsm = 2.0 + (heap_pages / 4069.0).ceil();
    let vm = (heap_pages / 32672.0).ceil();
    fsm + vm
}

#[cfg(test)]
mod tests {
    #[test]
    fn pages_touched_saturate() {
        // TOAST chunks of varied payloads (full chunks and a tail of each value): the older pages an interval reaches
        // stop growing with the interval, and an interval above the simulated length is not 0 (it was, Neon 90d6ef01)
        let lens: Vec<usize> = (0..97).flat_map(|i| super::toast_chunks(3000 + 37 * i)).collect();
        let at = |iv: f64| super::heap_pages_touched_per_interval(&lens, iv, 100);
        // a few pages at every length from 2,000 to 130,000 rows (4.0 to 6.0 for this pattern; the longest is the
        // mean of only two intervals)
        let base = at(8_000.0);
        let (b, big) = (at(130_000.0), at(2_000_000.0));
        for iv in [2_000.0, 30_000.0, 60_000.0, 130_000.0] {
            let x = at(iv);
            assert!(x >= 0.5 * base && x <= 2.0 * base, "{iv} rows: {x} pages against {base} at 8,000");
        }
        assert_eq!(big, at(133_333.0), "a long interval is simulated at the longest length");
        assert!(b > 0.0);
    }

    use super::*;

    #[test]
    fn slim_row_matches_rowcalc() {
        // S1: (t timestamptz, stream_id int4, x, y, z real, w real NULL) -> 48 B tuple, 157 rows per page.
        let (hoff, len) = heap_tuple(&[TIMESTAMPTZ, INT4, REAL, REAL, REAL, Col::Null]);
        assert_eq!(hoff, 24);
        assert_eq!(align(len, 8), 48);
        let pages = heap_pages(&[48], 157.0 * 100.0, 100);
        assert_eq!(pages, 100.0);
    }

    #[test]
    fn toast_chunk_rows_fit_four_per_page() {
        let c = toast_chunks(1996 * 4);
        assert_eq!(c.len(), 4);
        assert_eq!(c[0], 2032);
        assert_eq!(heap_pages(&c, 4.0, 100), 1.0);
    }

    #[test]
    fn btree_items() {
        // (stream_id int4, burst_start timestamptz): 8 + 4 + pad 4 + 8 = 24, + line pointer = 28
        assert_eq!(btree_item(&[INT4, TIMESTAMPTZ]), 28);
        // (stream_id int4, burst_start, received_month date): 8+4+4+8+4 = 28 -> 32, + 4
        assert_eq!(btree_item(&[INT4, TIMESTAMPTZ, DATE]), 36);
        // TOAST index (oid, int4)
        assert_eq!(btree_item(&[OID, INT4]), 20);
    }
}

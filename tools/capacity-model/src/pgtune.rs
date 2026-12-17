//! PGTune's memory and WAL formulas, ported from le0pard/pgtune at commit 1492b4bdc2ee307e05220bec58ef02accdb40a70
//! (`src/features/configuration/configurationSelectors.js`, MIT), database type "web", Linux, PostgreSQL 18+.
//! Used only to print recommended settings beside the configured ones; the model computes with the configured ones.

pub struct Tuned {
    pub shared_buffers_mb: f64,
    pub effective_cache_size_mb: f64,
    pub maintenance_work_mem_mb: f64,
    pub work_mem_mb: f64,
    pub wal_buffers_mb: f64,
    pub min_wal_size_mb: f64,
    pub max_wal_size_mb: f64,
}

/// `ram_mb` is the memory given to PostgreSQL (the container limit), `connections` max_connections,
/// `parallel_workers` max_parallel_workers (PGTune: min(cores, 512)).
pub fn web(ram_mb: f64, connections: u32, parallel_workers: u32) -> Tuned {
    let kb = ram_mb * 1024.0;
    let round_mb = |v_kb: f64| (v_kb / 1024.0).floor();
    let shared = (kb / 4.0).floor();
    let maint = (kb / 16.0).floor().min(8.0 * 1024.0 * 1024.0);
    let wal_buffers = ((shared / 8.0 / 32.0).floor() * 8.0).clamp(64.0, 16.0 * 1024.0);
    // work_mem = (RAM - shared_buffers) / ((max_connections + max_parallel_workers) * 3), floor 4 MB ("web": /1)
    let wm = (kb - shared) / ((connections + parallel_workers) as f64 * 3.0);
    let wm = wm.max(4.0 * 1024.0);
    Tuned {
        shared_buffers_mb: round_mb(shared),
        effective_cache_size_mb: round_mb((kb * 3.0 / 4.0).floor()),
        maintenance_work_mem_mb: round_mb(maint),
        work_mem_mb: round_mb(wm.floor()),
        wal_buffers_mb: wal_buffers / 1024.0,
        min_wal_size_mb: 1024.0,
        max_wal_size_mb: 4096.0,
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn pgtune_web_8gb() {
        // PGTune's own snapshot pg15-windows-web-8gb-4cpu-ssd.conf at 1492b4bd: 200 connections, 4 parallel workers
        let t = super::web(8192.0, 200, 4);
        assert_eq!(t.shared_buffers_mb, 2048.0);
        assert_eq!(t.effective_cache_size_mb, 6144.0);
        assert_eq!(t.maintenance_work_mem_mb, 512.0);
        assert_eq!(t.wal_buffers_mb, 16.0);
        // snapshot: work_mem = 10MB ((8 GB - 2 GB) / (204 * 3), rounded down to MB)
        assert_eq!(t.work_mem_mb, 10.0);
        assert_eq!(t.min_wal_size_mb, 1024.0);
        assert_eq!(t.max_wal_size_mb, 4096.0);
    }
}

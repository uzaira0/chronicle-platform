//! Typed inputs. Every field has a default taken from today's design (PROPOSAL.md of 8 Dec 2026 and
//! `selfhost/docker-compose.yml` at origin/main 07b90c19); the source of each default is in its doc comment.
//! A study file is TOML; any field left out keeps its default.

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Config {
    pub study: Study,
    pub sensors: Vec<Sensor>,
    pub events: Vec<EventTable>,
    pub upload: Upload,
    pub schema: Schema,
    pub postgres: Postgres,
    pub backup: Backup,
    pub maintenance: Maintenance,
    pub workload: Workload,
    pub host: Host,
    pub containers: Containers,
    /// Conditions of a measured run, used only when the model is checked against a benchmark.
    pub run: Option<RunConditions>,
}

impl Default for Config {
    fn default() -> Self {
        Config {
            study: Study::default(),
            sensors: Sensor::defaults(),
            events: EventTable::defaults(),
            upload: Upload::default(),
            schema: Schema::default(),
            postgres: Postgres::default(),
            backup: Backup::default(),
            maintenance: Maintenance::default(),
            workload: Workload::default(),
            host: Host::default(),
            containers: Containers::default(),
            run: None,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Study {
    /// Enrolled Android devices (raw sensors come only from Android). Default: the user's 200-device study.
    pub android_devices: u32,
    /// Enrolled iOS devices.
    pub ios_devices: u32,
    /// Collection days per device (PROPOSAL 3: a week to a month, at most 6-12 months).
    pub collection_days: f64,
    /// How the devices' collection periods sit in the calendar: all at once (`together`), or a steady rolling
    /// enrolment over `study_days` (`rolling`: the same number of devices collecting every day,
    /// devices x collection_days / study_days, each for its own collection_days).
    pub enrollment: Enrollment,
    /// Rolling enrolment: days from the first device's start to the last device's end (the server's receive span).
    /// 0, or anything not above collection_days, means the devices collect together.
    pub study_days: f64,
    /// Days into the receive partition when collection starts. For weekly partitions the default planning
    /// calendar starts at Sunday 00:00 UTC plus this offset. Ignored for weekly partitions when start_utc is set.
    pub partition_phase_days: f64,
    /// Optional exact UTC collection start (RFC 3339). The nightly A + B schedule uses it directly.
    pub start_utc: Option<chrono::DateTime<chrono::Utc>>,
    /// Sensors collect only while the screen is on (the page's default schedule).
    pub screen_on_only: bool,
    /// Screen-on hours per device-day (assumed planning figure; one iPhone measured 7.9 h, page note).
    pub screen_on_hours: f64,
    /// Share of devices whose screen is on at the busiest moment of the day (assumed; 1.0 is the worst case).
    pub peak_active_share: f64,
    /// Studies running on the server at once with this shape (a server's total is the sum of its studies).
    pub concurrent_studies: u32,
    /// Participants erased per month (drives dead space and REPACK).
    pub erasures_per_month: f64,
}

impl Default for Study {
    fn default() -> Self {
        Study {
            android_devices: 200,
            ios_devices: 0,
            collection_days: 30.0,
            enrollment: Enrollment::Together,
            study_days: 0.0,
            partition_phase_days: 0.0,
            start_utc: None,
            screen_on_only: true,
            screen_on_hours: 8.0,
            peak_active_share: 1.0,
            concurrent_studies: 1,
            erasures_per_month: 1.0,
        }
    }
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Enrollment {
    /// Every device collects over the same collection_days.
    Together,
    /// A steady rolling enrolment over study_days (see `Study::enrollment`).
    Rolling,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum SensorMode {
    /// hz x burst_s readings every every_s, during the collection window.
    Schedule,
    /// Reports on change: a fixed number of readings per device-day.
    OnChange,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Sensor {
    pub name: String,
    pub on: bool,
    /// Values per reading (x, y, z = 3; rotation vector keeps all 5 values, PROPOSAL 5.1; light = 1).
    pub values: u32,
    pub mode: SensorMode,
    pub hz: f64,
    pub burst_s: f64,
    pub every_s: f64,
    /// OnChange only: readings per device-day and bursts (windows) per device-day.
    pub readings_per_day: f64,
    pub bursts_per_day: f64,
    /// Which measured data set stands for this sensor's values (coefficients `payload.<profile>.*`).
    pub data_profile: String,
}

impl Default for Sensor {
    fn default() -> Self {
        Sensor {
            name: "accelerometer".into(),
            on: true,
            values: 3,
            mode: SensorMode::Schedule,
            hz: 50.0,
            burst_s: 30.0,
            every_s: 30.0,
            readings_per_day: 0.0,
            bursts_per_day: 0.0,
            data_profile: "hapt_acc".into(),
        }
    }
}

impl Sensor {
    /// The six motion sensors at 50 Hz in 30 s bursts back to back while the screen is on (the page's default
    /// schedule, coordinator 8 Dec) plus light on change at the 5 Dec tablet rate (PROPOSAL 3.1).
    ///
    /// Data profiles: each sensor's values come from a recording of that sensor where one exists. Accelerometer and
    /// gyroscope: UCI HAPT (worn at the waist while moving; the tablet's own accelerometer and gyroscope lay still
    /// and compress to half). Gravity, linear acceleration, magnetometer, rotation vector (all five values): the
    /// SM-X210 tablet at 50 Hz (m6_50_plain), the only recording of those sensors; the fused sensors' floats carry
    /// noise in every mantissa bit at rest too, but the magnetometer at rest is likely below a phone in use. The
    /// same split as PROPOSAL.md's b18 figures (proposal-work/calc-output.txt "V6 BYTES PER READING"). Light: no
    /// recording; the HAPT accelerometer's values stand in.
    pub fn defaults() -> Vec<Sensor> {
        let motion = |name: &str, values: u32, profile: &str| Sensor {
            name: name.into(),
            values,
            data_profile: profile.into(),
            ..Sensor::default()
        };
        vec![
            motion("accelerometer", 3, "hapt_acc"),
            motion("gyroscope", 3, "hapt_gyro"),
            motion("magnetometer", 3, "tablet_mag"),
            motion("gravity", 3, "tablet_gravity"),
            motion("linear_acceleration", 3, "tablet_linacc"),
            motion("rotation_vector", 5, "tablet_rotvec"),
            Sensor {
                name: "light".into(),
                values: 1,
                mode: SensorMode::OnChange,
                hz: 0.0,
                burst_s: 0.0,
                every_s: 0.0,
                readings_per_day: 5979.0,
                bursts_per_day: 288.0,
                data_profile: "hapt_acc".into(),
                ..Sensor::default()
            },
        ]
    }
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Platform {
    Android,
    Ios,
    /// Both platforms send the family.
    Any,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct EventTable {
    pub name: String,
    pub on: bool,
    pub platform: Platform,
    /// Rows per device-day of the family's platform. Defaults: the dedicated server's mean rows per active device-day
    /// of the table's own platform over the 30 days to 9 Dec 02:30Z (inventory/dedicated-rates-20261209.md, deni's
    /// read-only counts): Android 19 active device-days on 5 devices, iOS 8 on 1. The six devices are dogfood and
    /// drill devices, not participants, so these are indications (MERGED.md M58). Until 9 Dec the defaults divided
    /// 1-8 Dec's rows by 35 device-days for both platforms, which put the Android families 1.8-2.5 x and Screen Time
    /// 5.7 x low (proposal-work/model-defects.md D1).
    pub rows_per_device_day: f64,
    /// Proposed row layout name in coefficients (`rows.<layout>.*`).
    pub layout: String,
    /// Interned apps (app_components rows) this family's stream holds per device and its rows reference through the
    /// composite foreign key (PROPOSAL 4.1, 5.2); 0 for a family without one. The defaults split PROPOSAL 4.1's
    /// "about 1,000 per device" 600/200/200 over usage, network and notification rows (the run driver's split).
    pub app_components: f64,
}

impl Default for EventTable {
    fn default() -> Self {
        EventTable {
            name: "android_usage_events".into(),
            on: true,
            platform: Platform::Any,
            rows_per_device_day: 197.2,
            layout: "android_usage_events".into(),
            app_components: 0.0,
        }
    }
}

impl EventTable {
    pub fn defaults() -> Vec<EventTable> {
        // (rows in the 30 days, active device-days of the table's platform)
        let t = |name: &str, rows: f64, device_days: f64| EventTable {
            name: name.into(),
            // the table's own platform (PROPOSAL 5.2): Screen Time is iOS's, the android_* families Android's. Upload
            // diagnostics are written for both platforms, but the iOS device wrote none in the window, so the
            // measured rate is Android's and the default applies it to Android devices only
            platform: if name.starts_with("ios_") { Platform::Ios } else { Platform::Android },
            rows_per_device_day: rows / device_days,
            layout: name.into(),
            app_components: match name {
                "android_usage_events" => 600.0,
                "android_network_usage_buckets" | "android_notification_events" => 200.0,
                _ => 0.0,
            },
            ..EventTable::default()
        };
        vec![
            t("android_usage_events", 3747.0, 19.0),
            t("ios_screen_time_captures", 37734.0, 8.0),
            t("android_network_usage_buckets", 12709.0, 19.0),
            t("android_notification_events", 4590.0, 19.0),
            t("upload_diagnostics", 3146.0, 19.0),
            t("android_settings_snapshots", 1024.0, 19.0),
            t("android_battery_readings", 945.0, 19.0),
        ]
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Upload {
    /// Minutes between upload runs. Android: WorkManager's periodic floor of 15 min (parity item 7).
    pub android_interval_min: f64,
    /// iOS: the scheduler picks; planning figure (assumed).
    pub ios_interval_min: f64,
    /// Limits per request (PROPOSAL 10.4): at most 5,000 bursts or records and 2 MiB uncompressed.
    pub max_items_per_request: u32,
    pub max_request_bytes: u64,
    /// Seconds over which uploads that fall due together arrive (bench upload model: 5-120 s after the hour).
    pub arrival_spread_s: f64,
    /// All devices upload at the same boundary (true) or at their own phase (false, WorkManager's behaviour).
    pub synchronized: bool,
    /// HTTP request and response overhead per request, bytes (headers, TLS records; assumed).
    pub request_overhead_bytes: f64,
    /// Order of a request's bursts in the server's INSERT: as collected (time, sensors interleaved) or sorted by
    /// (stream_id, burst_start). It decides whether consecutive rows of one stream sit on adjacent heap pages, and so
    /// whether the PK's leaf splits keep 90% (nbtsplitloc's split after the new item) or fall to the interleaved fill.
    pub burst_order: BurstOrder,
    /// Share of sensor bursts that arrive late, in a later request than the one after they ended (a phone offline
    /// or a retried upload): they go into the middle of their stream's key range. Default 2%, RESULTS.md Step 2's
    /// dataset (an assumption of the benchmark; no phone has measured it); the run driver sends none (0).
    pub late_share: f64,
    /// A late burst arrives 1 to this many uploads after its own.
    pub late_max_uploads: f64,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum BurstOrder {
    /// As collected: bursts ordered by end time, the device's sensors interleaved (the run driver's order).
    Time,
    /// Sorted by (stream_id, burst_start) before the INSERT.
    Stream,
}

impl Default for Upload {
    fn default() -> Self {
        Upload {
            android_interval_min: 15.0,
            ios_interval_min: 60.0,
            max_items_per_request: 5000,
            max_request_bytes: 2 * 1024 * 1024,
            arrival_spread_s: 120.0,
            synchronized: false,
            request_overhead_bytes: 1200.0,
            burst_order: BurstOrder::Time,
            late_share: 0.02,
            late_max_uploads: 48.0,
        }
    }
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
pub enum SensorLayout {
    /// Row per reading, slim (t, stream_id, x, y, z, w), PK (stream_id, t).
    S1,
    /// Burst row, real[] arrays per axis.
    S2a,
    /// Burst row, raw float32 planes in bytea.
    S3a,
    /// Burst row, codec payload, one table.
    S4,
    /// Burst row, codec payload, partitioned by receive time (the proposal, 5.1).
    S5,
    /// One row per stream per UTC day, rebuilt nightly from burst rows (D6 option B).
    S6b,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Codec {
    Pcodec,
    Zstd19Plain,
    Zstd3Shuffle,
    Raw,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Partition {
    None,
    Week,
    Month,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum BurstColumns {
    /// PROPOSAL 5.1's row as written (8 Dec): received_at, burst_start, burst_end, upload_id, stream_id,
    /// capture_seq int8, zone_id int4, offset_seconds int4, build_id int2, reading_count, value_count, codec,
    /// quality_flags, payload; PK (stream_id, burst_start, capture_seq, received_at).
    Final,
    /// The row the capacity runs built (driver/capdrive.py): PROPOSAL 5.1 before capture_seq and build_id were
    /// added and offset_seconds widened (utc_offset_minutes int2); PK (stream_id, burst_start, received_at).
    Proposal,
    /// The benchmark's table (burst_start, received_at, stream_id int4, [received_month], n, payload).
    Bench,
}

/// Precision of the reading times inside a burst payload.
#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum OffsetPrecision {
    /// int64 nanoseconds from the floored-microsecond burst start (the user's decision of 8 Dec; PROPOSAL 5.1 codec
    /// 1, 10.2 `delta_ns`). Measured for pcodec only (RESULTS.md "Nanosecond device times": +1.23-1.25 B/reading).
    Ns,
    /// Microseconds, as the capacity runs and RESULTS.md's Step 2 loaded them.
    Us,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum PayloadStorage {
    External,
    Extended,
    Main,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum BurstKey {
    /// (stream_id, burst_start, received_at), no surrogate (K1).
    Natural,
    /// Natural key plus a uuid column and a unique index on it.
    UuidPerBurst,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum StreamIdType {
    Int4,
    Int8,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Schema {
    pub sensor_layout: SensorLayout,
    pub codec: Codec,
    pub burst_columns: BurstColumns,
    /// PROPOSAL 3.3 and 5.1's separate retry index (stream_id, capture_seq) on the Final row. The benchmark's
    /// PROPOSAL 5.1 table (bench Table5p: MEASURE 10, item 98) has its primary key only.
    pub retry_index: bool,
    /// Offsets in the payload and the upload message: microseconds (the decided design, U10, 9 Dec: sub-microsecond
    /// digits dropped) or nanoseconds (5.1 as first written).
    pub offsets: OffsetPrecision,
    pub partition: Partition,
    pub fillfactor: u32,
    pub payload_storage: PayloadStorage,
    /// toast_tuple_target. PROPOSAL 5.1 keeps the default storage (EXTENDED, lz4, 2040): STORAGE EXTERNAL with 8160
    /// measured larger at 900 and 1,500 per burst (RESULTS.md item 6).
    pub toast_tuple_target: u32,
    pub burst_key: BurstKey,
    pub stream_id: StreamIdType,
    /// Indexes beyond the primary key on each class-B table (PROPOSAL 5.2: none).
    pub record_extra_indexes: u32,
}

impl Default for Schema {
    fn default() -> Self {
        Schema {
            sensor_layout: SensorLayout::S5,
            codec: Codec::Pcodec,
            burst_columns: BurstColumns::Final,
            retry_index: true,
            // the decided design (9 Dec): microsecond offsets (U10) and weekly partitions (D8)
            offsets: OffsetPrecision::Us,
            partition: Partition::Week,
            fillfactor: 100,
            payload_storage: PayloadStorage::Extended,
            toast_tuple_target: 2040,
            burst_key: BurstKey::Natural,
            stream_id: StreamIdType::Int8,
            record_extra_indexes: 0,
        }
    }
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum WalCompression {
    Off,
    Pglz,
    Lz4,
    Zstd,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Postgres {
    pub shared_buffers_mb: f64,
    pub effective_cache_size_mb: f64,
    pub work_mem_mb: f64,
    pub hash_mem_multiplier: f64,
    pub maintenance_work_mem_mb: f64,
    /// -1 = use maintenance_work_mem.
    pub autovacuum_work_mem_mb: f64,
    pub autovacuum_max_workers: u32,
    pub max_connections: u32,
    pub max_parallel_workers_per_gather: u32,
    pub wal_buffers_mb: f64,
    pub wal_compression: WalCompression,
    /// replica or logical (REPACK CONCURRENTLY uses a replication slot, PROPOSAL 12).
    pub wal_level: String,
    pub max_wal_size_mb: f64,
    pub min_wal_size_mb: f64,
    pub max_slot_wal_keep_size_mb: f64,
    pub checkpoint_timeout_s: f64,
    pub checkpoint_completion_target: f64,
    pub full_page_writes: bool,
    /// Per-partition reloption (PROPOSAL 12: 0.02). An insert-triggered vacuum runs every 1,000 rows + this share of
    /// the relation; the pages it modifies after their backup are copied again by the next pgBackRest incremental.
    pub autovacuum_vacuum_insert_scale_factor: f64,
    /// The partitions' TOAST reloption toast.autovacuum_vacuum_insert_scale_factor (PROPOSAL 5.1: 0.02, the same as
    /// the table's; Sol, 77a9714c). PostgreSQL vacuums a TOAST table with no such reloption at the server's setting:
    /// give server_vacuum_insert_scale_factor here to model that.
    pub toast_vacuum_insert_scale_factor: f64,
    /// The server's autovacuum_vacuum_insert_scale_factor (PostgreSQL's default 0.2), which applies to the uploads,
    /// stream_days and the record tables' TOAST.
    pub server_vacuum_insert_scale_factor: f64,
    pub wal_encrypt: bool,
    pub enforce_encryption: bool,
    pub pg_cron: bool,
    pub pg_repack: bool,
    pub pg_stat_statements: bool,
    pub effective_io_concurrency: u32,
    /// The postgres container's memory limit (Compose `POSTGRES_MEM_LIMIT`).
    pub mem_limit_mb: f64,
}

impl Default for Postgres {
    fn default() -> Self {
        // selfhost/docker-compose.yml lines 449-470 and 558, plus PROPOSAL 12 "Server settings".
        Postgres {
            shared_buffers_mb: 512.0,
            effective_cache_size_mb: 1536.0,
            work_mem_mb: 8.0,
            hash_mem_multiplier: 2.0,
            maintenance_work_mem_mb: 128.0,
            autovacuum_work_mem_mb: -1.0,
            autovacuum_max_workers: 3,
            max_connections: 100,
            max_parallel_workers_per_gather: 0,
            wal_buffers_mb: 16.0,
            wal_compression: WalCompression::Zstd,
            wal_level: "replica".into(),
            max_wal_size_mb: 4096.0,
            min_wal_size_mb: 512.0,
            max_slot_wal_keep_size_mb: 4096.0,
            checkpoint_timeout_s: 900.0,
            checkpoint_completion_target: 0.9,
            full_page_writes: true,
            autovacuum_vacuum_insert_scale_factor: 0.02,
            toast_vacuum_insert_scale_factor: 0.02,
            server_vacuum_insert_scale_factor: 0.2,
            wal_encrypt: true,
            enforce_encryption: true,
            pg_cron: false,
            pg_repack: true,
            pg_stat_statements: true,
            effective_io_concurrency: 200,
            mem_limit_mb: 2048.0,
        }
    }
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum BackupEngine {
    /// pgBackRest 2.60.1: fulls, incrementals and a WAL archive (12.1 option C).
    Pgbackrest,
    /// Partition-aware pg_dump into a deduplicating encrypted store (restic) (12.1 options A + B).
    PgdumpRestic,
    /// Partition-aware pg_dump files, no deduplication (12.1 option A).
    PgdumpPartitioned,
    /// Today's scheme: a full pg_dump -Fc per retained set.
    PgdumpFull,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Backup {
    pub engine: BackupEngine,
    /// Retained daily, weekly and monthly sets (today's 15/5/4).
    pub keep_days: u32,
    pub keep_weeks: u32,
    pub keep_months: u32,
    /// pgBackRest: days between full backups (incrementals in between).
    pub full_every_days: f64,
    /// pgBackRest: full backups retained.
    pub retention_full: u32,
    /// 1 = one location; 2 = the optional second location receives a copy of each backup.
    pub locations: u32,
    /// pgBackRest WAL archive for point-in-time recovery.
    pub wal_archive: bool,
    /// pgBackRest block incremental (`repo-block=y`, which PROPOSAL 9's option C sets): an incremental copies the
    /// changed blocks of a file; off, it copies every changed file whole.
    pub block_incremental: bool,
}

impl Default for Backup {
    fn default() -> Self {
        Backup {
            // the decided design (D7, the user's choice on 9 Dec): per-partition pg_dump into restic, A + B
            engine: BackupEngine::PgdumpRestic,
            keep_days: 15,
            keep_weeks: 5,
            keep_months: 4,
            full_every_days: 7.0,
            retention_full: 2,
            locations: 2,
            wal_archive: true,
            block_incremental: true,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Maintenance {
    /// Post-erasure REPACK runs when a closed partition's dead share reaches this (PROPOSAL 12, D8: 10%).
    pub repack_dead_share: f64,
    /// S6b only: the nightly job rewrites each closed UTC day into day rows.
    pub day_row_rebuild: bool,
    /// The rewrite after erasures: the pg_repack 1.5.3 client (PROPOSAL 12; it re-encrypts the TOAST index, holds no
    /// replication slot) or PostgreSQL 19's REPACK (CONCURRENTLY), which the capacity runs used and the proposal
    /// excludes (it leaves a TOAST index in plaintext, RESULTS.md Q1).
    pub repack_tool: RepackTool,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum RepackTool {
    PgRepack,
    RepackConcurrently,
}

impl Default for Maintenance {
    fn default() -> Self {
        Maintenance { repack_dead_share: 0.10, day_row_rebuild: true, repack_tool: RepackTool::PgRepack }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Workload {
    /// Dashboard page loads per minute at the busiest time (each: stream status + day counts).
    pub dashboard_queries_per_min: f64,
    /// Participant-week downloads per day.
    pub participant_week_downloads_per_day: f64,
    /// Heavy queries (exports, downloads, preprocessing) that may run at the same time.
    pub concurrent_heavy_queries: u32,
    /// Whole-study exports per month.
    pub study_exports_per_month: f64,
}

impl Default for Workload {
    fn default() -> Self {
        Workload {
            dashboard_queries_per_min: 6.0,
            participant_week_downloads_per_day: 20.0,
            concurrent_heavy_queries: 2,
            study_exports_per_month: 2.0,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Host {
    pub data_disk_gb: f64,
    /// Sequential write and read throughput of the data disk, MB/s.
    pub data_disk_write_mb_s: f64,
    pub data_disk_read_mb_s: f64,
    /// 0 = backups on the data disk (allowed, with a warning; 12.3).
    pub backup_disk_gb: f64,
    pub backup_disk_write_mb_s: f64,
    /// The second backup location's disk (backup.locations >= 2); 0 = not given, not checked.
    pub second_backup_disk_gb: f64,
    pub ram_gb: f64,
    pub cpu_cores: u32,
    /// One core's speed relative to a core of the measuring Mac (Apple M3 Ultra); 1.0 = same.
    pub cpu_speed_factor: f64,
    /// OS, images and logs on the data disk (deni, 8 Dec: 6 GB used on /, images 4.18 GB).
    pub fixed_disk_gb: f64,
    pub monitoring: bool,
}

impl Default for Host {
    fn default() -> Self {
        Host {
            data_disk_gb: 1000.0,
            data_disk_write_mb_s: 1000.0,
            data_disk_read_mb_s: 2000.0,
            backup_disk_gb: 4000.0,
            backup_disk_write_mb_s: 200.0,
            second_backup_disk_gb: 4000.0,
            ram_gb: 16.0,
            cpu_cores: 8,
            cpu_speed_factor: 1.0,
            fixed_disk_gb: 10.0,
            monitoring: false,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Containers {
    pub backend_mem_limit_mb: f64,
    pub backend_xmx_mb: f64,
    pub web_mem_limit_mb: f64,
    pub backup_mem_limit_mb: f64,
    /// Backend connection pools: two pools of 20 (selfhost/config/rhizome.yaml.template lines 29, 45).
    pub pool_size: u32,
    /// Monitoring overlay limits, MB: VictoriaMetrics, VictoriaLogs, Grafana, cadvisor, fluent-bit, helpers.
    pub monitoring_mem_limits_mb: Vec<f64>,
    /// VictoriaMetrics: active series and scrape interval (for its disk formula).
    pub metrics_series: f64,
    pub metrics_scrape_s: f64,
    pub metrics_retention_days: f64,
}

impl Default for Containers {
    fn default() -> Self {
        Containers {
            backend_mem_limit_mb: 3072.0,
            backend_xmx_mb: 2048.0,
            web_mem_limit_mb: 256.0,
            backup_mem_limit_mb: 512.0,
            pool_size: 40,
            // selfhost/overlays/monitoring.yml: victoriametrics 512, victorialogs 512, grafana 512, cadvisor 256,
            // fluent-bit 128, operational-probe 192, metrics-exporter 64, public-probe 64, egress-proxy 64,
            // docker-socket-proxy 64, monitoring-forward 64.
            monitoring_mem_limits_mb: vec![512.0, 512.0, 512.0, 256.0, 128.0, 192.0, 64.0, 64.0, 64.0, 64.0, 64.0],
            metrics_series: 5000.0,
            metrics_scrape_s: 15.0,
            metrics_retention_days: 30.0,
        }
    }
}

/// What a measured run did, so the model can predict that run (validation only).
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
pub struct RunConditions {
    /// Wall-clock seconds the load took (drives time-triggered checkpoints).
    pub load_wall_s: f64,
    /// Client sessions inserting at once.
    pub clients: u32,
    /// Receive-time span of the loaded data in days (drives how many partitions exist).
    pub receive_span_days: f64,
    /// Partitions the run created.
    pub partitions: u32,
    /// Upload statements (requests) the run executed.
    pub statements: f64,
    /// Idle connections held open while memory was sampled.
    pub idle_connections: u32,
    /// Bytes (heap + TOAST + indexes) of the partition the run repacked, as measured before the REPACK.
    pub repack_partition_bytes: f64,
    /// A CHECKPOINT issued by the run driver's first client session after every this many of its own uploads (0 =
    /// none; FPI calibration). That session loads ceil(devices / clients) of the devices.
    pub forced_checkpoint_every: u32,
    /// Uploads the first session made (the driver records it from 9 Dec; 0 = not recorded, and the model takes
    /// ceil(devices / clients) of the devices' share of the statements, exact only when every device uploads alike).
    pub first_session_uploads: f64,
    /// Share of measured load time that an Android device's client session is still active.
    /// Filled from the driver's load-session timings when attribution is possible.
    pub android_session_active_share: Option<f64>,
    /// Copy rate of the run's storage (bytes/s), measured by the storage-move phase's `cp -a`.
    pub copy_bytes_per_s: f64,
    /// Bytes the run's storage move copied (raw.move.bytes; `validation::parse_result` fills it).
    pub move_bytes: f64,
    /// Sensor rows per created partition, in partition order (receive time decides the partition).
    pub partition_rows: Vec<f64>,
    /// Each Android device's first sensor request as a share of its full ones (its upload phase), device order.
    pub first_request_share: Vec<f64>,
    /// Hours from the first collection window's start (the cycle origin: the driver collects from 18:00 each day)
    /// to the start of each created partition, partition order (the first 0).
    pub partition_start_h: Vec<f64>,
    /// The record tables' columns the run loaded: the driver's frame (every run to 8 Dec) or PROPOSAL 5.2's.
    pub record_frame: RecordFrame,
    /// The run driver made every burst's offsets as nominal period + normal(0, 300 us) jitter (plus the "android-us"
    /// nanosecond digits), whatever the recording: a tablet profile then carries HAPT-like offsets, not the
    /// tablet's own times that its payload coefficients use (every run to 8 Dec).
    pub synthetic_offsets: bool,
    /// Sensor partitions (partition order) whose heap autovacuum vacuumed during the load. From the driver's
    /// raw.autovacuum (runs from 9 Dec), otherwise from images of the heap's visibility-map fork in the load's WAL
    /// (pg_walinspect, raw.fpi_by_rel): a vacuum sets the map's bits. `validation::parse_result` fills it.
    pub vacuumed_heap: Vec<bool>,
    /// The same for each partition's TOAST table.
    pub vacuumed_toast: Vec<bool>,
    /// When each partition's heap and TOAST vacuum ran, as a share of the load's wall time (raw.autovacuum's
    /// last_autovacuum, one per relation; Neon and Sol, 90d6ef01: one shared time gave an early vacuum the late
    /// one's pages). None where the run did not record it, and the model takes the expectation over autovacuum's
    /// naptime phase.
    pub vacuum_at_heap: Vec<Option<f64>>,
    pub vacuum_at_toast: Vec<Option<f64>>,
    /// The run did not save catalog identity for an imaged TOAST relation or did not record the vacuum times. Its
    /// full-page-image comparison is reported as uncertain, beside the prediction without the vacuums.
    pub vacuum_evidence_uncertain: bool,
}

/// Columns of the record (class-B) tables.
#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq, Default)]
#[serde(rename_all = "snake_case")]
pub enum RecordFrame {
    /// PROPOSAL 5.2 as the benchmark built it (bench/run_eventbytes.py S52_DDL): every study.
    #[default]
    S52,
    /// The run driver's frame (driver/capdrive.py: utc_offset_minutes smallint, no build_id or _ns columns,
    /// upload_diagnostics keyed by device, day, family, issue and upload): the measured runs.
    Driver,
}

/// Inputs that configure the PostgreSQL server of a measured run (driver/capdrive.py) and that no estimate
/// depends on: the runs were made with them as set here, so they are the calibration's conditions. The report and the
/// page list them as such; `tests/inputs.rs` checks that every other input moves at least one output.
pub const SERVER_ONLY: &[(&str, &str)] = &[
    ("postgres.wal_encrypt", "pg_tde WAL encryption: on in every calibration run but V8; its cost is inside the fitted WAL and CPU terms"),
    ("postgres.enforce_encryption", "pg_tde.enforce_encryption: a refusal rule, no bytes or time"),
    ("postgres.pg_cron", "extension loaded or not; no cost measured"),
    ("postgres.pg_repack", "extension installed or not; the repack outputs assume the client is available"),
    ("postgres.pg_stat_statements", "used by the runs to read statement times; its overhead is inside the fitted times"),
    ("postgres.effective_io_concurrency", "prefetch depth for bitmap scans; no modelled query uses one"),
    ("postgres.hash_mem_multiplier", "the RAM bound charges 3 x work_mem per heavy query (ram.heavy_query_work_mems), measured on no hash join"),
    ("postgres.max_parallel_workers_per_gather", "0 in every run; parallel workers are not modelled"),
    ("postgres.wal_level", "replica in every run (a physical slot needs it)"),
    ("postgres.effective_cache_size_mb", "a planner hint, shown beside PGTune's figure"),
];

/// Inputs removed after Neon's and the reviewers' audit of 18628b3d (no estimate used them): stripped from older
/// run configurations before they are read.
pub const RETIRED: &[(&str, &str)] = &[
    ("schema", "lookups"),
    ("schema", "default_toast_compression"),
    ("maintenance", "reindex_bloat"),
    ("maintenance", "late_burst_share"),
    ("workload", "export_writer"),
];

/// Remove RETIRED keys from a configuration given as JSON, and give every run the REPACK tool the driver ran (REPACK
/// (CONCURRENTLY), driver/capdrive.py), whatever its configuration recorded.
pub fn strip_retired(cfg: &mut serde_json::Value) {
    for (sec, key) in RETIRED {
        if let Some(o) = cfg.get_mut(*sec).and_then(|v| v.as_object_mut()) {
            o.remove(*key);
        }
    }
    // the run driver runs REPACK (CONCURRENTLY) whatever the configuration says (driver/capdrive.py); runs from
    // after the repack_tool input was added carry its default, pg_repack, which they did not run (V12)
    if cfg.get("run").is_some_and(|r| r.is_object())
        && let Some(o) = cfg.get_mut("maintenance").and_then(|v| v.as_object_mut()) {
            o.insert("repack_tool".into(), serde_json::Value::String("repack_concurrently".into()));
        }
    // every run so far loaded its record tables with the driver's frame
    if let Some(o) = cfg.get_mut("run").and_then(|v| v.as_object_mut())
        && !o.contains_key("record_frame") {
            o.insert("record_frame".into(), serde_json::Value::String("driver".into()));
        }
    if let Some(o) = cfg.get_mut("run").and_then(|v| v.as_object_mut())
        && !o.contains_key("synthetic_offsets") {
            o.insert("synthetic_offsets".into(), serde_json::Value::Bool(true));
        }
}

impl Config {
    pub fn from_toml(s: &str) -> Result<Config, String> {
        toml::from_str(s).map_err(|e| e.to_string())
    }

    /// Inputs the model cannot evaluate sensibly, each with the reason (shown as failed checks, refused by the CLI).
    pub fn problems(&self) -> Vec<String> {
        // above zero and not NaN
        let pos = |x: f64| x.partial_cmp(&0.0) == Some(std::cmp::Ordering::Greater);
        let mut p = Vec::new();
        let st = &self.study;
        if st.android_devices + st.ios_devices == 0 {
            p.push("study: android_devices + ios_devices must be at least 1".to_string());
        }
        if !pos(st.collection_days) {
            p.push(format!("study.collection_days must be above 0 (is {})", st.collection_days));
        }
        if st.screen_on_only && !(st.screen_on_hours > 0.0 && st.screen_on_hours <= 24.0) {
            p.push(format!("study.screen_on_hours must be in (0, 24] when sensors collect only while the screen is on (is {})", st.screen_on_hours));
        }
        if st.enrollment == Enrollment::Rolling && st.study_days > 0.0 && st.study_days < st.collection_days {
            p.push(format!("study.study_days ({}) is shorter than one device's collection_days ({})", st.study_days, st.collection_days));
        }
        if !(0.0..=1.0).contains(&st.peak_active_share) {
            p.push(format!("study.peak_active_share must be in [0, 1] (is {})", st.peak_active_share));
        }
        for s in self.sensors.iter().filter(|s| s.on) {
            match s.mode {
                SensorMode::Schedule => {
                    if !(pos(s.hz) && pos(s.burst_s) && pos(s.every_s)) {
                        p.push(format!("sensor {}: hz, burst_s and every_s must be above 0", s.name));
                    }
                }
                SensorMode::OnChange => {
                    if s.readings_per_day < 0.0 || s.bursts_per_day < 0.0 {
                        p.push(format!("sensor {}: readings_per_day and bursts_per_day cannot be negative", s.name));
                    }
                }
            }
            if s.values == 0 {
                p.push(format!("sensor {}: values must be at least 1", s.name));
            }
        }
        if self.upload.android_interval_min <= 0.0 || self.upload.ios_interval_min <= 0.0 {
            p.push("upload intervals must be above 0".into());
        }
        if self.upload.max_items_per_request == 0 || self.upload.max_request_bytes == 0 {
            p.push("upload.max_items_per_request and max_request_bytes must be above 0".into());
        }
        if self.host.monitoring && !pos(self.containers.metrics_scrape_s) {
            p.push("containers.metrics_scrape_s must be above 0 with monitoring on".into());
        }
        if !pos(self.host.cpu_speed_factor) || self.host.cpu_cores == 0 {
            p.push("host.cpu_cores and cpu_speed_factor must be above 0".into());
        }
        p
    }
    pub fn to_toml(&self) -> String {
        toml::to_string_pretty(self).unwrap_or_default()
    }
}

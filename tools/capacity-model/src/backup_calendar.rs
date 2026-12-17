use std::time::Duration;

use chrono::{DateTime, Datelike, Days, NaiveDate, TimeDelta, Utc};
use serde::Serialize;

pub(crate) fn illustrative_start_utc() -> DateTime<Utc> {
    NaiveDate::from_ymd_opt(2027, 1, 3)
        .unwrap()
        .and_hms_opt(0, 0, 0)
        .unwrap()
        .and_utc()
}

#[derive(Debug, Serialize)]
pub struct BackupSnapshot {
    pub time: DateTime<Utc>,
    pub covered_days: f64,
    pub open_days: f64,
    pub closed_days: f64,
    pub retained: bool,
    /// Earlier snapshot indices still present when this snapshot is written, before forget.
    pub prior_retained: Vec<usize>,
}

#[derive(Debug, Serialize)]
pub struct BackupSchedule {
    pub snapshots: Vec<BackupSnapshot>,
    pub terminal_closed_days: f64,
}

/// Nightly 03:00 UTC backups from the first one after collection starts through
/// the first one at or after collection ends. Retention is [daily, weekly, monthly],
/// applied to the live snapshots each night. Weekly leaves close on Sunday at 00:00 UTC.
pub fn nightly_schedule(
    study_start: DateTime<Utc>,
    collection_days: f64,
    retention: [u32; 3],
    weekly_partitions: bool,
) -> Result<BackupSchedule, &'static str> {
    const SECONDS_PER_DAY: f64 = 86_400.0;
    const OUT_OF_RANGE: &str = "backup schedule exceeds the supported calendar range";
    let duration = Duration::try_from_secs_f64(collection_days * SECONDS_PER_DAY)
        .ok()
        .filter(|span| !span.is_zero())
        .and_then(|span| TimeDelta::from_std(span).ok())
        .ok_or("collection days must be a positive finite duration")?;
    let end = study_start
        .checked_add_signed(duration)
        .ok_or(OUT_OF_RANGE)?;
    let mut time = study_start
        .date_naive()
        .and_hms_opt(3, 0, 0)
        .unwrap()
        .and_utc();
    if time <= study_start {
        time = time.checked_add_days(Days::new(1)).ok_or(OUT_OF_RANGE)?;
    }

    let elapsed_days =
        |until: DateTime<Utc>| (until - study_start).as_seconds_f64().max(0.0) / SECONDS_PER_DAY;
    let mut snapshots = Vec::new();
    let mut retained = Vec::new();
    let terminal_closed_days = loop {
        let covered_days = elapsed_days(time.min(end));
        let closed_days = if weekly_partitions {
            let days_since_sunday = Days::new(time.weekday().num_days_from_sunday().into());
            let sunday = time
                .date_naive()
                .checked_sub_days(days_since_sunday)
                .ok_or(OUT_OF_RANGE)?;
            let midnight = sunday.and_hms_opt(0, 0, 0).unwrap().and_utc();
            elapsed_days(midnight.min(end))
        } else {
            0.0
        };
        snapshots.push(BackupSnapshot {
            time,
            covered_days,
            open_days: covered_days - closed_days,
            closed_days,
            retained: false,
            prior_retained: retained,
        });
        retained = keep_after_forget(&snapshots, retention);
        if time >= end {
            break closed_days;
        }
        time = time.checked_add_days(Days::new(1)).ok_or(OUT_OF_RANGE)?;
    };

    for index in retained {
        snapshots[index].retained = true;
    }
    Ok(BackupSchedule {
        snapshots,
        terminal_closed_days,
    })
}

fn keep_after_forget(snapshots: &[BackupSnapshot], mut remaining: [u32; 3]) -> Vec<usize> {
    let current = snapshots.len() - 1;
    let prior = &snapshots[current].prior_retained;
    let oldest = prior.first().copied().unwrap_or(current);
    let mut retained = Vec::with_capacity(prior.len() + 1);
    // restic v0.19.1 ApplyPolicy: count newest live representatives per bucket, then keep
    // the oldest snapshot if a rule still has a slot, even if its bucket was seen.
    let mut last_bucket = [None; 3];
    for index in std::iter::once(current).chain(prior.iter().rev().copied()) {
        let date = snapshots[index].time.date_naive();
        let week = date.iso_week();
        let buckets = [
            date.num_days_from_ce(),
            week.year() * 100 + week.week() as i32,
            date.year() * 100 + date.month() as i32,
        ];
        let mut keep = false;
        for ((remaining, last), bucket) in remaining.iter_mut().zip(&mut last_bucket).zip(buckets) {
            if *remaining > 0 && (*last != Some(bucket) || index == oldest) {
                keep = true;
                *last = Some(bucket);
                *remaining -= 1;
            }
        }
        if keep {
            retained.push(index);
        }
    }
    retained.reverse();
    retained
}

#[cfg(test)]
mod tests {
    use super::*;

    fn utc(s: &str) -> DateTime<Utc> {
        s.parse().unwrap()
    }

    #[test]
    fn sunday_close_precedes_the_nightly_manifest() {
        let schedule = nightly_schedule(utc("2027-01-02T00:00:00Z"), 2.0, [2, 1, 1], true).unwrap();
        let got: Vec<_> = schedule
            .snapshots
            .iter()
            .map(|s| {
                (
                    s.time,
                    s.covered_days,
                    s.open_days,
                    s.closed_days,
                    s.retained,
                )
            })
            .collect();
        // Independent manifest by 3-hour units of arrivals: Saturday writes eight
        // units to the ending leaf, Sunday writes eight to the new leaf.
        assert_eq!(
            got,
            [
                (utc("2027-01-02T03:00:00Z"), 0.125, 0.125, 0.0, false),
                (utc("2027-01-03T03:00:00Z"), 1.125, 0.125, 1.0, true),
                (utc("2027-01-04T03:00:00Z"), 2.0, 1.0, 1.0, true),
            ]
        );
        let retained_open = schedule
            .snapshots
            .iter()
            .filter(|s| s.retained)
            .map(|s| s.open_days)
            .sum::<f64>();
        assert_eq!((schedule.terminal_closed_days + retained_open) * 8.0, 17.0);

        // End collection before midnight, then close that final leaf before the catch-up snapshot.
        let schedule =
            nightly_schedule(utc("2027-01-02T00:00:00Z"), 0.75, [1, 0, 0], true).unwrap();
        let catch_up = schedule.snapshots.last().unwrap();
        assert_eq!(catch_up.time, utc("2027-01-03T03:00:00Z"));
        assert_eq!(
            (
                catch_up.covered_days,
                catch_up.open_days,
                schedule.terminal_closed_days
            ),
            (0.75, 0.0, 0.75)
        );
    }

    #[test]
    fn backup_at_the_start_is_excluded_and_backup_at_the_end_is_included() {
        let schedule =
            nightly_schedule(utc("2027-01-03T03:00:00Z"), 1.0, [1, 0, 0], false).unwrap();
        assert_eq!(schedule.snapshots.len(), 1);
        let final_snapshot = &schedule.snapshots[0];
        assert_eq!(final_snapshot.time, utc("2027-01-04T03:00:00Z"));
        assert_eq!(
            (
                final_snapshot.covered_days,
                final_snapshot.open_days,
                schedule.terminal_closed_days
            ),
            (1.0, 1.0, 0.0)
        );
        assert!(nightly_schedule(utc("2027-01-03T03:00:00Z"), f64::NAN, [1, 0, 0], false).is_err());
    }

    #[test]
    fn retention_counts_iso_weeks_across_years_and_keeps_oldest_with_spare_slots() {
        let retained = |retention| {
            nightly_schedule(utc("2026-12-28T04:00:00Z"), 10.0, retention, true)
                .unwrap()
                .snapshots
                .into_iter()
                .filter(|s| s.retained)
                .map(|s| s.time)
                .collect::<Vec<_>>()
        };
        let oldest = utc("2026-12-29T03:00:00Z");
        let month_end = utc("2026-12-31T03:00:00Z");
        let week_end = utc("2027-01-03T03:00:00Z");
        let newest = utc("2027-01-08T03:00:00Z");
        assert_eq!(retained([1, 2, 0]), [week_end, newest]);
        assert_eq!(retained([0, 3, 0]), [oldest, week_end, newest]);
        assert_eq!(retained([0, 0, 2]), [month_end, newest]);
        assert_eq!(retained([1, 2, 3]), [oldest, month_end, week_end, newest]);
    }

    #[test]
    fn pre_forget_manifest_counts_only_the_previous_nights_live_files() {
        let start = utc("2027-01-30T00:00:00Z");
        let schedule = nightly_schedule(start, 2.0, [1, 1, 1], true).unwrap();
        let [saturday, sunday, monday] = schedule.snapshots.as_slice() else {
            panic!("expected three nightly snapshots");
        };
        assert!(saturday.prior_retained.is_empty());
        assert_eq!(sunday.prior_retained, [0]);
        assert_eq!(monday.prior_retained, [1]);
        assert_eq!(monday.time, utc("2027-02-01T03:00:00Z"));
        assert!(monday.retained && !sunday.retained && !saturday.retained);

        // On Monday, Saturday's eight closed units are stored once. Monday still holds Sunday's open
        // and record files (1 + 9 units) alongside its own (8 + 16) before forget.
        let bytes = |s: &BackupSnapshot| 8.0 * (s.open_days + s.covered_days);
        let shared = 8.0 * monday.closed_days;
        let prior = monday
            .prior_retained
            .iter()
            .map(|&i| bytes(&schedule.snapshots[i]))
            .sum::<f64>();
        assert_eq!(shared + prior + bytes(monday), 42.0);
        assert_eq!(shared + bytes(monday), 32.0);

        // A second monthly slot retains the oldest Saturday on Sunday, then the
        // January and February representatives fill both slots on Monday.
        let schedule = nightly_schedule(start, 3.0, [1, 1, 2], true).unwrap();
        assert_eq!(schedule.snapshots[2].prior_retained, [0, 1]);
        assert_eq!(schedule.snapshots[3].prior_retained, [1, 2]);
    }
}

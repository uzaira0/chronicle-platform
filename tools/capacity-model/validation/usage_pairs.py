"""Compare saved PG19 usage captures. Run from tools/capacity-model with python3 -B validation/usage_pairs.py."""

import json
from pathlib import Path

if not __debug__:
    raise SystemExit(
        "Validation requires Python assertions. Disable -O and PYTHONOPTIMIZE."
    )

HERE = Path(__file__).resolve().parent
LOGS = HERE.parent / "inputs/bench/logs"


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def growth(run):
    return run["loaded_database_bytes"] - run["initial_database_bytes"]


def error(estimate, actual):
    return f"{estimate / actual - 1:+.2%}"


def check(run, profile):
    assert run["profile"] == profile
    assert (
        run["rows"] == profile["devices"] * profile["days"] * profile["events_per_day"]
    )
    assert run["total_bytes"] == sum(
        run[key]["table_bytes"] + run[key]["index_bytes"]
        for key in ("android_usage_events", "client_record_ids")
    )


anchor = load(LOGS / "usage-10x30.json")
print("""# Fresh inline usage on encrypted PG19

Run `python3 -B validation/usage_pairs.py` from `tools/capacity-model`. The [component forecasts](../VALIDATION.md#forward-usage-forecasts) were saved at `032bb9f2` before the three captures at `e56d212b`. Each used 192 events per device-day and the same text widths. Relation bytes include original IDs, indexes and TOAST.

| Devices × days | Events | Frozen forecast B | Measured B | Error | DB growth B | Insert WAL B |
|---|---:|---:|---:|---:|---:|---:|""")
rates = []
for shape in ("10x30", "100x90", "200x30"):
    name = f"usage-{shape}"
    profile = load(HERE.parent / f"studies/{name}.json")
    prediction = load(HERE / f"{name}-prediction.json")
    run = load(LOGS / f"{name}.json")
    check(prediction, profile)
    check(run, profile)
    assert shape == f"{profile['devices']}x{profile['days']}"
    assert (
        profile["pattern"] == anchor["profile"]["pattern"]
        and profile["events_per_day"] == 192
    )
    assert (
        run["image"] == anchor["image"]
        and run["distribution"] == anchor["distribution"]
    )
    n, db, wal = run["rows"], growth(run), run["inline_wal_bytes"]
    label = shape.replace("x", "×")
    estimate, actual = prediction["total_bytes"], run["total_bytes"]
    print(
        f"| [{label}](../inputs/bench/logs/{name}.json) | {n:,} | {estimate:,} | {actual:,} | "
        f"{error(estimate, actual)} | {db:,} | {wal:,} |"
    )
    scale = n / anchor["rows"]
    db_error = error(growth(anchor) * scale, db) if scale != 1 else "Reference"
    wal_error = (
        error(anchor["inline_wal_bytes"] * scale, wal) if scale != 1 else "Reference"
    )
    rates.append(
        f"| {label} | {db / n:.2f} | {wal / n:.2f} | {db_error} | {wal_error} |"
    )

print("""
## Retrospective comparison

Database growth includes control rows. Insert WAL covers the event and ID writes only. Each estimate multiplies the corresponding 10×30 rate by the larger run's event count. Error equals (estimate − measured) / measured. The larger captures were already available when these estimates were made.

| Devices × days | DB B/event | WAL B/event | DB growth error | Insert WAL error |
|---|---:|---:|---:|---:|""")
print(*rates, sep="\n")

capture = load(LOGS / "usage-10x30-backup.json")
repeat, backup = capture["usage"], capture["backup"]
check(repeat, anchor["profile"])
assert (
    repeat["image"] == anchor["image"]
    and repeat["distribution"] != anchor["distribution"]
)
print(f"""
The [10×30 backup run](usage-10x30-backup.md) changed the server distribution from `{anchor["distribution"][:12]}` to `{repeat["distribution"][:12]}`. Compared with the first run, relation bytes changed by {repeat["total_bytes"] - anchor["total_bytes"]:+,} B, database growth by {growth(repeat) - growth(anchor):+,} B and insert WAL by {repeat["inline_wal_bytes"] - anchor["inline_wal_bytes"]:+,} B. One run per distribution cannot establish the cause.

## Prospective backup and verification forecasts

The [40×30 workload](../studies/usage-40x30.json) holds out every metric. At [200×30](../studies/usage-200x30.json), database growth and insert WAL already have observations on the earlier distribution. Only the backup and verification metrics are new at that size. These estimates use the [10×30 backup capture](../inputs/bench/logs/usage-10x30-backup.json) alone.

| Devices × days | Events | DB growth B | Insert WAL B | Backup filesystem peak B | Temporary restored DB peak B | Backup and verification WAL B |
|---|---:|---:|---:|---:|---:|---:|""")
assert backup["both_passwords_verified"] and backup["backup_fs_initial_bytes"] == 0
base = repeat["initial_database_bytes"]
for devices in (40, 200):
    profile = load(HERE.parent / f"studies/usage-{devices}x30.json")
    assert profile == dict(repeat["profile"], devices=devices)
    factor = devices // repeat["profile"]["devices"]
    restored = base + factor * (backup["restored_database_peak_bytes"] - base)
    print(
        f"| {devices}×30 | {repeat['rows'] * factor:,} | {growth(repeat) * factor:,} | "
        f"{repeat['inline_wal_bytes'] * factor:,} | {backup['backup_fs_peak_bytes'] * factor:,} | "
        f"{restored:,} | {backup['backup_and_verification_generated_wal_bytes'] * factor:,} |"
    )

print(f"""
Multiply the 10×30 observations by 4 or 20. For the temporary database, keep {base:,} B fixed as a proxy for empty database overhead and scale only the excess. Compare each forecast with its matching measurement using the signed error above. Flag absolute errors above 15% separately, with missing values left unverified.

Run `cap -m 3G bash driver/usage_backup_40x30.sh ../../.work/pg19-release/frozen159` from `tools/capacity-model` with the [same installed distribution and images](usage-10x30-backup.md). The [adapter](../driver/usage_backup_40x30.sh) retains the original 1,536 MiB PGDATA and 512 MiB backup limits. Use it only for 40×30. At 200×30 the earlier loaded database plus all generated insert WAL would leave less than 75 MiB in PGDATA before restore space or temporary sorts. Actual WAL retention can differ.

The first restic set may contain fixed metadata and repeated content. Linear scaling can misstate its size and the WAL generated during verification. Sampling can miss short peaks. These are forecasts for one encrypted, synthetic usage workload with both password checks. No bound on retained WAL, host disk allocation, retention, mixed workloads or service throughput follows.""")

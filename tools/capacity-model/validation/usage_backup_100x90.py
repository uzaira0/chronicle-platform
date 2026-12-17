"""Replay the 90-day capture retrospectively, outside the 30-day holdout series."""

import argparse
import hashlib
import json
from fractions import Fraction
from pathlib import Path

from usage_backup_holdout import WAL, same_workload

HERE = Path(__file__).resolve().parent
MODEL = HERE.parent
LOGS = MODEL / "inputs/bench/logs"


def load(path):
    return json.loads(path.read_bytes())


def checked(root, name, expected):
    path = (root / name).resolve(strict=True)
    assert path.is_relative_to(root), name
    data = path.read_bytes()
    assert hashlib.sha256(data).hexdigest() == expected, name
    return data


def verify_raw(root, capture):
    lines = checked(root, "paired206.log", capture["log_sha256"]).splitlines()
    assert capture["postgres"].encode() in lines
    assert [json.loads(s) for s in lines if s.startswith(b"{")] == [
        capture["usage"],
        capture["backup"],
    ]
    source = capture["source_sha256"]
    checked(root, "paired206.sh", source["driver/usage_backup_100x90.sh"])
    image = checked(root, "paired206-jdk.log", capture["jdk_log_sha256"])
    assert image.decode().strip() == capture["migration_image_checked_before_and_after"]
    verified = checked(root, "paired206-input.log", capture["input_log_sha256"])
    manifest = (root / "frozen159/SHA256SUMS").read_text().splitlines()
    assert len(manifest) == capture["verified_server_files_before_run"] == 184
    assert verified.decode().splitlines() == [
        line.split("  ", 1)[1] + ": OK" for line in manifest
    ]
    distribution = hashlib.sha256()
    lib = root / "frozen159/chronicle-server/lib"
    expected = dict(line.split("  ", 1)[::-1] for line in manifest)
    for file in sorted(lib.iterdir()):
        checksum = hashlib.sha256(file.read_bytes()).digest()
        assert checksum.hex() == expected.pop(f"chronicle-server/lib/{file.name}")
        distribution.update(file.name.encode() + b"\0" + checksum)
    assert not expected
    assert distribution.hexdigest() == capture["usage"]["distribution"]


def replay(root=None):
    capture = load(LOGS / "usage-100x90-backup.json")
    assert capture["comparison"] == "retrospective" and capture["exit_code"] == 0
    for name, digest in capture["source_sha256"].items():
        if not name.startswith("frozen159/"):
            checked(MODEL, name, digest)
        elif root:
            checked(root, name, digest)
    if root:
        verify_raw(root, capture)

    first = load(LOGS / "usage-10x30-backup.json")
    second = load(LOGS / "usage-40x30-backup.json")
    same_workload(first, first, 10)
    same_workload(first, second, 40)
    for name, digest in first["source_sha256"].items():
        if not name.startswith("studies/"):
            assert capture["source_sha256"][name] == digest, name
    base, initial = first["usage"], first["backup"]
    usage, backup = capture["usage"], capture["backup"]
    assert capture["fixture"] == first["fixture"] == "frozen159"
    assert capture["postgres"] == first["postgres"]
    assert all(
        usage[k] == base[k] for k in ("distribution", "image", "initial_database_bytes")
    )
    assert backup["backup_image"] == initial["backup_image"]
    assert (
        backup["both_passwords_verified"] is True
        and backup["samples"] > 2
        and backup["seconds"] > 0
    )
    assert (
        backup["backup_fs_initial_bytes"]
        == 0
        < backup["backup_fs_end_bytes"]
        <= backup["backup_fs_peak_bytes"]
    )
    assert backup["pg_wal_peak_bytes"] >= backup["pg_wal_initial_bytes"] > 0
    assert backup["restored_database_peak_bytes"] > 0 and backup[WAL] > 0

    previous = load(LOGS / "usage-100x90.json")
    forecast = load(HERE / "usage-100x90-prediction.json")
    profile = load(MODEL / "studies/usage-100x90.json")
    assert profile == dict(base["profile"], devices=100, days=90)
    relations = ("android_usage_events", "client_record_ids")
    for run in (previous, forecast, usage):
        assert run["profile"] == profile and run["rows"] == 100 * 90 * 192
        assert all(
            0 < run[k]["toast_bytes"] <= run[k]["table_bytes"] for k in relations
        )
        assert run["total_bytes"] == sum(
            run[k]["table_bytes"] + run[k]["index_bytes"] for k in relations
        )
    assert (
        previous["distribution"] != usage["distribution"]
        and previous["image"] == usage["image"]
    )
    assert all(previous[k] == usage[k] for k in relations)

    # Extend the old comparisons by row count only. No 90-day value enters the fitted line.
    count = usage["rows"]
    factor, remainder = divmod(count, base["rows"])
    assert factor == 30 and not remainder
    slope = Fraction(
        second["backup"][WAL] - initial[WAL], second["usage"]["rows"] - base["rows"]
    )
    fitted = initial[WAL] + slope * (count - base["rows"])
    assert fitted.denominator == 1
    empty = base["initial_database_bytes"]
    rows = [
        ("Inline events and IDs", forecast["total_bytes"], usage["total_bytes"]),
        (
            "Database growth",
            factor * (base["loaded_database_bytes"] - empty),
            usage["loaded_database_bytes"] - empty,
        ),
        ("Insert WAL", factor * base["inline_wal_bytes"], usage["inline_wal_bytes"]),
        (
            "Backup filesystem peak",
            factor * initial["backup_fs_peak_bytes"],
            backup["backup_fs_peak_bytes"],
        ),
        (
            "Temporary database peak",
            empty + factor * (initial["restored_database_peak_bytes"] - empty),
            backup["restored_database_peak_bytes"],
        ),
        ("Verification WAL, fitted", int(fitted), backup[WAL]),
        ("Same WAL, proportional", factor * initial[WAL], backup[WAL]),
    ]
    output = []
    for metric, estimate, actual in rows:
        within = "Yes" if 100 * abs(estimate - actual) <= 15 * actual else "No"
        output.append(
            f"| {metric} | {estimate:,} | {actual:,} | {estimate / actual - 1:+.2%} | {within} |"
        )
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--evidence-root",
        type=Path,
        help="Optional directory with raw paired206 logs and frozen159",
    )
    args = parser.parse_args()
    result = replay(args.evidence_root.resolve() if args.evidence_root else None)
    print(*result, sep="\n")
    assert "\n".join(result) in (HERE / "usage-100x90-backup.md").read_text()

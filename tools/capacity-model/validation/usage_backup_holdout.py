"""Score a frozen forecast only against the matching first-backup workload."""

import argparse
import hashlib
import json
import re
from fractions import Fraction
from pathlib import Path

if not __debug__:
    raise SystemExit(
        "Validation requires Python assertions. Disable -O and PYTHONOPTIMIZE."
    )

HERE = Path(__file__).resolve().parent
WAL = "backup_and_verification_generated_wal_bytes"


def same_workload(reference, run, devices):
    usage, backup = run["usage"], run["backup"]
    assert usage["profile"] == json.loads(
        (HERE.parent / f"studies/usage-{devices}x30.json").read_bytes()
    )
    assert usage["profile"] == dict(reference["usage"]["profile"], devices=devices)
    assert usage["rows"] == devices * 30 * 192
    assert usage["total_bytes"] == sum(
        usage[key]["table_bytes"] + usage[key]["index_bytes"]
        for key in ("android_usage_events", "client_record_ids")
    )
    for key in ("image", "distribution"):
        assert usage[key] == reference["usage"][key]
    assert run["postgres"] == reference["postgres"]
    assert backup["backup_image"] == reference["backup"]["backup_image"]
    assert (
        backup["both_passwords_verified"] is True
        and backup["backup_fs_initial_bytes"] == 0
    )
    assert backup["backup_fs_peak_bytes"] >= backup["backup_fs_end_bytes"] > 0
    for path, digest in reference["source_sha256"].items():
        if not path.startswith("studies/"):
            assert run["source_sha256"][path] == digest, path


def main(holdout):
    runs = []
    for devices in (10, 40, holdout):
        path = HERE.parent / f"inputs/bench/logs/usage-{devices}x30-backup.json"
        run = json.loads(path.read_bytes())
        runs.append(run)
        same_workload(runs[0], run, devices)
    small, medium, held = runs
    for path, digest in held["source_sha256"].items():
        if not path.startswith("frozen159/"):
            source = (HERE.parent / path).resolve()
            assert source.is_relative_to(HERE.parent)
            assert hashlib.sha256(source.read_bytes()).hexdigest() == digest, path

    filename = (
        "usage-80x30-forecast.md"
        if holdout == 80
        else "usage-200x30-backup-forecast.md"
    )
    forecast = (HERE / filename).read_text()
    estimates = [
        int(n.replace(",", ""))
        for n in re.findall(r"^\| [^|]+ \| ([\d,]+) \|$", forecast, re.MULTILINE)
    ]
    usage, backup = held["usage"], held["backup"]
    base, first = small["usage"], small["backup"]
    factor = holdout // 10
    empty = base["initial_database_bytes"]
    assert estimates[:4] == [
        (base["loaded_database_bytes"] - empty) * factor,
        base["inline_wal_bytes"] * factor,
        first["backup_fs_peak_bytes"] * factor,
        empty + factor * (first["restored_database_peak_bytes"] - empty),
    ]
    slope = Fraction(
        medium["backup"][WAL] - small["backup"][WAL],
        medium["usage"]["rows"] - small["usage"]["rows"],
    )
    assert estimates[-1] == small["backup"][WAL] + slope * (
        usage["rows"] - small["usage"]["rows"]
    )
    measured = [
        usage["loaded_database_bytes"] - usage["initial_database_bytes"],
        usage["inline_wal_bytes"],
        backup["backup_fs_peak_bytes"],
        backup["restored_database_peak_bytes"],
        backup[WAL],
    ]
    linear = first[WAL] * factor
    assert f"{linear:,} B" in forecast
    for prediction, actual in zip(
        [*estimates, linear], [*measured, backup[WAL]], strict=True
    ):
        error = prediction / actual - 1
        result = "Yes" if abs(error) <= 0.15 else "No"
        print(f"{prediction:,} | {actual:,} | {error:+.2%} | {result}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("devices", type=int, nargs="?", choices=(80, 200), default=80)
    main(parser.parse_args().devices)

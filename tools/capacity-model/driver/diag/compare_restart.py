"""Timings of each calibration point before and after the OrbStack restart of 8 Dec:
    python3 -I compare_restart.py   (pairs calib/pre-restart/X with calib/runs/X)
Prints a Markdown table: per timing, the pre and post values and post/pre.
"""
import json
import os

MW = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
FIELDS = [
    ("load readings/s", lambda r: r["load"]["readings_per_s"]),
    ("load PG CPU s", lambda r: r["load"]["cpu_s"]),
    ("week/stream s", lambda r: r["download_week_stream"]["total_s"]),
    ("week/all s", lambda r: r["download_week_all"]["total_s"]),
    ("participant s", lambda r: r["export_participant"]["total_s"]),
    ("dashboard s", lambda r: r["dashboard"]["s"]),
    ("REPACK s", lambda r: r["repack"]["s"]),
    ("backup CPU s", lambda r: r["backup"]["cpu_s"]),
    ("move total s", lambda r: r["move"]["total_s"]),
]


def main():
    pre_dir = os.path.join(MW, "calib/pre-restart")
    print("| Run | Timing | Before the restart | After | After / before |")
    print("|---|---|---:|---:|---:|")
    for name in sorted(os.listdir(pre_dir)):
        a, b = os.path.join(pre_dir, name, "result.json"), os.path.join(MW, "calib/runs", name, "result.json")
        if not (os.path.exists(a) and os.path.exists(b) and os.path.exists(os.path.join(MW, "calib/runs", name, ".post"))):
            continue
        ra, rb = json.load(open(a))["raw"], json.load(open(b))["raw"]
        for label, f in FIELDS:
            try:
                x, y = f(ra), f(rb)
            except (KeyError, TypeError):
                continue
            print(f"| {name} | {label} | {x:.4g} | {y:.4g} | {y / x:.2f} |" if x else f"| {name} | {label} | {x} | {y:.4g} | – |")


if __name__ == "__main__":
    main()

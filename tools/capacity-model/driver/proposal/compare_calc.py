"""PROPOSAL.md's computed figures (proposal-work/calc.py, run now) beside the capacity model's values.

    python3 -I compare_calc.py [COEF.toml] > OUT.md

calc.py is run and its newest "DISK BUDGET (data | disk | disk+month | ...)" table is read from what it prints, so
the calc.py column follows calc.py (no figure is typed in here). Each case is studies/default.toml or
studies/accel30-allday.toml with the collection length changed; the model is run through `capacity-model predict`.
"""
import contextlib
import io
import json
import os
import runpy
import re
import subprocess
import sys
import tomllib

CRATE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
TARGET = os.environ.get("CARGO_TARGET_DIR", os.path.join(CRATE, "target"))
BIN = os.environ.get("CAP_CLI", os.path.join(TARGET, "release", "capacity-model"))
WORK = os.path.join(os.path.dirname(os.path.realpath(__file__)), "cases")
PW = os.path.abspath(os.environ["CAP_PROPOSAL_WORK"])

# calc.py's V21 tables price nanosecond offsets and monthly partitions (its "disk + month" column); the model's default
# is the decided design (weekly, microseconds) since 9 Dec, so each case sets calc.py's two choices
CALC = {"schema.offsets": "ns", "schema.partition": "month"}
# (label, study file, settings, the calc.py row it is compared with)
CASES = [
    ("50 Hz screen-on default, 1 month", "default.toml", {"study.collection_days": 30, **CALC}, "default study, 1 month"),
    ("50 Hz screen-on default, 3 months", "default.toml", {"study.collection_days": 91, **CALC}, "default study, 3 months"),
    ("30 Hz all-day accelerometer, 1 month", "accel30-allday.toml", {"study.collection_days": 30, **CALC}, "30 Hz acc, 1 month"),
    ("30 Hz all-day accelerometer, 3 months", "accel30-allday.toml", {"study.collection_days": 91, **CALC}, "30 Hz acc, 3 months"),
]


def calc_table():
    """The newest DISK BUDGET table calc.py prints: {row label: {column: GB}} and the table's title."""
    out = subprocess.run([sys.executable, "-I", "calc.py"], cwd=PW, check=True, capture_output=True, text=True).stdout
    lines = out.splitlines()
    heads = [i for i, l in enumerate(lines) if l.startswith("== ") and "DISK BUDGET (data |" in l]
    if not heads:
        raise SystemExit("calc.py printed no DISK BUDGET (data | ...) table")
    i = heads[-1]
    cols = [c.strip() for c in lines[i][lines[i].index("(") + 1:lines[i].rindex(")")].split("|")]
    unit = {"GB": 1.0, "TB": 1000.0, "MB": 0.001}
    rows = {}
    for l in lines[i + 1:]:
        if not l.startswith("|"):
            break
        cells = [c.strip() for c in l.strip("|").split("|")]
        vals = {}
        for name, cell in zip(cols, cells[1:]):
            m = re.match(r"([\d.,]+) \+ ([\d.,]+) = [\d.,]+ GB", cell)
            if m:  # "sensor + records = data"
                vals["sensor"], vals["records"] = float(m.group(1).replace(",", "")), float(m.group(2).replace(",", ""))
                continue
            m = re.match(r"([\d.,]+) (GB|TB|MB)$", cell)
            if m:
                vals[name] = float(m.group(1).replace(",", "")) * unit[m.group(2)]
        rows[cells[0]] = vals
    return lines[i][3:lines[i].index("(")].strip(), rows


def calc_exact():
    """Sensor, record and uploads GB of each calc.py case unrounded, from calc.py's own functions (its table prints
    one decimal: 2.3 - 0.6 GB gave 1.7 GB of records and a 0.94 ratio; Neon and Sol, 90d6ef01). calc.py runs once,
    its printing discarded; the expressions are those of its newest DISK BUDGET table."""
    cwd = os.getcwd()
    os.chdir(PW)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            g = runpy.run_path(os.path.join(PW, "calc.py"), run_name="calc")
    finally:
        os.chdir(cwd)
    n, v11, rec8, upl = g["N"], g["v11_day"], g["rec8"], g["UPLDAY"]
    return {name: {"sensor": n * d * v11(c, 0) / 1e9, "records": rec8(d, 200, 0), "uploads": n * d * upl / 1e9} for name, c, d in g["CASES6"]}


def toml_dump(d, prefix=""):
    """Minimal TOML writer for the study files (tables, arrays of tables, scalars, scalar arrays)."""
    out, tables, arrays = [], [], []
    for k, v in d.items():
        if isinstance(v, dict):
            tables.append((k, v))
        elif isinstance(v, list) and v and isinstance(v[0], dict):
            arrays.append((k, v))
        else:
            out.append(f"{k} = {json.dumps(v)}")
    for k, v in tables:
        out.append(f"\n[{prefix}{k}]")
        out.append(toml_dump(v, prefix + k + "."))
    for k, v in arrays:
        for item in v:
            out.append(f"\n[[{prefix}{k}]]")
            out.append(toml_dump(item, prefix + k + "."))
    return "\n".join(out)


def predict(study, sets, coef, engine):
    d = tomllib.load(open(os.path.join(CRATE, "studies", study), "rb"))
    for path, v in {**sets, "backup.engine": engine}.items():
        cur = d
        *head, last = path.split(".")
        for h in head:
            cur = cur.setdefault(h, {})
        cur[last] = v
    os.makedirs(WORK, exist_ok=True)
    f = os.path.join(WORK, f"{study[:-5]}-{sets['study.collection_days']}-{engine}.toml")
    with open(f, "w") as fh:
        fh.write(toml_dump(d) + "\n")
    args = [BIN, "predict", f] + (["--coef", coef] if coef else [])
    return json.loads(subprocess.run(args, check=True, capture_output=True, text=True).stdout)


def gb(x):
    return f"{x / 1e9:,.3f}" if abs(x) < 1e10 else f"{x / 1e9:,.1f}"


def main():
    coef = sys.argv[1] if len(sys.argv) > 1 else None
    title, table = calc_table()
    exact = calc_exact()
    for row, vals in exact.items():
        table.setdefault(row, {}).update(vals)
    print(f"calc.py column: its newest table, \"{title}\" (calc.py run now); sensor, records and uploads unrounded from calc.py's functions.\n")
    print("| Case | Figure | PROPOSAL (calc.py), GB | Model, GB | Model range, GB | Model / calc.py |")
    print("|---|---|---:|---:|---:|---:|")
    for label, study, sets, row in CASES:
        old = table.get(row, {})
        p = {e: predict(study, sets, coef, e) for e in ("pgbackrest", "pgdump_full", "pgdump_partitioned", "pgdump_restic")}
        v = lambda k, e="pgbackrest": p[e][k]
        disk = {k: v(k)["value"] for k in ("disk.data_disk_used", "disk.repack_reserve")}
        # calc.py's records include the uploads table (its own "uploads" column); the model's disk.records.total does
        # not (disk.uploads), so the record row compares records without uploads on both sides
        rec_calc = old.get("records") - old["uploads"] if old.get("records") is not None and old.get("uploads") is not None else None
        rows = [
            ("Sensor table", old.get("sensor"), v("disk.sensor.total")),
            ("Record tables (without the uploads table)", rec_calc, v("disk.records.total")),
            # calc.py prices the usage lookups (app_components) inside its record figure; the model puts them in
            # disk.small with stream_days, streams and the catalog
            # calc.py prices the interned apps inside its record tables; the model keeps them in disk.small, and
            # disk.lookups is that part alone, so this row compares the same relations (Sol, 77a9714c)
            ("Record tables + interned apps (the same relations as calc.py's record figure)", rec_calc, {k: v("disk.records.total")[k] + v("disk.lookups")[k] for k in ("value", "lo", "hi")}),
            ("Uploads table", old.get("uploads"), v("disk.uploads")),
            ("Data disk with the repack reserve", old.get("disk+month"), {"value": disk["disk.data_disk_used"] + disk["disk.repack_reserve"],
                "lo": v("disk.data_disk_used")["lo"] + v("disk.repack_reserve")["lo"], "hi": v("disk.data_disk_used")["hi"] + v("disk.repack_reserve")["hi"]}),
            ("Backups, today's scheme (daily full pg_dump)", old.get("today's scheme"), v("backup.per_location", "pgdump_full")),
            ("Backups, option A (partition-aware pg_dump)", old.get("option A monthly"), v("backup.per_location", "pgdump_partitioned")),
            ("Backups, option A + B (with restic)", old.get("option A + B monthly"), v("backup.per_location", "pgdump_restic")),
            ("Backups, pgBackRest (12.1 C, the rejected alternative; peak)", old.get("C peak"), v("backup.per_location")),
            ("Backups, pgBackRest after the last expire", old.get("C after expire"), v("backup.per_location_after_expire")),
        ]
        for name, o, m in rows:
            ratio = f"{m['value'] / 1e9 / o:.2f}" if o else "–"
            print(f"| {label} | {name} | {f'{o:,.3f}' if o is not None and o < 10 else f'{o:,.1f}' if o is not None else '–'} | {gb(m['value'])} | {gb(m['lo'])}–{gb(m['hi'])} | {ratio} |")


if __name__ == "__main__":
    main()

"""Add the Mac's load average to finished runs that ran before capdrive recorded it (8 Dec).

    python3 -I backfill_load.py RUN_DIR [RUN_DIR ..]

The run's start, timed-load start and end come from its log (logs/NAME.log, or RUN_DIR.log beside a moved run;
local times of 8 Dec, -06:00). The load average is the runaway-guard sample (every 15 min,
~/echos/logs/runaway-guard/2026-12.jsonl) nearest each time, within 10 min; recorded as
conditions.loadavg_*_sampled with that sample's time, so it is not confused with a reading taken by the driver.
"""
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

MW = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
GUARD = os.path.expanduser("~/echos/logs/runaway-guard/2026-12.jsonl")
TZ = timezone(timedelta(hours=-6))
DAY = datetime(2026, 12, 8, tzinfo=TZ)


def samples():
    out = []
    for line in open(GUARD):
        try:
            d = json.loads(line)
            out.append((datetime.fromisoformat(d["timestamp"]), [d["load_1min"], d["load_5min"], d["load_15min"]]))
        except (ValueError, KeyError):
            continue
    return out


def nearest(ss, t):
    best = min(ss, key=lambda s: abs((s[0] - t).total_seconds()))
    if abs((best[0] - t).total_seconds()) > 600:
        return None
    return {"at": best[0].astimezone(TZ).isoformat(timespec="seconds"), "load": best[1]}


def times(logpath):
    start = load = end = None
    for line in open(logpath):
        m = re.match(r"(\d\d):(\d\d):(\d\d) (.*)", line)
        if not m:
            continue
        t = DAY.replace(hour=int(m[1]), minute=int(m[2]), second=int(m[3]))
        start = start or t
        if "timing lock held" in m[4] or (load is None and m[4].startswith("load:")):
            load = load or t
        if "wrote" in m[4] and "result.json" in m[4]:
            end = t
    return start, load, end


def main():
    ss = samples()
    for d in sys.argv[1:]:
        d = d.rstrip("/")
        path = os.path.join(d, "result.json")
        res = json.load(open(path))
        cond = res.setdefault("conditions", {})
        if "loadavg_start" in cond or "loadavg_start_sampled" in cond:
            print(d, "has load averages")
            continue
        name = os.path.basename(d)
        log = d + ".log" if os.path.exists(d + ".log") else os.path.join(MW, "logs", name + ".log")
        start, load, end = times(log)
        for key, t in (("start", start), ("load_start", load), ("end", end)):
            if t is not None:
                cond[f"loadavg_{key}_sampled"] = nearest(ss, t)
        cond["loadavg_source"] = "runaway-guard 15-min samples nearest the log's times (diag/backfill_load.py)"
        tmp = path + ".part"
        with open(tmp, "w") as f:
            json.dump(res, f, indent=1)
        os.replace(tmp, path)
        print(name, {k: (v or {}).get("load", [None])[0] if isinstance(v, dict) or v is None else v for k, v in cond.items() if k.endswith("sampled")})


if __name__ == "__main__":
    main()

# Fresh PG19 backup, 120 Android devices over 60 days

All six forecasts met the 15% absolute error target in the [15 December 2026 capture](../inputs/bench/logs/usage-120x60-backup.json). The largest error was a 136,887,270 B overestimate of WAL generated during backup and verification. The forecast interpolates by event count between the current206 runs of 200 devices for 30 days and 100 devices for 90 days. At 192 events per device-day, 1,382,400 events span 40% of the interval from 1,152,000 to 1,728,000.

| Measure | Forecast B | Measured B | (Forecast − measured) / measured |
|---|---:|---:|---:|
| Event and ID relations including indexes | 777,451,930 | 776,265,728 | +0.15% |
| Database growth | 779,124,736 | 777,734,128 | +0.18% |
| Insert WAL | 1,058,843,650 | 1,040,582,056 | +1.75% |
| Backup filesystem at completion | 91,214,643 | 92,069,888 | −0.93% |
| Temporary restored database peak, sampled | 683,321,068 | 683,317,791 | +0.00048% |
| Backup and verification WAL | 1,135,095,502 | 998,208,232 | +13.71% |

The frozen run used platform `a8bdf37d`, server `d6ce9263` and Percona PostgreSQL 19.0.1 on linux/amd64 under arm64 emulation. The earlier run lacked complete cgroup evidence and the first frozen attempt stopped at a Python import. The table uses the complete repeat, `current208/frozen2.log`. Both passwords verified against the first encrypted backup. Across 287 samples in 181.461 seconds, backup storage peaked at 92,073,984 B and the WAL directory stayed at or below its initial 1,056,964,608 B. Sampling can miss brief peaks.

WAL insert positions advanced 56 B during initialization, 499,224,664 B during backup and the first restore, 56 B during status and 498,983,008 B during the second restore. Another 448 B fell outside these intervals. These figures apply to fresh synthetic usage and an empty repository. They do not establish retained backup sizes, mixed workloads or native CPU requirements.

## Offline verification

From `tools/capacity-model`, check the frozen input hashes, interpolate both training captures and score all six observations. The JSON also preserves the raw log digests, image identities, WAL positions and cumulative cgroup readings.

```sh
cap -m 1G python3 -B - <<'PY'
import hashlib, json
from pathlib import Path

d = json.loads(Path("inputs/bench/logs/usage-120x60-backup.json").read_text())
for path, digest in d["source_sha256"].items():
    assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == digest
u, b, f = d["usage"], d["backup"], d["forecast"]
p = {k: u["profile"][k] for k in ("devices", "days", "events_per_day", "pattern")}
for name, obj, indent in [("profile.json", p, None), ("forecast.json", f, 2)]:
    raw = (json.dumps(obj, indent=indent) + "\n").encode()
    assert hashlib.sha256(raw).hexdigest() == d["fixture_sha256"][name]
assert b["both_passwords_verified"] and f["tolerance"] == 0.15
assert u["rows"] == f["rows"] == p["devices"] * p["days"] * p["events_per_day"]
lo, hi = d["training_current206"]
weight = (u["rows"] - lo["rows"]) / (hi["rows"] - lo["rows"])
actual = u | b | dict(growth=u["loaded_database_bytes"] - u["initial_database_bytes"])
for key, prediction in f["bytes"].items():
    low = lo["bytes"][key]
    assert prediction == round(low + weight * (hi["bytes"][key] - low))
    error = prediction / actual[key] - 1
    print(key, prediction, actual[key], f"{error:+.5%}")
    assert abs(error) <= f["tolerance"]
PY
```

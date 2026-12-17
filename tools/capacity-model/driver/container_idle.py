"""Snapshot of the local chronicle-selfhost-3 stack's memory (docker stats --no-stream, read only) into
calib/container-idle.json. Takes the larger of the earlier reading and this one per container (idle varies)."""
import os
import json, subprocess, time
OUT = os.path.join(os.path.dirname(os.path.realpath(__file__)), "calib", "container-idle.json")
UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}
names = {"backend": "chronicle-selfhost-3-backend-1", "web": "chronicle-selfhost-3-web-1", "backup": "chronicle-selfhost-3-db-backup-1", "postgres": "chronicle-selfhost-3-postgres-1"}
out = {"taken": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "samples": 5}
reads = {k: [] for k in names}
for _ in range(5):
    r = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}", *names.values()], capture_output=True, text=True, check=True)
    for line in r.stdout.splitlines():
        n, use = line.split("\t")
        v = use.split(" / ")[0]
        for u, f in sorted(UNITS.items(), key=lambda x: -len(x[0])):
            if v.endswith(u):
                b = float(v[: -len(u)]) * f
                break
        for k, nm in names.items():
            if nm == n:
                reads[k].append(b)
    time.sleep(2)
for k, nm in names.items():
    out[k] = {"container": nm, "bytes": max(reads[k]), "min": min(reads[k])}
json.dump(out, open(OUT, "w"), indent=1)
print(json.dumps(out))

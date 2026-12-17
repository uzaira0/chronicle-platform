"""Model against run for chosen keys: python -I compare.py COEF.toml KEY[,KEY..] RUN [RUN ..]

Prints, per run, the driver's raw payload per reading and the model's prediction next to the measured value of each key.
"""
import os
import json
import subprocess
import sys

MW = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
TARGET = os.environ.get("CARGO_TARGET_DIR", os.path.join(os.path.dirname(MW), "target"))
BIN = os.environ.get("CAP_CLI", os.path.join(TARGET, "release", "capacity-model"))


def main():
    coef, keys, runs = sys.argv[1], sys.argv[2].split(","), sys.argv[3:]
    for r in runs:
        path = f"{MW}/calib/runs/{r}/result.json"
        d = json.load(open(path))
        x = d["raw"]["data"]
        out = subprocess.run([BIN, "predict", path, "--coef", coef], capture_output=True, text=True)
        if out.returncode != 0:
            print(r, "predict failed:", out.stderr.strip()[-300:])
            continue
        p = json.loads(out.stdout)
        cells = [f"payload {x['payload_bytes'] / max(1, x['readings']):.3f} B/r (model {p.get('payload_bytes_per_reading', {}).get('value', float('nan')):.3f})"]
        for k in keys:
            mv = d["measured"].get(k)
            pv = p.get(k, {}).get("value")
            if mv is None or pv is None:
                cells.append(f"{k} n/a")
            else:
                cells.append(f"{k} {pv:,.0f} vs {mv:,.0f} ({100 * (pv / mv - 1):+.1f}%)" if mv else f"{k} {pv:,.0f} vs 0")
        print(r, " | ".join(cells))


if __name__ == "__main__":
    main()

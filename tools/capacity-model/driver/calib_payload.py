"""Payload and wire-size calibration for the capacity model (byte counts only; no database, no timing).

For each data profile, sampling rate and burst size, encode bursts with the benchmark's own codecs
(bench/bench_lib.py Codec, the same code RESULTS.md measured) and record:
- pcodec bytes per array (each axis, offsets), so the model can fit bytes(n) = a + b*n per array;
- zstd-19 plain, zstd-3 shuffled and raw payload bytes (whole payload);
- the protobuf wire size of the burst (PROPOSAL 10.2 sensor message, hand-encoded) and its DEFLATE level 6 size
  inside upload requests of 15 minutes of one stream;
- stream-day pcodec bytes (S6b) for runs of consecutive bursts.

Profiles:
- wisdm:      WISDM v1.1 accelerometer (bench_lib.parse_wisdm), ~20 Hz native, offsets as bench_lib.Dataset;
- hapt_acc:   UCI HAPT accelerometer, 50 Hz, m/s^2 float32 (as bench_lib.BurstDataset);
- hapt_gyro:  UCI HAPT gyroscope, 50 Hz, rad/s float32;
- synthetic:  bench_lib.synthetic_modern (16-bit +-8 g with noise), 50 Hz;
- tablet_acc, tablet_gyro, tablet_gravity, tablet_linacc, tablet_mag, tablet_rotvec: the SM-X210 tablet's own
  50 Hz readings (battery-30hz-20261208 runs/m6_50_plain/raw, the export RESULTS.md's S5final rows use; the tablet
  lay still, so the accelerometer and gyroscope are sensor noise; the fused sensors' floats are noisy in every
  mantissa bit either way). Every value the export has: rotation vector 5, the others 3. The tablet's own bursts
  (a new burst where the spacing exceeds 2.5 periods and 50 ms, tablet_ds.py's rule) are cut into n-reading bursts;
  a burst size longer than most of them is cut from the recording joined end to end.
Each (profile, rate, burst size) cell takes at most 240,000 readings in bursts spread evenly over the whole
recording. Lower rates are made by keeping every k-th reading (50 -> 25, 10, 5 Hz). Offsets: nominal period plus
normal(0, 300 us) jitter rounded to the microsecond (the HAPT rule in BurstDataset) for every profile but wisdm
and the tablet's (their own times).

Nanosecond offsets (the user's decision of 8 Dec; PROPOSAL 5.1 codec 1 stores int64 ns offsets from the floored
microsecond burst start): the tablet's are its stored wall-clock nanoseconds; the others are made as
bench/ns_times.add_ns does with "android-us" (sensor ns digits, a 0.5-8 ms callback age, Instant.now() to the
microsecond), from a separate random stream, so they leave the microsecond offsets as they were. Both arrays are recorded:
`off` (microseconds) and `off_ns`. The wire size is recorded for the message the runs used (`wire_*`, delta_us) and
for PROPOSAL 10.2's current message (`wire_ns_*`: capture_seq, burst_start as seconds + nanos, build, delta_ns).
For the tablet profiles the per-burst payload sizes (codec 1, ns offsets) go to bytes-codec-tablet.jsonl, the
spread the model's TOAST split uses (the Rust probe measured the other profiles).

Usage: python -I calib_payload.py OUT.jsonl RAWDIR [SPREAD.jsonl]
RAWDIR receives the raw float32 (n,3) arrays per three-value profile for the Rust codec probe and the run driver.
"""
import os
import glob
import json
import re
import sys
import zlib

import numpy as np

sys.path.insert(0, os.path.abspath(os.environ.get("CAP_BENCH", os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "bench"))))
import bench_lib as L  # noqa: E402
from pcodec import standalone as pco  # noqa: E402

SEED = 20261208
TABLET = os.environ["CAP_TABLET_RAW"]
TABLET_SENSORS = {"tablet_acc": "accelerometer", "tablet_gyro": "gyroscope", "tablet_gravity": "gravity",
                  "tablet_linacc": "linearAcceleration", "tablet_mag": "magnetometer", "tablet_rotvec": "rotationVector"}
SHAPE_LEVELS = [0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 0.975, 0.99, 0.995]
WISDM_GAPS = {}
MAX_READINGS = 240_000          # per (profile, rate, burst size) cell
BURSTS = [25, 50, 150, 300, 600, 900, 1500, 3000]
RATES = [50, 25, 10, 5]


def tablet_runs(name):
    """The tablet's own bursts: float32 (n, width) values and int64 wall-clock ns times, in time order."""
    sensor = TABLET_SENSORS[name]
    meta = open(f"{TABLET}/{sensor}.meta").read()
    width = int(re.search(r"floatsPerRow=(\d+)", meta).group(1))
    d = np.fromfile(f"{TABLET}/{sensor}.bin", dtype=np.dtype([("t", "<i8"), ("v", "<f4", (width,))]))
    d = d[np.argsort(d["t"], kind="stable")]
    t_us = d["t"] // 1000
    keep = np.concatenate(([True], np.diff(t_us) > 0))
    d = d[keep]
    t_us = d["t"] // 1000
    g = np.diff(t_us)
    period = float(np.median(g))
    cuts = np.nonzero((g > 2.5 * period) & (g > 50_000))[0] + 1
    edges = np.concatenate(([0], cuts, [len(d)]))
    runs = [np.ascontiguousarray(d["v"][a:b]) for a, b in zip(edges[:-1], edges[1:])]
    times = [d["t"][a:b].astype(np.int64) for a, b in zip(edges[:-1], edges[1:])]
    return runs, times


def ns_android_us(off, base_us, rng):
    """bench/ns_times.add_ns, model "android-us", for one burst: ns offsets from the floored-us start of the times."""
    n = len(off)
    ts = (base_us + off.astype(np.int64)) * 1000 + rng.integers(0, 1000, n)
    d = rng.integers(500_000, 8_000_001, n)
    w = ts + d
    t = (w - w % 1000) - d
    if np.any(np.diff(t) <= 0):
        t = np.maximum.accumulate(t) + np.arange(n)
    return t - (t[0] // 1000) * 1000


def profile_runs(name):
    """List of float32 (n,3) recordings at the profile's native rate, and the native rate."""
    if name == "wisdm":
        src = L.parse_wisdm()
        runs = []
        for u in sorted(src):
            a = np.array([r[1:] for r in src[u]], dtype=np.float64).astype(np.float32)
            ts = np.array([r[0] for r in src[u]], dtype=np.int64)
            g = np.diff(ts) // 1000
            g = np.where((g > 0) & (g <= 1_000_000), g, 50_000)
            WISDM_GAPS[len(runs)] = g
            runs.append(a)
        return runs, 20
    if name == "synthetic":
        _t, x, y, z = L.synthetic_modern(1_000_000)
        return [np.stack([x, y, z], axis=1)], 50
    kind = name.split("_")[1]
    runs = []
    for f in sorted(glob.glob(f"{L.HAPT}/{kind}_exp*_user*.txt")):
        a = np.loadtxt(f)
        runs.append((a * 9.80665).astype(np.float32) if kind == "acc" else a.astype(np.float32))
    return runs, 50


def offsets(n, hz, rng, wisdm_gaps=None):
    if wisdm_gaps is not None:
        g = wisdm_gaps
    else:
        g = int(round(1e6 / hz)) + np.rint(rng.normal(0, 300, n - 1)).astype(np.int64)
        g = np.maximum(g, 1)
    return np.concatenate(([0], np.cumsum(g))).astype(np.int64)


def varint(u):
    out = bytearray()
    while True:
        b = u & 0x7F
        u >>= 7
        if u:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def zz(v):
    return (v << 1) ^ (v >> 63)


def field(tag, wire, payload):
    return varint((tag << 3) | wire) + payload


def wire_burst(off, xyz, base_us):
    """PROPOSAL 10.2 sensor message: source, burst_start_us, zone, utc_offset_minutes, delta_us packed sint64,
    value_count, values packed fixed32 axis by axis, accuracy packed sint32 (one per reading)."""
    n = len(off)
    d = np.diff(off, prepend=0)
    deltas = b"".join(varint(int(zz(int(v)) & 0xFFFFFFFFFFFFFFFF)) for v in d)
    vals = b"".join(xyz[:, k].astype("<f4").tobytes() for k in range(xyz.shape[1]))
    acc = bytes([3]) * n
    zone = b"America/Santiago"
    msg = (field(1, 0, varint(1)) + field(2, 0, varint(zz(base_us))) + field(3, 2, varint(len(zone)) + zone)
           + field(4, 0, varint(zz(-180) & 0xFFFFFFFF)) + field(5, 2, varint(len(deltas)) + deltas)
           + field(6, 0, varint(xyz.shape[1])) + field(7, 2, varint(len(vals)) + vals)
           + field(8, 2, varint(len(acc)) + acc))
    return field(1, 2, varint(len(msg)) + msg)


def wire_burst_ns(off_ns, vals, t0_ns, seq):
    """PROPOSAL 10.2's current sensor message: source, capture_seq, burst_start (sint64 seconds + int32 nanos),
    timezone, offset_seconds sint32, build, delta_ns packed sint64 (from burst_start), value_count, values packed
    fixed32 axis by axis, accuracy packed sint32 (one per reading)."""
    n = len(off_ns)
    t = off_ns - off_ns[0]
    d = np.diff(t, prepend=0)
    deltas = b"".join(varint(int(zz(int(v)) & 0xFFFFFFFFFFFFFFFF)) for v in d)
    vals_b = b"".join(vals[:, k].astype("<f4").tobytes() for k in range(vals.shape[1]))
    acc = bytes([3]) * n
    zone = b"America/Santiago"
    sec, nanos = divmod(int(t0_ns), 1_000_000_000)
    msg = (field(1, 0, varint(1)) + field(2, 0, varint(seq)) + field(3, 0, varint(zz(sec))) + field(4, 0, varint(nanos))
           + field(5, 2, varint(len(zone)) + zone) + field(6, 0, varint(zz(-10800) & 0xFFFFFFFF)) + field(7, 0, varint(1))
           + field(8, 2, varint(len(deltas)) + deltas) + field(9, 0, varint(vals.shape[1]))
           + field(10, 2, varint(len(vals_b)) + vals_b) + field(11, 2, varint(len(acc)) + acc))
    return field(1, 2, varint(len(msg)) + msg)


def deflate(body):
    c = zlib.compressobj(6, zlib.DEFLATED, -15)
    return len(c.compress(body) + c.flush())


def main():
    out_path, rawdir = sys.argv[1], sys.argv[2]
    spread_path = sys.argv[3] if len(sys.argv) > 3 else None
    rng = np.random.default_rng(SEED)
    rng_ns = np.random.default_rng(SEED + 1)   # nanosecond digits: a separate stream, the us offsets stay as they were
    spread_fh = open(spread_path, "w") if spread_path else None
    zstd19 = L.Codec(L.C_ZSTD19_PLAIN, "zstd19", 19)
    zstd3 = L.Codec(L.C_ZSTD3_SHUF, "zstd3s", 3)
    raw = L.Codec(L.C_RAW, "raw")
    with open(out_path, "w") as fh:
        for prof in ["wisdm", "hapt_acc", "hapt_gyro", "synthetic"] + list(TABLET_SENSORS):
            tablet = prof.startswith("tablet_")
            if tablet:
                runs, truns = tablet_runs(prof)
                native = 50
            else:
                runs, native = profile_runs(prof)
                truns = None
            allv = np.concatenate(runs)
            if allv.shape[1] == 3:
                allv.astype("<f4").tofile(f"{rawdir}/{prof}.f32")   # (n,3) row-major, for the Rust probe
            width = allv.shape[1]
            print(prof, "readings", len(allv), "values", width, "native Hz", native, flush=True)
            rates = [native] if prof == "wisdm" else RATES
            for hz in rates:
                k = max(1, native // hz)
                dec = [r[::k] for r in runs]
                dec_t = [t[::k] for t in truns] if tablet else None
                for n in BURSTS:
                    src, src_t = dec, dec_t
                    if tablet and sum(len(r) >= n for r in dec) < 20:
                        # longer than most of the tablet's own bursts: cut from the recording joined end to end
                        src, src_t = [np.concatenate(dec)], [np.concatenate(dec_t)]
                    # every n-reading burst of the recording, then at most MAX_READINGS of them spread evenly over it
                    # (the runs take bursts from random places in the whole recording; the first 240,000 readings
                    # alone put HAPT gyroscope's payload 4% above RESULTS.md's whole-recording figure)
                    every = [(ri, i) for ri, r in enumerate(src) for i in range(0, len(r) - n + 1, n)]
                    if not every:
                        continue
                    keep = max(1, MAX_READINGS // n)
                    if len(every) > keep:
                        every = [every[int(j)] for j in np.unique(np.linspace(0, len(every) - 1, keep).round().astype(int))]
                    bursts = [(ri, i, src[ri][i:i + n]) for ri, i in every]
                    total = n * len(bursts)
                    names = ["x", "y", "z"] + [f"v{c}" for c in range(3, width)]
                    arr = {a: 0 for a in names + ["off", "off_ns"]}
                    pz19 = pz3 = praw = 0
                    wire = 0
                    deflated = 0
                    wire_ns = 0
                    deflated_ns = 0
                    req = []
                    req_ns = []
                    sizes_ns = []
                    req_bursts = max(1, int(900 * hz / n))  # 15 minutes of continuous collection per request
                    base = 1_790_000_000_000_000
                    for j, (ri, i0, b) in enumerate(bursts):
                        if tablet:
                            t = src_t[ri][i0:i0 + n]
                            off = (t // 1000 - t[0] // 1000).astype(np.int64)
                            off_ns = (t - (t[0] // 1000) * 1000).astype(np.int64)
                        elif prof == "wisdm":
                            # the source's own gaps at its native ~20 Hz, minus 0-999 us (bench_lib.Dataset's rule)
                            g = WISDM_GAPS[ri][i0:i0 + n - 1] - rng.integers(0, 1000, n - 1)
                            off = offsets(n, hz, rng, np.maximum(g, 1))
                            off_ns = ns_android_us(off, base, rng_ns)
                        else:
                            off = offsets(n, hz, rng)
                            off_ns = ns_android_us(off, base, rng_ns)
                        cols = [np.ascontiguousarray(b[:, c]) for c in range(width)]
                        x, y, z = cols[:3]
                        burst_ns = 4
                        for nm, a in list(zip(names, cols)) + [("off", off), ("off_ns", off_ns)]:
                            sz = len(pco.simple_compress(np.ascontiguousarray(a), L.PCO_CFG)) + 4
                            arr[nm] += sz
                            if nm != "off":
                                burst_ns += sz
                        sizes_ns.append(burst_ns)
                        pz19 += len(zstd19.encode(off, x, y, z))
                        pz3 += len(zstd3.encode(off, x, y, z))
                        praw += len(raw.encode(off, x, y, z))
                        w = wire_burst(off, b[:, :3], base)
                        wn = wire_burst_ns(off_ns, b, base * 1000 + int(off_ns[0]), j + 1)
                        base += int(off[-1]) + int(1e6 / hz)
                        wire += len(w)
                        wire_ns += len(wn)
                        req.append(w)
                        req_ns.append(wn)
                        if len(req) == req_bursts or j == len(bursts) - 1:
                            deflated += deflate(b"".join(req))
                            deflated_ns += deflate(b"".join(req_ns))
                            req = []
                            req_ns = []
                    nb = len(bursts)
                    rec = {"profile": prof, "hz": hz, "n": n, "bursts": nb, "readings": total, "values": width,
                           "source": f"{TABLET}/{TABLET_SENSORS[prof]}.bin" if tablet else prof,
                           "pco_header": L.HDR.size,
                           "pco_bytes_per_burst": {a: arr[a] / nb for a in arr},
                           "zstd19_plain_bytes_per_burst": pz19 / nb, "zstd3_shuffle_bytes_per_burst": pz3 / nb,
                           "raw_bytes_per_burst": praw / nb,
                           "wire_bytes_per_burst": wire / nb, "wire_deflate_bytes_per_burst": deflated / nb,
                           "wire_ns_bytes_per_burst": wire_ns / nb, "wire_ns_deflate_bytes_per_burst": deflated_ns / nb,
                           "request_bursts": req_bursts}
                    fh.write(json.dumps(rec) + "\n")
                    fh.flush()
                    if tablet and spread_fh and n >= 150 and nb >= 20:
                        sz = np.array(sizes_ns, dtype=np.float64)
                        m = float(sz.mean())
                        spread_fh.write(json.dumps({"profile": prof, "hz": hz, "n": n, "bursts": nb, "bytes_per_burst": m,
                                                    "bytes_sd": float(sz.std()),
                                                    "bytes_q": [float(np.quantile(sz, u)) / m for u in SHAPE_LEVELS],
                                                    "source": "calib_payload.py, codec 1 with ns offsets (python pcodec)"}) + "\n")
                        spread_fh.flush()
                    vals_b = sum(arr[a] for a in names)
                    print(f"  {prof} {hz} Hz n={n}: pco us {(vals_b + arr['off']) / total + 4 / n:.3f} ns {(vals_b + arr['off_ns']) / total + 4 / n:.3f} B/rdg "
                          f"(values {vals_b / total:.2f} off {arr['off'] / total:.2f} off_ns {arr['off_ns'] / total:.2f}) "
                          f"zstd19 {pz19 / total:.2f} wire {wire / total:.2f} deflate {deflated / total:.2f} wire_ns {wire_ns / total:.2f} deflate_ns {deflated_ns / total:.2f}", flush=True)
                # stream-day pcodec (S6b) on long runs at this rate: one day of 8 h screen-on continuous is 1.44 M
                for day_n in [100_000, 400_000]:
                    if len(np.concatenate(dec)) < day_n:
                        continue
                    seq = np.concatenate(dec)[:day_n]
                    if tablet:
                        t = np.concatenate(dec_t)[:day_n]
                        off = (t // 1000 - t[0] // 1000).astype(np.int64)
                        off_ns = (t - (t[0] // 1000) * 1000).astype(np.int64)
                    else:
                        off = offsets(day_n, hz, rng)
                        off_ns = ns_android_us(off, 1_790_000_000_000_000, rng_ns)
                    vb = sum(len(pco.simple_compress(np.ascontiguousarray(seq[:, c].copy()), L.PCO_CFG)) + 4 for c in range(width))
                    ob = len(pco.simple_compress(off, L.PCO_CFG)) + 4
                    onb = len(pco.simple_compress(off_ns, L.PCO_CFG)) + 4
                    fh.write(json.dumps({"profile": prof, "hz": hz, "stream_day_readings": day_n, "values": width,
                                         "pco_day_bytes": vb + ob + L.HDR_DAY.size, "pco_day_bytes_ns": vb + onb + L.HDR_DAY.size}) + "\n")
                    print(f"  {prof} {hz} Hz stream-day {day_n}: us {(vb + ob) / day_n:.3f} ns {(vb + onb) / day_n:.3f} B/rdg", flush=True)


if __name__ == "__main__":
    main()


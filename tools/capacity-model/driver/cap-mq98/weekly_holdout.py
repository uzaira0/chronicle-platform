"""Freeze predictions and run the paired synthetic weekly WAL benchmark."""

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
BENCH = Path(os.environ.get("CAP_BENCH", PROJECT / "bench")).resolve()
IMAGE = "schema-bench-pg19:19.0.1-3"
PREFIX = "schema-bench-pg19-mq98-holdout-20261211"
PORT = 55433
DATA = PREFIX + "-data"
KEYRING = PREFIX + "-keys"
TIMING = "capacity-weekly-wal-holdout"
DESIGN = {
    "android_devices": 40, "streams_per_device": 6, "collection_days": 24,
    "bursts_per_stream_day": 29, "readings_per_burst": 1500, "start_utc": "2027-01-03T00:00:00Z",
    "fixture_seed": 20261212, "pool_seed": 20261213, "payload_seed": 20261214,
    "checkpoint_growth_bytes": 48 * 2**20, "piece_bursts": 100, "poll_pieces": [1, 4],
    "vacuum_threshold": 1000, "vacuum_insert_scale": 0.02, "close_lag_seconds": 11400,
}
METRICS = {
    "checkpoints": "wal.checkpoints_per_day", "wal_bytes": "wal.total",
    "record_bytes": "wal.records_total", "fpi_bytes": "wal.fpi_total",
    "vacuum_fpi_bytes": "internal.fpi.freeze", "pk_images": "internal.fpi.sensor_pk_images",
    "pk_bytes": "internal.fpi.sensor_pk", "retry_images": "internal.fpi.sensor_retry_images",
    "retry_bytes": "internal.fpi.sensor_retry", "heap_bytes": "internal.fpi.sensor_heap",
    "toast_bytes": "internal.fpi.sensor_toast",
}


def command(*args, capture=False):
    result = subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip() if capture else None


def save(path, data, *, new=False):
    with path.open("x" if new else "w") as stream:
        json.dump(data, stream, indent=2)
        stream.write("\n")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def source_digests():
    paths = [HERE / "cap_mq98_byrel.py", Path(__file__)]
    paths.extend(BENCH / name for name in ("bench_lib.py", "run_scale.py", "run_item14_cap.py"))
    return {path.name: digest(path) for path in paths}


def freeze(model, path):
    cfg = json.loads(command(model, "resolve", PROJECT / "studies/default.toml", capture=True))
    days = DESIGN["collection_days"]
    cfg["study"].update(android_devices=DESIGN["android_devices"], collection_days=days, screen_on_only=False,
                        start_utc=DESIGN["start_utc"], erasures_per_month=0.0)
    cfg["events"] = []
    cfg["upload"].update(android_interval_min=60.0)
    cfg["postgres"].update(max_wal_size_mb=4096)
    cfg["sensors"] = [
        dict(cfg["sensors"][0], name=f"motion_{i}", every_s=86400 / DESIGN["bursts_per_stream_day"],
             data_profile="hapt_acc" if i % 2 == 0 else "hapt_gyro")
        for i in range(DESIGN["streams_per_device"])
    ]
    rehearsal = path.with_name("estimate-input.json")
    save(rehearsal, cfg)
    raw = json.loads(command(model, "predict", rehearsal, capture=True))
    table = raw["disk.sensor.total"]["value"]
    cfg["postgres"]["checkpoint_timeout_s"] = 86400 * DESIGN["checkpoint_growth_bytes"] / (table / days)
    save(rehearsal, cfg)
    raw = json.loads(command(model, "predict", rehearsal, capture=True))
    predicted = {label: raw[key]["value"] for label, key in METRICS.items()}
    predicted["checkpoints"] *= days
    save(path, {
        "source_commit": command("git", "-C", PROJECT, "rev-parse", "HEAD", capture=True),
        "model_sha256": digest(model),
        "design": DESIGN,
        "bench_source_sha256": source_digests(),
        "config": cfg,
        "predictions_both_polls": predicted,
    }, new=True)


def boot(name, wal_encrypt):
    command("docker", "run", "--pull", "never", "--init", "-d", "--name", name,
            "--label", "chronicle.bench.task=mq98-holdout-20261211", "-p", f"127.0.0.1:{PORT}:5432",
            "--memory", "2g", "-e", "POSTGRES_USER=chronicle", "-e", "POSTGRES_DB=chronicle",
            "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "-e",
            "POSTGRES_INITDB_ARGS=--auth=trust --encoding=UTF8 --locale=C.UTF-8",
            "-v", f"{DATA}:/data/db", "-v", f"{KEYRING}:/var/lib/postgresql/tde-keyring",
            "-v", f"{BENCH / 'sql'}:/sql:ro", IMAGE, "postgres",
            "-c", "shared_preload_libraries=pg_tde,pg_stat_statements", "-c", "shared_buffers=512MB",
            "-c", "max_wal_size=4GB", "-c", "min_wal_size=512MB", "-c", "wal_keep_size=8GB",
            "-c", "checkpoint_timeout=1h", "-c", "wal_compression=zstd", "-c", "autovacuum=off",
            "-c", f"pg_tde.wal_encrypt={'on' if wal_encrypt else 'off'}", capture=True)


def sql(name, db, *args):
    command("docker", "exec", name, "psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-U", "chronicle", "-d", db, *args)


def dispose(name):
    if command("docker", "ps", "-a", "--filter", f"name=^/{name}$", "-q", capture=True):
        command("docker", "stop", name, capture=True)
        command("docker", "container", "rm", "-v", name, capture=True)


def execute(plan, output):
    if output.exists():
        raise FileExistsError(output)
    evidence = json.loads(plan.read_text())
    if evidence["design"] != DESIGN:
        raise ValueError("The current capture design differs from the frozen plan")
    if evidence["bench_source_sha256"] != source_digests():
        raise ValueError("A capture dependency changed after freezing")
    os.environ.update(BENCH_PG_PASSWORD="")
    module = importlib.util.spec_from_file_location("mq98", HERE / "cap_mq98_byrel.py")
    runner = importlib.util.module_from_spec(module)
    module.loader.exec_module(runner)
    os.environ["BENCH_PG_PORT"] = str(PORT)
    runner.BYREL, runner.SERVICE = True, True
    runner.CKPT_BYTES, runner.SERVICE_PIECE = DESIGN["checkpoint_growth_bytes"], DESIGN["piece_bursts"]
    original_period = runner.S.period_start

    def sunday_period(us, kind):
        if kind != "week":
            return original_period(us, kind)
        date = runner.L.us_to_dt(int(us)).date()
        return date - timedelta(days=(date.weekday() + 1) % 7)

    runner.S.period_start = sunday_period
    stamps = {}
    start = time.monotonic()
    pool = runner.S.Pool(DESIGN["readings_per_burst"], 1, seed=DESIGN["pool_seed"])
    fx = runner.S.Fixture(pool, devices=DESIGN["android_devices"], sensors=DESIGN["streams_per_device"],
                          days=DESIGN["collection_days"], per_day=DESIGN["bursts_per_stream_day"], stagger_days=0,
                          seed=DESIGN["fixture_seed"], t0=runner.L.dt_to_us(datetime.fromisoformat(DESIGN["start_utc"])))
    rng = runner.np.random.default_rng(DESIGN["payload_seed"])
    fx.pidx = rng.integers(0, pool.n, fx.n, dtype=runner.np.int32)
    seq = runner.M2.seq_of(fx)
    stamps["prepare_fixture_s"] = time.monotonic() - start

    def ready():
        until = time.monotonic() + 60
        while time.monotonic() < until:
            try:
                with runner.L.connect() as conn:
                    return conn.execute("SELECT current_setting('pg_tde.wal_encrypt')").fetchone()[0]
            except runner.L.psycopg.OperationalError:
                time.sleep(1)
        raise RuntimeError("Local synthetic PostgreSQL startup timed out")

    # Refuse preexisting named resources, so cleanup only acts on resources from this run.
    init, active = PREFIX + "-init", PREFIX + "-capture"
    for name in (init, active):
        if command("docker", "ps", "-a", "--filter", f"name=^/{name}$", "-q", capture=True):
            raise RuntimeError(f"{name} already exists")
    for name in (DATA, KEYRING):
        if command("docker", "volume", "ls", "--filter", f"name=^{name}$", "-q", capture=True):
            raise RuntimeError(f"{name} already exists")
    command("timeout", "120", "python3", "-I", BENCH / "bench_lock.py", "acquire", TIMING, "2")
    running = None
    volumes = []
    try:
        start = time.monotonic()
        for name in (DATA, KEYRING):
            command("docker", "volume", "create", name, capture=True)
            volumes.append(name)
        running = init
        boot(init, False)
        command("docker", "exec", "-u", "0", init, "chown", "26:26", "/var/lib/postgresql/tde-keyring")
        if ready() != "off":
            raise RuntimeError("Unexpected WAL encryption state during key initialization")
        sql(init, "chronicle", "-c", "CREATE EXTENSION IF NOT EXISTS pg_tde",
            "-c", "SELECT pg_tde_add_global_key_provider_file('holdout_global','/var/lib/postgresql/tde-keyring/holdout-global.per')",
            "-c", "SELECT pg_tde_create_key_using_global_key_provider('holdout_server','holdout_global')",
            "-c", "SELECT pg_tde_set_server_key_using_global_key_provider('holdout_server','holdout_global')")
        dispose(init)
        running = None
        running = active
        boot(active, True)
        if ready() != "on":
            raise RuntimeError("The capture requires encrypted WAL")
        stamps["initialize_lab_s"] = time.monotonic() - start
        output.mkdir()
        for cadence in DESIGN["poll_pieces"]:
            if shutil.disk_usage(output).free < 40 * 2**30:
                raise RuntimeError("Insufficient disk space for the holdout")
            start = time.monotonic()
            db = f"weekly_holdout_{cadence}"
            sql(active, "chronicle", "-c", f"CREATE DATABASE {db}")
            sql(active, db, "-v", f"keyname={db}", "-f", "/sql/tde-init.sql",
                "-c", "CREATE EXTENSION pg_visibility", "-c", "CREATE EXTENSION pg_walinspect")
            with runner.L.connect(db) as conn:
                result = runner.run(conn, fx, seq, str(cadence), 0, vacuum_every=cadence,
                                    close_open_at_end=False, capture_catalog=True)
            result["bursts"] = fx.n
            result["elapsed_s"] = time.monotonic() - start
            save(output / f"poll-{cadence}.json", result, new=True)
    finally:
        start = time.monotonic()
        try:
            if running is not None:
                dispose(running)
            if volumes:
                command("docker", "volume", "rm", *volumes, capture=True)
        finally:
            command("python3", "-I", BENCH / "bench_lock.py", "release", TIMING)
        stamps["cleanup_s"] = time.monotonic() - start
    save(output / "stages.json", stamps, new=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="mode", required=True)
    pre = sub.add_parser("freeze")
    pre.add_argument("model", type=Path)
    pre.add_argument("plan", type=Path)
    run = sub.add_parser("capture")
    run.add_argument("plan", type=Path)
    run.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.mode == "freeze":
        freeze(args.model, args.plan)
    else:
        execute(args.plan, args.output)

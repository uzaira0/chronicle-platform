#!/usr/bin/env python3
"""Offline release-input check. Run with JDK 25 on PATH and an installDist directory.

python3 tests/security/storage-runtime-readiness.py chronicle-server/build/install/chronicle-server

A pass covers packaged
MVC routes, SQL bytes and deployment inputs only. It cannot certify a running stack.
"""
from pathlib import Path
import argparse
import subprocess
import sys

import yaml

ROOT = Path(__file__).resolve().parents[2]
SELFHOST = ROOT / "selfhost"
sys.path.insert(0, str(SELFHOST))
from chronicle_ops.images import SOURCE_IMAGES
from chronicle_ops.migrations import POSTGRES_MAJOR, require_immutable_migrations


def deployment_gaps():
    images = {image.component: image for image in SOURCE_IMAGES}
    services = yaml.safe_load((SELFHOST / "docker-compose.yml").read_text())["services"]
    backup = images["backup"]
    services.update(yaml.safe_load((SELFHOST / backup.overlay).read_text())["services"])
    for service, component in (("postgres", "postgres"), ("db-init", "postgres"),
                               ("db-backup", "backup"), ("migrate", "backend"), ("backend", "backend")):
        image = images[component]
        if not services[service]["image"].startswith("${" + image.variable + ":?"):
            yield f"{service} does not require the release {image.variable}"
    for component in ("postgres", "backup"):
        dockerfile = SELFHOST / images[component].dockerfile
        major = POSTGRES_MAJOR.search(dockerfile.read_text())
        if not major or major[1] != "19":
            yield f"{component} selects {dockerfile.name} (PostgreSQL {major[1] if major else 'unknown'}), expected 19"
    for service, dependency in (("migrate", "db-init"), ("backend", "migrate")):
        deps = services[service].get("depends_on", {})
        if deps.get(dependency, {}).get("condition") != "service_completed_successfully":
            yield f"{service} can start before {dependency} succeeds"
    launch = ["/bin/sh", "/server/backend-entrypoint.sh"]
    if services["migrate"].get("entrypoint") != launch + ["--migrate"] or services["backend"].get("entrypoint") != launch:
        yield "Recheck the selected migration and backend commands"
    settings = services["postgres"]["command"]
    for setting in ("wal_compression=zstd", "pg_tde.cipher=aes_256", "shared_preload_libraries=pg_tde,pg_stat_statements"):
        if setting not in settings:
            yield f"PostgreSQL command lacks {setting}"
    versions = require_immutable_migrations(ROOT)
    storage = ROOT / "chronicle-server/src/main/resources/db/storage"
    collisions = versions.keys() & {path.name for path in storage.glob("V*__*.sql")}
    if collisions:
        yield f"Isolated storage scripts also appear in Flyway: {sorted(collisions)}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("distribution", type=Path, help="installed backend directory containing lib/")
    args = parser.parse_args()
    gaps = list(deployment_gaps())
    for message in gaps:
        print("HOLD:", message, flush=True)
    lib = args.distribution.resolve() / "lib"
    jars = list(lib.glob("chronicle-server-*.jar"))
    if len(jars) != 1:
        parser.error("expected exactly one installed server JAR")
    result = subprocess.run(["java", "-Dlog4j2.configurationFile=chronicle-api/src/test/resources/log4j2.properties",
                             "-cp", str(lib / "*"), "tests/security/StorageRuntimeRoutes.java"],
                            cwd=ROOT, timeout=90)
    return result.returncode or int(bool(gaps))


if __name__ == "__main__":
    raise SystemExit(main())

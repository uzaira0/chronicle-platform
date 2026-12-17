"""Check the actual PG19 function bodies against the restore policy before backup drills."""
import io
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "selfhost"))
from chronicle_ops.dump import DUMP_EXCLUDE_OPTIONS, safe_dump

container, owner, database = sys.argv[1:]
schema = subprocess.run(["docker", "exec", container, "pg_dump", "--schema-only", "--no-owner",
                         *DUMP_EXCLUDE_OPTIONS, "-U", owner, "-d", database],
                        stdout=subprocess.PIPE, check=True, timeout=60).stdout
if not safe_dump(io.BytesIO(schema)):
    raise SystemExit("Fresh PG19 schema fails the SQL restore check")
print("PASS fresh PG19 schema accepted by the SQL restore check")

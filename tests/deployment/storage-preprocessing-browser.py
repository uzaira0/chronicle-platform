"""Process the synthetic migration fixtures in a local build of the Android research app."""
import csv
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from zipfile import ZipFile


def read_result(archive, columns):
    with ZipFile(archive) as bundle:
        name, = [member for member in bundle.namelist() if member.endswith(".csv")]
        reader = csv.DictReader(io.StringIO(bundle.read(name).decode("utf-8-sig")))
        rows = list(reader)
        assert len(reader.fieldnames) == len(set(reader.fieldnames)) == columns
        for row in rows:
            del row["datetime_of_preprocessing"]
        return reader.fieldnames, rows, json.loads(bundle.read("Cleaning Summary.json"))


def main(dist, pairs):
    assert (dist / "index.html").is_file()
    separated = pairs.name == "layouts"
    files = {"AndroidUsageEvents.csv": 3 if separated else 2, "AndroidUsageEvents.session.csv": 4}
    handler = partial(SimpleHTTPRequestHandler, directory=str(dist))
    with TemporaryDirectory() as out, ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            subprocess.run(["node", Path(__file__).with_suffix(".mjs"), f"http://127.0.0.1:{server.server_port}/",
                            pairs, out, *files], check=True, timeout=600)
        finally:
            server.shutdown()
        files["survey-AndroidUsageEvents.session.csv"] = 4
        for file, count in files.items():
            outputs = [("app", 69, count, 60)] if ".session." in file else [("app", 69, count, None)]
            if ".session." in file:
                outputs.append(("screen", 32, 1, 62))
            for kind, columns, rows, duration in outputs:
                old, new = (read_result(Path(out) / f"{side}-{kind}-{file}.zip", columns) for side in ("v17", "pg19"))
                if separated and file == "AndroidUsageEvents.csv":
                    # Original Chronicle renders the out-of-range interaction by its numeric code.
                    legacy, = (row for row in old[1] if row["interaction_type"] == "Legacy label")
                    legacy["interaction_type"] = "Unknown importance: 987"
                if separated and file == "AndroidUsageEvents.session.csv":
                    assert all(row["username"] == "Someone Else" for row in old[1])
                assert old == new, (file, kind)
                assert len(old[1]) == rows, (file, kind)
                if file.startswith("survey-") and kind == "app":
                    assert sum(row["username"] == "fixture (From Survey)" for row in old[1]) == 1, "missing survey attribution"
                if duration is not None:
                    assert any(float(row["duration_seconds"] or 0) == duration for row in old[1])
                print(file, kind, rows, "rows matched with identical headers and cleaning summaries")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run with Python assertions enabled")
    main(*map(Path, sys.argv[1:]))

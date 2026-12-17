"""Replay synthetic, exported CSVs through the legacy Python app in isolation."""
import csv
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

if not __debug__:
    raise SystemExit("Run with Python assertions enabled")

app, pairs = map(Path, sys.argv[1:])
os.environ["MPLBACKEND"] = "Agg"
sys.path.insert(0, str(app.resolve()))
from models.preprocessing_options import ChronicleAndroidRawDataPreprocessingOptions as Options
from preprocessors.main_preprocessor import ChronicleAndroidRawDataPreprocessor as App


def process(source, correct):
    with TemporaryDirectory() as tmp:
        raw = Path(tmp) / "input" / "Raw fixture.csv"
        raw.parent.mkdir()
        shutil.copyfile(source, raw)
        options = Options(study_name="Synthetic", raw_data_folder=raw.parent,
                          use_app_codebook=False, use_filter_file=False,
                          selected_timezone="Etc/UTC", correct_duplicate_event_timestamps=correct)
        try:
            folder, ok, _ = App(options).preprocess_Chronicle_Android_raw_data_file(raw)
        except ValueError as exc:
            if str(exc) != "'Legacy label' is not a valid InteractionType":
                raise
            return "rejected legacy label"
        assert ok
        output, = Path(folder).glob("*.csv")
        with output.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            rows = list(reader)
        for row in rows:
            row.pop("datetime_of_preprocessing", None)
        return reader.fieldnames, rows


for name in ("AndroidUsageEvents.session.csv", "AndroidUsageEvents.csv"):
    for correct in (False, True):
        before, after = (process(pairs / side / name, correct) for side in ("v17", "pg19"))
        assert before == after, (name, correct)
        if name == "AndroidUsageEvents.csv" and correct:
            assert before == "rejected legacy label"
            print(name, "both versions rejected the legacy label with correction enabled")
            continue
        columns, rows = before
        assert rows and "datetime_of_preprocessing" in columns
        if name == "AndroidUsageEvents.session.csv":
            assert any(float(row["duration_seconds"] or 0) == 60 for row in rows)
        else:
            assert any(row["application_label"] == "  Exact.Ö  " for row in rows)
        print(name, "correction", correct, "matched", len(rows), "rows", len(columns), "columns")

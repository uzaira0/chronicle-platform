"""Consume a synthetic Android replay export through the downloader and native preprocessing runtime."""

from __future__ import annotations

import argparse
import asyncio
import csv
import importlib.util
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

FIXTURES = Path(__file__).resolve().parent


def read_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as csv_file:
        return list(csv.DictReader(csv_file))


def instant(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def session_instant(value: str, zone: ZoneInfo) -> datetime:
    """An app session time as the reader prints it: `MM-DD-YYYY HH:MM:SS`, the captured fraction when there is one,
    and the offset only inside the hour a clock change repeats."""
    match = re.fullmatch(r"(\d{2})-(\d{2})-(\d{4}) (\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?)([+-]\d{2}:\d{2})?", value)
    if match is None:
        raise SystemExit(f"Unrecognised reader session time {value!r}")
    month, day, year, clock, offset = match.groups()
    local = datetime.fromisoformat(f"{year}-{month}-{day}T{clock}{offset or ''}")
    return (local if offset else local.replace(tzinfo=zone)).astimezone(timezone.utc)


def check_combined_usage(rows: list[dict[str, str]]) -> None:
    contract = FIXTURES.parents[1] / "generated/domain-contracts/chronicle-domain-contracts.json"
    exports = json.loads(contract.read_bytes())["contracts"]["researchExports"]
    fields = [field["name"] for field in exports["AndroidCombinedUsage"]["fields"]]
    if not rows:
        raise SystemExit("The combined Android usage download contains no events")
    if list(rows[0]) != fields:
        raise SystemExit("The downloader must return the combined Android usage columns in contract order")
    # Neither pilot uploads In-App Sections or Shared Device Use rows. Never infer either from App Usage.
    if any(row["username"] or row["activity_class"] for row in rows):
        raise SystemExit("Unexpected device-user or in-app section in a usage-only replay")


def check_raw_order(rows: list[dict[str, str]], event_ids: list[str], one_phone: bool) -> None:
    """The download in the export's own order (capture instant, then device, then receipt); for one phone, exactly the
    order of the event IDs the test gives, which is capture order."""
    ids = [row["client_event_id"] for row in rows]
    order = [(instant(row["event_timestamp"]), row["random_device_id"], row["client_event_id"]) for row in rows]
    if order != sorted(order):
        raise SystemExit(f"Downloaded CSV rows are not in capture order: {ids!r}")
    if one_phone and ids != event_ids:
        raise SystemExit(f"Downloaded CSV rows differ from the capture order {event_ids!r}: {ids!r}")


def matches_device_blocks(actual: list[dict[str, str]], expected: list[dict[str, str]]) -> bool:
    """Rows of a download spanning several phones carry the phone each came from (`random_device_id`, read from the
    reader's row lineage for the actual rows, from the enrollment for the expected ones). The reader writes each phone's
    rows together, in its own order, with the blocks in device-id order; the server derives those ids from the run's own
    study id, so only the order of whole blocks may differ between runs, never the order within one, and no row may
    sit in another phone's block."""
    blocks: dict[str, list[dict[str, str]]] = {}
    for row in expected:
        blocks.setdefault(row.get("random_device_id", ""), []).append(row)
    return any(actual == [row for block in order for row in block] for order in itertools.permutations(blocks.values()))


def lineage_devices(output: Path, export_rows: list[dict[str, str]], app_rows: int) -> list[str]:
    """The phone of each app output row, from the reader's row lineage: the data rows of the download it was built
    from. A row whose sources span two phones has no single phone, which the reader must never produce."""
    import pyarrow.ipc

    lineage_file, = output.glob("*-row-lineage-arrow")
    with pyarrow.ipc.open_file(lineage_file) as reader:
        lineage = reader.read_all().to_pylist()
    devices: list[set[str]] = [set() for _ in range(app_rows)]
    for entry in lineage:
        if entry["output_kind"] == "app-csv" and entry["relationship_kind"] == "direct-source-range":
            first, last = entry["source_data_row_first"], entry["source_data_row_last"]
            devices[entry["output_row_index"]].update(export_rows[number - 1]["random_device_id"]
                                                      for number in range(first, last + 1))
    for index, found in enumerate(devices):
        if len(found) != 1:
            raise SystemExit(f"Preprocessed Android replay app row {index} comes from devices {sorted(found)!r}")
    return [found.pop() for found in devices]


def check_occurrences(rows: list[dict[str, str]], occurrences: list[list[str]]) -> None:
    """Each row's (device, receipt, flag, instant) against the server's actual enrollments, so a row exported
    under the other phone's device fails even when the counts agree."""
    actual = sorted((row["random_device_id"], row["client_event_id"], row["uncertain_reread"],
                     instant(row["event_timestamp"])) for row in rows)
    expected = sorted((device, receipt, flag, instant(at)) for device, receipt, flag, at in occurrences)
    if not expected or actual != expected:
        raise SystemExit(f"Downloaded CSV occurrences differ from the enrolled devices' captures:\n"
                         f"  downloaded {actual!r}\n  expected   {expected!r}")


def check_preprocessed(export: Path, study: str, participant: str, event_count: int, fixture: str,
                       device_blocks: dict[str, str] | None = None) -> None:
    output = export.parent / "preprocessed"
    command = [os.environ["CHRONICLE_ANDROID_REPLAY_RUNTIME"], "--raw", str(export),
               "--options", str(FIXTURES / "android-replay-options.json"),
               "--export-artifacts-dir", str(output)]
    if cap := shutil.which("cap"):
        command.insert(0, cap)
    result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise SystemExit(f"Android preprocessing exited {result.returncode}\n{result.stderr.strip()}")

    receipt, = output.glob("*-b05-schoedel-validation-receipt-json")
    decoded = json.loads(receipt.read_text(encoding="utf-8"))["decodedInputRowCount"]
    if decoded != event_count:
        raise SystemExit(f"Android preprocessor decoded {decoded} rows, expected {event_count}")

    app_csv, = (path for path in output.iterdir() if path.name.partition("-")[2] == "app-csv")
    # A fixture spanning several phones names each row's enrollment in `device_block`; the test maps each enrollment
    # to the device id the server derived for it.
    expected = []
    for row in read_rows(FIXTURES / f"android-replay-expected-{fixture}.csv"):
        block = row.pop("device_block", None)
        if block is not None:
            if not device_blocks or block not in device_blocks:
                raise SystemExit(f"No --device-block given for the fixture's enrollment {block!r}")
            row["random_device_id"] = device_blocks[block]
        expected.append(row | {"study_id": study, "participant_id": participant})
    app_rows = read_rows(app_csv)
    actual = [{column: row[column] for column in expected[0] if column in row} for row in app_rows]
    if "random_device_id" in expected[0]:
        for row, device in zip(actual, lineage_devices(output, read_rows(export), len(app_rows)), strict=True):
            row["random_device_id"] = device
    if not matches_device_blocks(actual, expected):
        raise SystemExit(f"Preprocessed Android replay app rows differ from the fixture: {actual!r}")
    # Every time the reader prints is a time the phone captured: event, start and stop.
    captured = {instant(row["event_timestamp"]) for row in read_rows(export)}
    for row in app_rows:
        zone = ZoneInfo(row["timezone"])
        printed = [instant(row["event_timestamp"])] + [
            session_instant(row[column], zone) for column in ("start_timestamp", "stop_timestamp") if row[column]]
        if not set(printed) <= captured:
            raise SystemExit(f"Preprocessed Android replay printed a time the phone did not capture: {row!r}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url")
    parser.add_argument("study")
    parser.add_argument("participant")
    parser.add_argument("start", type=datetime.fromisoformat)
    parser.add_argument("end", type=datetime.fromisoformat)
    parser.add_argument("output", type=Path)
    parser.add_argument("event_ids", nargs="+")
    parser.add_argument("--usage-identity", action="store_true")
    parser.add_argument("--device-block", action="append", nargs=2, default=[], metavar=("ENROLLMENT", "DEVICE"),
                        help="the random_device_id the server derived for one enrollment the fixture names")
    parser.add_argument("--occurrence", action="append", nargs=4, default=[],
                        metavar=("DEVICE", "RECEIPT", "UNCERTAIN_REREAD", "INSTANT"),
                        help="one stored occurrence the download must contain, as the server enrolled and captured it")
    args = parser.parse_args()

    name = "chronicle_bulk_data_downloader"
    archive = Path(os.environ["CHRONICLE_ANDROID_REPLAY_DOWNLOADER_SOURCE"])
    spec = importlib.util.spec_from_file_location(name, archive / name / "__init__.py")
    if spec is None or spec.loader is None:
        raise SystemExit(f"Could not load the pinned downloader from {archive}")
    package = importlib.util.module_from_spec(spec)
    sys.modules[name] = package
    spec.loader.exec_module(package)
    core = package.core

    downloader = core.ChronicleDownloader(core.DownloadConfig(
        auth=core.AuthConfig(os.environ.pop("CHRONICLE_ANDROID_REPLAY_TOKEN"), args.study, args.base_url, "selfhost"),
        download_folder=args.output,
        data_types=core.DataTypeConfig(download_preprocessed=False, download_survey=False),
        filter_config=core.FilterConfig([args.participant], inclusive=True),
        date_range=core.DateRangeConfig(args.start, args.end),
    ))
    asyncio.run(downloader.download_all())
    export, = args.output.glob("*.csv")
    rows = read_rows(export)
    check_combined_usage(rows)
    if sorted(row["client_event_id"] for row in rows) != sorted(args.event_ids):
        raise SystemExit("Downloaded CSV event IDs differ from the Android replay fixture")
    check_raw_order(rows, args.event_ids, one_phone=not args.usage_identity)
    if {(row["study_id"], row["participant_id"]) for row in rows} != {(args.study, args.participant)}:
        raise SystemExit("Downloaded CSV study or participant differs from the Android replay request")

    if args.usage_identity:
        # Equal receipts exist on both enrolled devices; only random_device_id keeps them apart,
        # and the reader needs uncertain_reread to tell a genuine repeat from a possible reread.
        check_occurrences(rows, args.occurrence)
    fixture = "usage-identity" if args.usage_identity else "app"
    check_preprocessed(export, args.study, args.participant, len(args.event_ids), fixture, dict(args.device_block))


if __name__ == "__main__":
    main()

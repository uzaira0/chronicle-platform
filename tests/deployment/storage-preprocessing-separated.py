"""Compare downloads to the pinned PG19 reference before exercising both app versions."""
import csv
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sys

if not __debug__:
    raise SystemExit("Run with Python assertions enabled")

published, pairs = map(Path, sys.argv[1:])
reference = pairs / "research/reference"
fresh = pairs / "research/pg19"


def check_manifest(folder, expected):
    manifest = sha256()
    for path in sorted(folder.iterdir()):
        assert path.is_file() and not path.is_symlink(), path
        manifest.update(f"{sha256(path.read_bytes()).hexdigest()}  {path.name}\n".encode())
    assert manifest.hexdigest() == expected, (folder, manifest.hexdigest())


def read(folder, name, suffix):
    path = folder / (name + suffix)
    if not suffix.endswith(".csv"):
        return json.loads(path.read_bytes())
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


renamed = {
    "AndroidUsageEvents": "AndroidAppUsage",
    "AndroidDeviceSettings": "AndroidSettingsHistory",
    "AndroidConnectivity": "AndroidConnectionStatus",
    "AndroidUploadDiagnostics": "AndroidChronicleDiagnostics",
    "IosUserIdentification": "IosSharedDeviceUse",
}
added = {"AndroidInAppSections", "AndroidNotifications", "AndroidSharedDeviceUse",
         "AndroidSystemEvents", "IosChronicleDiagnostics"}
changed = set(renamed) | {"AndroidBattery", "AndroidSensorAvailability", "IosScreenTime"}
layouts = ("AndroidCombinedUsage", "AndroidOriginalChronicleUsage")
suffixes = (".csv", ".json", ".v2.json")
phone = "00000000-0000-4000-8000-000000000002"


def check_fields(suffix):
    # Existing values stay identical through every rename, including typed nulls.
    empty = None if suffix == ".v2.json" else ""
    rows = {name: read(reference, name, suffix) for name in changed}
    for row in rows["AndroidUsageEvents"]:
        assert row.pop("username") in ("guest", "")
        assert row.pop("activity_class") in (None, "")
        row.update(service_class="" if suffix == ".csv" else None, standby_bucket="" if suffix == ".csv" else None)
    rows["AndroidBattery"][0]["trigger"] = "SAMPLE"
    rows["AndroidConnectivity"][0].update(random_device_id=phone, airplane_mode=empty)
    rows["IosUserIdentification"][0]["answer"] = "Study Participant"
    rows["IosScreenTime"][0].update(dict.fromkeys(
        "selected_app_count selected_category_count selected_web_domain_count selection_changed_at".split(), empty))
    rows["AndroidUploadDiagnostics"][0].update(dict.fromkeys(
        ("exit_reason app_version_before app_version_after read_window_start read_window_end rows_returned "
         "standby_bucket background_restricted prompt_id prompt_outcome").split(), empty))
    settings = rows["AndroidDeviceSettings"][0]
    settings.update(random_device_id=phone, trigger="SNAPSHOT")
    settings.update(dict.fromkeys(
        ("configuration_changes screen_timeout_millis stay_awake_while_charging auto_time auto_time_zone "
         "screen_lock_set chronicle_battery_optimized data_saver_enabled home_screen_app").split(), empty))
    for field in "screen_width_pixels screen_height_pixels screen_density_dpi display_rotation screen_xdpi screen_ydpi".split():
        settings[field] = rows["AndroidSensorAvailability"][0].pop(field)
    for name, expected in rows.items():
        actual = read(fresh, renamed.get(name, name), suffix)
        assert actual == expected, name + suffix


def check_usage(suffix):
    expected = read(reference, "AndroidUsageEvents", suffix)
    for row in expected:
        # The session is inside the answer's half-open interval. The earlier tied rows are outside it.
        row["username"] = "Someone Else" if suffix == ".session.csv" else ""
    assert read(fresh, layouts[0], suffix) == expected
    for row in expected:
        if row["event_type"] == "987":
            row["interaction_type"] = "Unknown importance: 987"
        if row["event_type"] == "16":
            row["interaction_type"] = "Screen Non-interactive"
    assert read(fresh, layouts[1], suffix) == expected


def make_pair(name, before, after):
    folder = pairs / name
    folder.mkdir()
    (folder / "v17").symlink_to(before)
    (folder / "pg19").symlink_to(after)
    (folder / "undated-survey.csv").symlink_to(pairs / "undated-survey.csv")


check_manifest(reference, "891ee2708da0bdcac7b154383719310427e8a4bd78db36c9ee1a7d13cdafa98d")
for suffix, count in ((".csv", 29), (".json", 49), (".yaml", 1)):
    paths = list(published.glob("*" + suffix))
    assert len(paths) == count and {p.name for p in paths} == {p.name for p in reference.glob("*" + suffix)}
for name in ("IosScreenTime.csv", "IosScreenTime.json"):
    assert (reference / name).read_bytes() == (published / name).read_bytes()
screen, = read(fresh, "IosScreenTime", ".v2.json")
assert (screen["timezone"], screen["timezone_provenance"]) == ("Etc/UTC", "reported_at_read")

expected_files = {name + suffix for name in added for suffix in suffixes}
for path in reference.iterdir():
    if path.name == "AndroidUsageEvents.session.csv":
        continue
    stem, suffix = path.name.split(".", 1)
    expected_files.add(renamed.get(stem, stem) + "." + suffix)
    if stem not in changed:
        assert (fresh / path.name).read_bytes() == path.read_bytes(), path.name
for suffix in suffixes:
    check_fields(suffix)
for suffix in (".csv", ".session.csv"):
    for layout in layouts:
        filename = layout + suffix
        expected_files.add(filename)
        source = pairs / "pg19" / filename
        assert source.is_file() and not source.is_symlink() and not (fresh / filename).exists()
        shutil.copyfile(source, fresh / filename)
    check_usage(suffix)
expected_files.add("AndroidCombinedUsage.separated.csv")
assert len(expected_files) == 98 and expected_files == {p.name for p in fresh.iterdir()}
check_manifest(fresh, "cc87132bfcb8bf679a0a6b9c01480ec62d50c4397e3e89eb88fe4dff332a2075")
print("Verified 79 reference files and 98 fresh separated downloads")

# Historical controls retain the old app, input hashes and artifact expectations. The candidate
# runs below use links to actual, independently generated downloads with no rewrites.
make_pair("historical", published, reference)
for name in layouts:
    folder = pairs / name
    folder.mkdir()
    for suffix in (".csv", ".session.csv"):
        (folder / ("AndroidUsageEvents" + suffix)).symlink_to(fresh / (name + suffix))
    (folder / "AppUsageSurvey.csv").symlink_to(fresh / "AppUsageSurvey.csv")
make_pair("layouts", pairs / layouts[0], pairs / layouts[1])

# Legacy Python still sees the original identifiers and reread flags on the published side.
prior = pairs / "before-sharing"
prior.mkdir()
for path in published.glob("AndroidUsageEvents*.csv"):
    answer = b"Someone Else" if ".session." in path.name else b""
    (prior / path.name).write_bytes(path.read_bytes().replace(b",guest,", b"," + answer + b","))
make_pair("legacy", prior, pairs / layouts[0])

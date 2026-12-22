"""Replay every request an Android build sends through the routes and strict decoders of chosen servers.

The phone half (ServerWireFixtureTest in the Android repository) writes each request with its body, and the
settings and status replies the app reads. The server half (AndroidWireContract.java) runs on each
chosen server's own classpath. A published server is found in the GitHub release catalog and built from the
private platform revision its signed inventory records.

Internal uploads replay against the signed bundle's pinned candidate server. Study promotion replays against
every published release from the build's floor up to the newest. The server release gate checks each recorded
Play build against the candidate server. None of these gates permits the legacy usage-only fallback.
"""

import argparse
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEST_DIR = Path(__file__).resolve().parent
# The usage replay owns the source checkout and the checks of a bundle's pins against the Git objects.
USAGE = runpy.run_path(str(TEST_DIR / "android-usage-wire-contract.py"))
git, github_json, checkout, client_source = (USAGE[name] for name in ("git", "github_json", "checkout", "client_source"))
SERVER_MODULES, ANDROID_MODULES, GRADLE_OPTIONS = (USAGE[name] for name in ("SERVER_MODULES", "ANDROID_MODULES", "GRADLE_OPTIONS"))
from chronicle_ops.update import RELEASES_REPOSITORY, offered, version_key

# The oldest server release the Android build works with; the app compiles the same file in.
FLOOR_FILE = "app/min-server-release.txt"
FIXTURE_TEST = "app/src/testGoogleServices/java/com/openlattice/chronicle/services/upload/ServerWireFixtureTest.kt"
# Verified in the signed AndroidManifest of 6f44bdf8:chronicle-104.apk, including all client gitlinks.
# This build predates the full fixture and the app-build and minimum-release headers.
PLAY_104_PLATFORM = "5220f458d120902cb606b154b4fd29998dd68658"
PLAY_104_ANDROID = "9f500a4e5616022f6a74fdce2f02797594b8fe9d"
WRITE_REQUESTS = "*ServerWireFixtureTest.everyRequestTheOpenBuildSendsIsWrittenForTheServerReplay"
READ_REPLIES = "*ServerWireFixtureTest.everyReplyTheServersSendIsReadByTheApp"
# What a build from before ServerWireFixtureTest can write: its usage body, to the route it posts usage to.
LEGACY_USAGE_TEST = "*PilotUploadFixtureTest.usageRowsCarryLabelsActivityClassZoneAndTheirIds"
LEGACY_USAGE_REQUEST = {
    "name": "usage", "method": "POST",
    "path": "/chronicle/v4/study/11111111-1111-1111-1111-111111111111/participant/pilot-p-07/android",
    "headers": {"Content-Type": "application/json; charset=utf-8"}, "body": "android.json", "reply": "",
}


def published_releases():
    """Every published stable release, oldest first, by the updater's own eligibility rule and order."""
    pages = github_json("api", "--paginate", "--slurp", f"repos/{RELEASES_REPOSITORY}/releases")
    releases = [release for page in pages for release in page if offered(release)]
    return sorted((release["tag_name"] for release in releases), key=version_key)


def published_revision(tag):
    version = tag.removeprefix("v")
    # The public git tag describes the source mirror. The published SBOM inventory gives the
    # private platform revision used to build the server and its exact module gitlinks.
    manifest = github_json("release", "download", tag, "--repo", RELEASES_REPOSITORY,
                           "--pattern", f"chronicle-image-sboms-{version}.json", "--output", "-")
    revision = manifest.get("sourceRevision", "")
    if manifest.get("release") != version or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError(f"Invalid source revision for published server {tag}")
    return revision


def releases_from_floor(floor, published):
    """The published releases a build with this floor must work with: the floor itself up to the newest.

    The floor has to be one of them. A build whose floor is not published has no server a study can run."""
    try:
        floor_key = version_key(floor)
    except ValueError as error:
        raise ValueError(f"{FLOOR_FILE} does not name a server release: {floor!r}") from error
    if not any(version_key(tag) == floor_key for tag in published):
        newest = published[-1] if published else "none"
        raise ValueError(
            f"The Android build needs server release {floor} or newer, and {floor} is not published "
            f"(newest published: {newest}). Publish it first, or set {FLOOR_FILE} to the oldest published "
            "release whose replay passes.")
    return [tag for tag in published if version_key(tag) >= floor_key]


def android_test(client, name, environment):
    models = client / "chronicle-models"
    subprocess.run(["./gradlew", *GRADLE_OPTIONS, f"-PchronicleModelsDir={models}", ":app:testOpenDebugUnitTest",
                    "--rerun", "--tests", name], cwd=client / "chronicle", check=True,
                   env={**os.environ, "CHRONICLE_MODELS_DIR": str(models), **environment})


def install_play_104_fixture(client, platform, android):
    """Add one test to the archived client. Never replace production code or synthesize missing HTTP headers."""
    if (platform, android) != (PLAY_104_PLATFORM, PLAY_104_ANDROID):
        raise ValueError("Play build 104 must match its signed APK source pins")
    fixture = client / "chronicle" / FIXTURE_TEST
    fixture.parent.mkdir(parents=True, exist_ok=True)
    with fixture.open("xb") as destination:
        destination.write((TEST_DIR / "android-104" / "com/openlattice/chronicle/services/upload/ServerWireFixtureTest.kt").read_bytes())
    print("Play build 104: testing its pinned production client with the external 104 replay fixture", flush=True)


def validate_play_build(fixtures, play_build):
    requests = json.loads((fixtures / "requests.json").read_text(encoding="utf-8"))
    if play_build == "104":
        # The pinned test asserts BuildConfig.VERSION_CODE before writing the requests.
        if len(requests) != 19:
            raise ValueError("Play build 104 must replay all 19 Open requests")
    elif not requests or any(request["headers"].get("X-Chronicle-App-Build") != f"android/{play_build}" for request in requests):
        raise ValueError(f"The pinned client's requests do not identify Play build {play_build}")


def validate_replay(client, fixtures):
    """A pinned older fixture may omit entire endpoints even when every request it emitted passed."""
    requests = json.loads((fixtures / "requests.json").read_text(encoding="utf-8"))
    if not requests:
        raise ValueError("Android replay did not write any requests")
    api = client / "chronicle/app/src/main/java/com/openlattice/chronicle/api/ChronicleStudyApi.kt"
    required = {"sensors", "sensor-bursts"}
    if "uploadAndroidInAppSections" in api.read_text(encoding="utf-8"):
        floor = (client / "chronicle" / FLOOR_FILE).read_text(encoding="utf-8").strip()
        if not floor or any(request["headers"].get("X-Chronicle-Min-Server-Release") != floor for request in requests):
            raise ValueError("Android request missing or mismatched minimum server release")
        required.update({"system-events", "notifications", "in-app-sections", "shared-device-use",
                         "device-sharing", "silence-form"})
    for request in requests:
        name = request["name"]
        if name not in required:
            continue
        path = "sensors/receipt" if name in {"sensors", "sensor-bursts"} else name
        media = "application/x-protobuf" if name == "sensor-bursts" else "application/json"
        if (request["method"] == "POST" and request["path"].endswith("/" + path) and request.get("body")
                and request["headers"].get("Content-Type", "").split(";")[0].strip().lower() == media):
            required.remove(name)
    if required:
        raise ValueError("Android replay lacks required request bodies: " + ", ".join(sorted(required)))


def write_requests(client, fixtures):
    """Have the build write what it sends. True when it wrote its whole request list, with the replies it reads."""
    if (client / "chronicle" / FIXTURE_TEST).is_file():
        android_test(client, WRITE_REQUESTS, {"CHRONICLE_ANDROID_WIRE_DIR": str(fixtures)})
        validate_replay(client, fixtures)
        return True
    print("This Android commit is from before the full request list. Only its usage body is replayed.", flush=True)
    android_test(client, LEGACY_USAGE_TEST, {"CHRONICLE_ANDROID_PILOT_UPLOAD_DIR": str(fixtures)})
    (fixtures / "requests.json").write_text(json.dumps([LEGACY_USAGE_REQUEST]), encoding="utf-8")
    return False


def replay_server(repo, label, revision, directory, fixtures, replies):
    """True when the server at [revision] has every route and reads every body; its replies go to [replies]."""
    revision = git(repo, "rev-parse", "--verify", f"{revision}^{{commit}}")
    server = directory / f"server-{label}"
    checkout(repo, revision, server, SERVER_MODULES)
    print(f"Server {label} at {revision}: {git(repo, 'ls-tree', revision, 'chronicle-server', 'chronicle-models')}", flush=True)
    result = subprocess.run(["./gradlew", *GRADLE_OPTIONS, "-I", str(TEST_DIR / "android-wire.init.gradle"),
                             f"-PandroidWireTest={TEST_DIR / 'AndroidWireContract.java'}",
                             f"-PandroidWireFixtures={fixtures}", f"-PandroidWireReplies={replies}",
                             ":chronicle-server:checkAndroidWire"],
                            cwd=server, check=False, env={**os.environ, "CHRONICLE_MODELS_DIR": str(server / "chronicle-models")})
    return result.returncode == 0


def check(client_revision, directory, android_revision, android_tree, api_revision, models_revision,
          server_revision=None, from_floor=False, releases=(), play_build=None):
    repo = Path(git(ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent
    client_revision, android_pin = client_source(repo, client_revision, android_revision, android_tree, api_revision, models_revision)
    client = directory / "client"
    checkout(repo, client_revision, client, ANDROID_MODULES)
    servers = []
    if server_revision:
        servers.append(("candidate", server_revision))
    floor = None
    if from_floor:
        floor_path = client / "chronicle" / FLOOR_FILE
        if not floor_path.is_file():
            raise ValueError(f"Android commit {android_pin} has no {FLOOR_FILE}: it names no oldest server release")
        floor = floor_path.read_text(encoding="utf-8").strip()
        releases = (*releases, *releases_from_floor(floor, published_releases()))
    for tag in dict.fromkeys(releases):
        servers.append((tag.removeprefix("v"), published_revision(tag)))
    if not servers:
        raise ValueError("No server was chosen for the replay")
    print(f"Android requests from {android_pin} at platform commit {client_revision}", flush=True)
    fixtures = directory / "wire"
    full = android_revision is not None or from_floor or play_build is not None
    if play_build == "104":
        install_play_104_fixture(client, client_revision, android_pin)
    if full and not (client / "chronicle" / FIXTURE_TEST).is_file():
        raise ValueError("A Play build requires the full Android replay fixture")
    with_replies = write_requests(client, fixtures)
    if play_build is not None:
        validate_play_build(fixtures, play_build)
    replies = directory / "replies"
    # Every chosen server is replayed, so one run names all that refuse.
    refused = [label for label, revision in servers
               if not replay_server(repo, label, revision, directory, fixtures, replies / label)]
    if refused:
        raise ValueError("These servers refuse requests of this Android build: " + ", ".join(refused))
    if with_replies:
        android_test(client, READ_REPLIES, {"CHRONICLE_ANDROID_WIRE_REPLIES": str(replies)})
    coverage = "the Android request fixtures" if with_replies else "the legacy usage fixture only"
    print(f"Every chosen server accepts {coverage}: " + ", ".join(label for label, _ in servers), flush=True)
    if floor is not None:
        print(f"This build needs server release {floor} or newer. Servers older than {floor} refuse this build, "
              "and devices hold their data until those servers update.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-revision", required=True, help="platform commit that pins the Android client")
    parser.add_argument("--android-revision", help="Android commit from the signed bundle manifest")
    parser.add_argument("--android-tree", help="Android tree from the signed bundle manifest")
    parser.add_argument("--api-revision", help="Android API commit from the signed bundle manifest")
    parser.add_argument("--models-revision", help="Android models commit from the signed bundle manifest")
    parser.add_argument("--server-revision", help="private platform commit of a candidate server to replay against")
    parser.add_argument("--published-from-floor", action="store_true",
                        help=f"replay against every published release from the build's {FLOOR_FILE} to the newest")
    parser.add_argument("--play-build", help="require full requests from this recorded Play version code")
    parser.add_argument("--release", action="append", default=[], help="a published release to replay against")
    args = parser.parse_args()
    if (args.android_revision is None) != (args.android_tree is None):
        parser.error("--android-revision and --android-tree must be provided together")
    if not (args.server_revision or args.published_from_floor or args.release):
        parser.error("choose a server: --server-revision, --published-from-floor or --release")
    # Git archives have no .git. Keep Gradle from discovering the enclosing platform checkout.
    with tempfile.TemporaryDirectory(prefix="android-wire-") as directory:
        check(args.client_revision, Path(directory), args.android_revision, args.android_tree,
              args.api_revision, args.models_revision, args.server_revision, args.published_from_floor, tuple(args.release),
              args.play_build)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
    except ValueError as error:
        sys.exit(str(error))

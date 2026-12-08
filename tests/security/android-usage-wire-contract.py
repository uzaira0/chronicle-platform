"""Replay the Android pilot usage fixture through an independently pinned server."""

import argparse
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "selfhost"))
from chronicle_ops.images import SOURCE_IMAGES, archive_source
from chronicle_ops.update import RELEASES_REPOSITORY, latest_stable_release

SERVER_MODULES = next(image.submodules for image in SOURCE_IMAGES if image.component == "backend")
ANDROID_MODULES = ("chronicle", "chronicle-api", "chronicle-models")
GRADLE_OPTIONS = ("--no-daemon", "-Pkotlin.compiler.execution.strategy=in-process")


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], text=True, timeout=30).strip()


def github_json(*args):
    return json.loads(subprocess.check_output(["gh", *args], timeout=60))


def published_server():
    pages = github_json("api", "--paginate", "--slurp", f"repos/{RELEASES_REPOSITORY}/releases")
    release = latest_stable_release([item for page in pages for item in page])
    tag = release["tag_name"]
    version = tag.removeprefix("v")
    # The public git tag describes the source mirror. The published SBOM inventory gives the
    # private platform revision used to build the server and its exact module gitlinks.
    manifest = github_json("release", "download", tag, "--repo", RELEASES_REPOSITORY,
                           "--pattern", f"chronicle-image-sboms-{version}.json", "--output", "-")
    revision = manifest.get("sourceRevision", "")
    if manifest.get("release") != version or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError(f"Invalid source revision for published server {tag}")
    return tag, revision


def checkout(repo, revision, destination, modules):
    destination.mkdir()
    with tempfile.TemporaryFile(dir=destination.parent) as archive:
        archive_source(repo, revision, ".", archive, modules)
        archive.seek(0)
        with tarfile.open(fileobj=archive) as source:
            source.extractall(destination, filter="data")


def client_source(repo, platform_revision, android_revision, android_tree, api_revision=None, models_revision=None):
    platform = git(repo, "rev-parse", "--verify", f"{platform_revision}^{{commit}}")
    entry = git(repo, "ls-tree", platform, "--", "chronicle")
    pin = re.fullmatch(r"160000 commit ([0-9a-f]{40})\tchronicle", entry)
    if pin is None:
        raise ValueError(f"Platform commit {platform} has no Android gitlink")
    android = pin[1]
    if android_revision is not None and android != android_revision:
        raise ValueError(f"Bundle Android source commit {android_revision} differs from platform gitlink {android}")
    if android_tree is not None and git(repo / "chronicle", "rev-parse", "--verify", f"{android}^{{tree}}") != android_tree:
        raise ValueError("Bundle Android source tree differs from the pinned Git tree")
    for module, revision in (("chronicle-api", api_revision), ("chronicle-models", models_revision)):
        if revision is not None and git(repo, "ls-tree", platform, "--", module) != f"160000 commit {revision}\t{module}":
            raise ValueError(f"Bundle {module} source commit differs from platform gitlink")
    return platform, android


def check(client_revision, server_revision, directory, android_revision, android_tree, api_revision, models_revision):
    test_dir = Path(__file__).resolve().parent
    repo = Path(git(ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent
    client_revision, android_pin = client_source(repo, client_revision, android_revision, android_tree, api_revision, models_revision)
    tag, server_revision = ("candidate", server_revision) if server_revision else published_server()
    server_revision = git(repo, "rev-parse", "--verify", f"{server_revision}^{{commit}}")
    server = directory / "server"
    checkout(repo, server_revision, server, SERVER_MODULES)
    print(f"Server {tag} at {server_revision}: {git(repo, 'ls-tree', server_revision, 'chronicle-server', 'chronicle-models')}", flush=True)
    client = directory / "client"
    checkout(repo, client_revision, client, ANDROID_MODULES)
    android = client / "chronicle"
    print(f"Android usage fixture from {android_pin} at platform commit {client_revision}", flush=True)
    fixture_dir = directory / "pilot"
    client_models = client / "chronicle-models"
    subprocess.run(["./gradlew", *GRADLE_OPTIONS, f"-PchronicleModelsDir={client_models}",
                    ":app:testOpenDebugUnitTest", "--rerun",
                    "--tests", "*PilotUploadFixtureTest.usageRowsCarryLabelsActivityClassZoneAndTheirIds"],
                   cwd=android, check=True, env={**os.environ, "CHRONICLE_MODELS_DIR": str(client_models),
                                                 "CHRONICLE_ANDROID_PILOT_UPLOAD_DIR": str(fixture_dir)})
    subprocess.run(["./gradlew", *GRADLE_OPTIONS, "-I", str(test_dir / "android-usage-wire.init.gradle"),
                    f"-PandroidUsageWireTest={test_dir / 'AndroidUsageWireContract.java'}",
                    f"-PandroidUsageWireFixture={fixture_dir / 'android.json'}", ":chronicle-server:checkAndroidUsageWire"],
                   cwd=server, check=True, env={**os.environ, "CHRONICLE_MODELS_DIR": str(server / "chronicle-models")})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-revision", required=True, help="platform commit that pins the Android client")
    parser.add_argument("--android-revision", help="Android commit from the signed bundle manifest")
    parser.add_argument("--android-tree", help="Android tree from the signed bundle manifest")
    parser.add_argument("--api-revision", help="Android API commit from the signed bundle manifest")
    parser.add_argument("--models-revision", help="Android models commit from the signed bundle manifest")
    parser.add_argument("--server-revision", help="private platform commit for a candidate server replay")
    args = parser.parse_args()
    if (args.android_revision is None) != (args.android_tree is None):
        parser.error("--android-revision and --android-tree must be provided together")
    # Git archives have no .git. Keep Gradle from discovering the enclosing platform checkout.
    with tempfile.TemporaryDirectory(prefix="android-usage-wire-") as directory:
        check(args.client_revision, args.server_revision, Path(directory), args.android_revision, args.android_tree,
              args.api_revision, args.models_revision)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
    except ValueError as error:
        sys.exit(str(error))

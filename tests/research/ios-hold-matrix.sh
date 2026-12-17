#!/usr/bin/env bash
# Run from the platform checkout on a Mac with the iOS 27 simulator.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
pin=$(git rev-parse HEAD:chronicle-ios)
mkdir -p .work
work=$(mktemp -d "$PWD/.work/ios-hold.XXXXXX")
id=
cleanup() {
    if [[ -n $id ]]; then
        xcrun simctl shutdown "$id" >/dev/null 2>&1 || true
        xcrun simctl delete "$id"
    fi
    python3 -IB -c 'import shutil, sys; shutil.rmtree(sys.argv[1])' "$work"
}
trap cleanup EXIT
git -C chronicle-ios archive "$pin" | tar -xf - -C "$work"
cat tests/research/ios-hold-matrix.swift >>"$work/chronicleTests/ScreenTimeUsageStoreTests.swift"
cat tests/research/ios-offline-peer.swift >>"$work/chronicleTests/ScreenTimeUploadCoordinatorTests.swift"
cat tests/research/ios-offline-battery.swift >>"$work/chronicleTests/IosWireContractTests.swift"
# Simulate a full volume only in the disposable test copy, without filling the host disk.
python3 -IB - "$work/chronicle/ScreenTime/QueueJournal.swift" <<'PYTHON'
from pathlib import Path
import sys
source = Path(sys.argv[1])
swift = source.read_text()
sample = "Self.atFloor(free: free, capacity: Int64(total))"
if swift.count(sample) != 1:
    sys.exit("iOS free-space probe changed")
source.write_text(swift.replace(sample, 'Self.atFloor(free: FileManager.default.fileExists(atPath: directory.appendingPathComponent("simulate-full").path) ? 0 : free, capacity: Int64(total))'))
PYTHON
offline=testOfflinePeerRetainsOriginalAcrossPressureAndRestart
echo "Testing iOS queue at $pin"
cd "$work"
id=$(xcrun simctl create "Chronicle hold ${work##*.}" com.apple.CoreSimulator.SimDeviceType.iPhone-16-Pro com.apple.CoreSimulator.SimRuntime.iOS-27-0)
xcodebuild test -jobs 2 -project chronicle.xcodeproj -scheme chronicle-research \
    -destination "platform=iOS Simulator,id=$id" -derivedDataPath "$work/build" \
    -disableAutomaticPackageResolution -skipPackageUpdates -parallel-testing-enabled NO \
    CODE_SIGN_IDENTITY=- -only-testing:chronicleTests/QueueJournalTests \
    -only-testing:chronicleTests/ResearchUploaderTests \
    -only-testing:chronicleTests/ScreenTimeUploadCoordinatorTests/"$offline" 2>&1 | tee "$work/test.log"
for method in testTwoPeerRetentionMatrix testRestoreResendsExactlyTheUncoveredPeers; do
    grep -F "QueueJournalTests $method]' passed" "$work/test.log"
done
grep -F "ScreenTimeUploadCoordinatorTests $offline]' passed" "$work/test.log"
grep -F "ResearchUploaderTests testOfflineBatteryPeerDoesNotRepeatHealthyDeliveries]' passed" "$work/test.log"

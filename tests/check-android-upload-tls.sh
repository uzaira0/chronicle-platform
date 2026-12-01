#!/usr/bin/env bash
# Build and install only the open debug APK and its instrumentation on the selected test device.
set -euo pipefail
cd "$(dirname "$0")/../chronicle"
./gradlew :app:assembleOpenDebug :app:assembleOpenDebugAndroidTest --no-daemon "$@"
adb install -r -t app/build/outputs/apk/open/debug/app-open-debug.apk
adb install -r -t app/build/outputs/apk/androidTest/open/debug/app-open-debug-androidTest.apk
for trust in public invited; do
  output="$(python3 ../tests/check-mobile-upload-tls.py --android adb shell am instrument -w \
    -e class com.openlattice.chronicle.UploadClientHelloTest -e tlsProbePort '{port}' \
    -e tlsProbeTrust "$trust" com.bcm.chronicle.debug.test/androidx.test.runner.AndroidJUnitRunner)" || {
    printf '%s\n' "$output"
    exit 1
  }
  printf '%s\n' "$output"
  # adb exits successfully even when the instrumentation reports a failed assertion.
  grep -Fq 'OK (1 test)' <<<"$output"
done

# Test coverage

The local gate measures server and Android JVM sources with JaCoCo, the web application
with Bun's lcov reporter, and selfhost Python with coverage.py 7.6.1. `diff-coverage`
requires those reports for changed production sources and rejects reports older than the
changed source or produced for a different checkout revision. Android reports include the
Open, Research and Amazon test variants and the tested collection libraries. The existing
changed-line floor remains 80%.

The gate reads the successful producer's reports under `build/coverage/<job>/`.
Use `jvm-smoke` for JaCoCo, `android-unit` for Android, `web` for LCOV and
`selfhost-python` for Cobertura. Each job records the root and relevant component
revisions after it succeeds. The Web E2E backend's filtered test run has its own
Gradle output and cannot replace the `jvm-smoke` evidence. When a report is missing
or stale, the gate names the job to rerun.

`selfhost-python` runs the same strict unittest runner as the operator checks: failures
and skipped required checks fail the job. The coverage report measures the Python code
executed in that process. The web config property corpus uses a fixed seed and bounded
inputs; the security group runs the server's duration-bounded Jazzer targets.

## Code without a line-coverage report

| Code | Behavioral proof in the gate |
|---|---|
| Bash launchers, operator scripts and Python child processes | `engineering` runs ShellCheck and the cached workstation-path check. `selfhost-python`, `selfhost-restore` and the security shell fixtures execute launcher, failure and restore behavior. |
| SQL migrations and stored SQL | `migration-safety` checks migration safety; `jvm-smoke` runs the server database tests, including `PgTapSuiteTest` and `SchemaInvariantsTest`, against PostgreSQL. |
| PostgreSQL RLS policies and role/context behavior | `jvm-smoke` runs `RlsCoverageTest`, the policy-specific `*RlsTest` classes and `RLSRequestContextTest`; `selfhost-restore` checks preserved restore/session behavior. |
| Android native/device behavior | JVM migration tests verify released Room identities and preserved rows. The release's device upgrade and journey checks supply the platform proof. |

Execution results, failures and source revisions belong in the local gate report. A missing
required environment or an unexecuted device check remains a verification gap in that report.

The SAST gate scans deployed JVM source sets alongside Android and web sources.
Its rule fixtures exercise both intentional violations and clean examples.

## Mobile upload TLS

Use OpenSSL 3.5 or newer with tracing support. Set `OPENSSL` to its executable if
the default is older. With a dedicated attached Android device or an available
iOS simulator, run the corresponding gate from the repository root:

```sh
ANDROID_SERIAL=emulator-5554 scripts/local-ci.sh android-instrumented
SIMULATOR_DESTINATION='platform=iOS Simulator,id=SIMULATOR-UDID' scripts/local-ci.sh ios-verify
```

Replace the example serial or UDID with the device selected for the run. To run
only the probes, use the following commands from the directories shown.
Android requires the selected device in `ANDROID_SERIAL` and an available ADB
reverse connection. The iOS probe can use the Release configuration with testability enabled.

```sh
# repository root
ANDROID_SERIAL=emulator-5554 tests/check-android-upload-tls.sh

# chronicle-ios/
python3 ../tests/check-mobile-upload-tls.py \
  xcodebuild test -project chronicle.xcodeproj -scheme chronicle \
    -configuration Release ENABLE_TESTABILITY=YES -destination 'id=SIMULATOR-UDID' \
    -parallel-testing-enabled NO -only-testing:chronicleTests/ApiClientUploadTests/testUploadClientHello
```

The host reads the built app's ClientHello from a certificate-free loopback
listener. It fails the gate when `supported_groups` omits X25519MLKEM768
(4588). The listener closes during the handshake, before any HTTP upload.
Android tests exercise both the ordinary OkHttp client and the invitation-CA client.
The invitation certificate and hostname checks run in `InvitedServerCaHandshakeTest`.
iOS exercises the screen-time upload through the app's Foundation URLSession.
The iOS contract generator verifies the v4 enrollment and Screen Time routes
against the pinned OpenAPI definition before the simulator suite runs.

Android bundles Conscrypt 2.10.0 for API 26 and later and uses the matching
OpenJDK provider for host JVM tests. Both upload clients offered the hybrid
group on Android 8.0 (API 26) and Android 16 (API 36). The independent
X25519-only control was rejected by the same ClientHello gate.
On the API 26 arm64 emulator, a local TLS server selected X25519MLKEM768
for both trust paths. On each path the app saved the enrollment, uploaded a
synthetic battery record, and verified its UUID in the server receipt. The
ordinary path used a test root in the emulator’s system store. The invitation
path rejected the server until the app received its separate root in the invitation.

On the iOS 26.4 simulator (23E244), the Release build's screen-time upload
offered X25519MLKEM768 and sent a 1,216-byte hybrid key share in the first
ClientHello. Debug and Release builds also offered the group on iOS 26.5.
Apple documents hybrid key exchange for URLSession starting in iOS 26.
[Apple TLS security](https://support.apple.com/guide/security/tls-security-sec100a75d12/web)

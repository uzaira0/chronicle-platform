// Positive fixtures for the collection-modularization Semgrep rules.
//
// Each block below is a deliberate VIOLATION of one rule. The
// Semgrep rule-id annotation comment preceding each block is the test convention:
// `semgrep --test` (and the `collection` security layer's fixture self-check)
// confirms the rule fires here. This file is NOT production code — it lives under
// tests/security/fixtures/ and is never compiled into the app or scanned by the
// `collection` layer's real-code targets.
//
// Rules covered: #1 (privacy invariant), #9 (sensitive default), #12 (Firebase /
// dangerous permission). The DTO rule #8 has its own fixture file
// (SecretDtoPositiveFixture.kt).
package tests.security.fixtures.collection

import android.content.Context

// ---------------------------------------------------------------------------
// A DataCollectionModule impl with NO init-block privacy invariant.
// A conforming module asserts `require(privacyClass == id.privacyClass) { ... }`.
// This one omits it entirely → rule must fire.
// ruleid: chronicle-collection-module-must-assert-privacy-invariant
class BadModuleMissingInvariant(
    private val dep: String,
) : DataCollectionModule {
    override val id: AndroidCollectionSource = AndroidCollectionSource.USAGE_EVENTS
    override val privacyClass: CollectionPrivacyClass = CollectionPrivacyClass.PHYSICAL_TELEMETRY

    override fun status(): CollectionModuleStatus = CollectionModuleStatus.IDLE
    override fun start(context: Context): ModuleResult = ModuleResult.Skipped("x")
    override fun stop(context: Context): ModuleResult = ModuleResult.Skipped("x")
}

// Identity-derived properties need no init guard, whether stored or computed.
// ok: chronicle-collection-module-must-assert-privacy-invariant
class SafeModuleDerivedPrivacy : DataCollectionModule {
    override val id = AndroidCollectionSource.USAGE_EVENTS
    override val privacyClass: CollectionPrivacyClass = id.privacyClass
}

// ok: chronicle-collection-module-must-assert-privacy-invariant
abstract class SafePullModule(final override val id: AndroidCollectionSource) : DataCollectionModule {
    final override val privacyClass get() = id.privacyClass
}

// ---------------------------------------------------------------------------
// A coded default that enables a privacy-sensitive source.
// PHYSICAL_TELEMETRY / LOCAL_PARTICIPANT_LABEL must never be enabled by a default.
fun badDefaults(): AndroidSourceSetting {
    // ruleid: chronicle-collection-no-sensitive-default-enabled
    return AndroidSourceSetting(true, sensorPolicy = AndroidSensorSetting())
}

fun badDefaultLiteral(): AndroidSourceSetting {
    // ruleid: chronicle-collection-no-sensitive-default-enabled
    return AndroidSourceSetting(enabled = true, collectionCadence = CollectionCadence(900))
}

// ok: chronicle-collection-no-sensitive-default-enabled
fun safeDefault(): AndroidSourceSetting = AndroidSourceSetting.defaultFor(AndroidCollectionSource.SENSOR_LIGHT)

// ---------------------------------------------------------------------------
// A collection module emitting a new Firebase analytics event.
fun badFirebaseEvent(analytics: FirebaseAnalytics) {
    // ruleid: chronicle-collection-no-new-firebase-events
    analytics.logEvent("collection_module_started", null)
}

fun badCrashlytics(crashlytics: Crashlytics, e: Exception) {
    // ruleid: chronicle-collection-no-new-firebase-events
    crashlytics.recordException(e)
}

// ---------------------------------------------------------------------------
// A collection module referencing a dangerous permission.
fun badPermission(): String {
    // ruleid: chronicle-collection-no-dangerous-permission-request
    return "android.permission.ACCESS_FINE_LOCATION"
}

// ---------------------------------------------------------------------------
// Per-sensor authority / hardware gate: CollectionSettingsResolver must only be built inside
// CollectionLoopCoordinator.resolveCollectableSettings. A direct construction in any other
// function bypasses the per-device hardware gate and the legacy-bridge suppression → rule fires.
fun badDirectResolver(source: LegacySensorSettingSource): Any {
    // ruleid: chronicle-collection-resolver-construction-only-in-coordinator
    return CollectionSettingsResolver(source).resolveAll(generalized = null)
}

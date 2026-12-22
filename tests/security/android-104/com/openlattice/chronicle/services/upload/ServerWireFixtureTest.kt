package com.openlattice.chronicle.services.upload

import android.app.Application
import android.content.Context
import androidx.room.Room
import com.openlattice.chronicle.android.fromInteractionType
import com.openlattice.chronicle.models.ExtractedUsageEvent
import com.openlattice.chronicle.BuildConfig
import androidx.test.core.app.ApplicationProvider
import com.openlattice.chronicle.EnrollmentTestStores
import com.openlattice.chronicle.android.AndroidDeviceSensorAvailability
import com.openlattice.chronicle.android.AndroidSensorSample
import com.openlattice.chronicle.android.AndroidSensorType
import com.openlattice.chronicle.android.ChronicleSample
import com.openlattice.chronicle.api.ChronicleStudyApi
import com.openlattice.chronicle.api.CollectedUploadHeaders
import com.openlattice.chronicle.api.RestrictedChronicleStudyApi
import com.openlattice.chronicle.collection.AndroidAppNetworkUsageEvent
import com.openlattice.chronicle.collection.AndroidCollectionAcknowledgment
import com.openlattice.chronicle.collection.AndroidCollectionSettings
import com.openlattice.chronicle.collection.AndroidCollectionSource
import com.openlattice.chronicle.collection.AndroidConnectivityStateEvent
import com.openlattice.chronicle.collection.AndroidDeviceSettingsEvent
import com.openlattice.chronicle.collection.AndroidFlavour
import com.openlattice.chronicle.collection.AndroidReleaseDiagnostics
import com.openlattice.chronicle.collection.AndroidSourceSetting
import com.openlattice.chronicle.collection.AndroidUploadDiagnosticEvent
import com.openlattice.chronicle.collection.BatterySample
import com.openlattice.chronicle.collection.CollectionSettings
import com.openlattice.chronicle.collection.ConsentTrigger
import com.openlattice.chronicle.collection.UploadLossCount
import com.openlattice.chronicle.collection.UploadReleaseSpan
import com.openlattice.chronicle.collection.battery.toBatterySample
import com.openlattice.chronicle.collection.device.toAndroidAppNetworkUsageEvent
import com.openlattice.chronicle.collection.device.toAndroidConnectivityStateEvent
import com.openlattice.chronicle.collection.device.toAndroidDeviceSettingsEvent
import com.openlattice.chronicle.data.MobileParticipationStatus
import com.openlattice.chronicle.data.ParticipationStatus
import com.openlattice.chronicle.participantaccess.CreateParticipantFormAccessCodeRequest
import com.openlattice.chronicle.participantaccess.ParticipantFormKind
import com.openlattice.chronicle.preferences.getDevice
import com.openlattice.chronicle.serialization.ChronicleJson
import com.openlattice.chronicle.serialization.JsonSerializer
import com.openlattice.chronicle.services.sensors.SensorBursts
import com.openlattice.chronicle.services.sensors.toAndroidSensorSample
import com.openlattice.chronicle.services.usage.buildUsageQueueEntries
import com.openlattice.chronicle.storage.AppNetworkUsageSampleEntry
import com.openlattice.chronicle.storage.BatterySampleEntry
import com.openlattice.chronicle.storage.ConnectivityStateSampleEntry
import com.openlattice.chronicle.storage.DeviceSettingsSampleEntry
import com.openlattice.chronicle.storage.ChronicleDb
import com.openlattice.chronicle.storage.UPLOAD_EVIDENCE_CALLBACK
import com.openlattice.chronicle.storage.SensorSampleEntry
import com.openlattice.chronicle.utils.Utils
import java.io.ByteArrayInputStream
import java.io.File
import java.time.Instant
import java.time.LocalDate
import java.time.OffsetDateTime
import java.time.ZoneOffset
import java.util.UUID
import java.util.concurrent.TimeUnit
import java.util.zip.InflaterInputStream
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.json.JSONArray
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

/** Test-only replay for the Play-signed 104 source, prior to client release headers. */
@RunWith(RobolectricTestRunner::class)
class ServerWireFixtureTest {
    private val app = ApplicationProvider.getApplicationContext<Application>()
    private lateinit var mock: MockWebServer
    private lateinit var api: ChronicleStudyApi
    private lateinit var restricted: RestrictedChronicleStudyApi

    private val study = UUID.fromString("11111111-1111-1111-1111-111111111111")
    private val participant = "pilot-p-07"
    private val device = "00000000-0000-4000-8000-000000000007"
    private val key = "ck_AAAAAAAA_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    private val code = "A".repeat(64)
    private val digest = "0123456789abcdef".repeat(4)
    private val headers = CollectedUploadHeaders(device, key, settingsVersion = 4, decisionSeq = 2).toMap()
    private val at = "2026-10-30T15:00:00Z"
    private val zone = "America/Santiago"

    /** One request the app sends. [read] is set for a reply that goes through the servers, and checks what came back. */
    private class Exchange(val name: String, val reply: String, val read: ((Any?) -> Unit)? = null, val send: () -> Any?)

    @Before fun start() {
        EnrollmentTestStores.prefs = app.getSharedPreferences("server-wire-fixture", Context.MODE_PRIVATE)
        mock = MockWebServer().apply { start() }
        val retrofit = Utils.createRetrofitAdapter(mock.url("/").toString())
        api = retrofit.create(ChronicleStudyApi::class.java)
        restricted = retrofit.create(RestrictedChronicleStudyApi::class.java)
    }

    @After fun stop() {
        mock.shutdown()
        EnrollmentTestStores.prefs = null
    }

    private fun id(suffix: String) = "00000000-0000-4000-8000-0000000000$suffix"
    private fun <T> rows(rows: List<T>, type: Class<*>): CollectedUploadBody<T> = checkNotNull(CollectedUploadBody.encode(rows, type))
    /** A receipt for research rows names the study settings revision; one for the app's own diagnostics carries 0. */
    private fun uuidReceipt(vararg ids: String, revision: Int = 4) =
        """{"acceptedIds":[${ids.joinToString(",") { "\"$it\"" }}],"discardedIds":[],"settingsVersion":$revision}"""
    private fun rowReceipt(vararg ids: String) = """{"acceptedIds":[${ids.joinToString(",") { "\"$it\"" }}],"settingsVersion":4}"""

    private fun usageRows(): List<ChronicleSample> {
        val row = ExtractedUsageEvent("cl.banco.app", "Activity Resumed", fromInteractionType("Activity Resumed"),
            OffsetDateTime.parse(at), zone, "Study participant", "Banco", "cl.banco.app.Login", UUID.fromString(id("a1")), 2, false)
        return mapUsageSamplesForUpload(buildUsageQueueEntries(listOf(row), 1L) { 1L }.flatMap { JsonSerializer.deserializeQueueEntry(it.data) })
    }

    private fun releaseDiagnostics(): AndroidReleaseDiagnostics {
        val released = Instant.parse("2026-10-30T15:05:00Z")
        // A version 7 UUID carries the release time in its first 48 bits.
        val span = UUID((released.toEpochMilli() shl 16) or 0x7000L, Long.MIN_VALUE or 1L)
        return AndroidReleaseDiagnostics(
            listOf(UploadLossCount(LocalDate.parse("2026-10-30"), AndroidCollectionSource.USAGE_EVENTS.id, "refused", 3, 1)),
            listOf(UploadReleaseSpan(span, released.atOffset(ZoneOffset.UTC), OffsetDateTime.parse(at), OffsetDateTime.parse(at),
                AndroidCollectionSource.USAGE_EVENTS.id, 4, "1/FF", "17", 2, "1/F0")),
        )
    }

    private fun settingsReply() = ChronicleJson.moshi.adapter(AndroidCollectionSettings::class.java).toJson(
        AndroidCollectionSettings(CollectionSettings.CURRENT_VERSION, 4,
            mapOf(AndroidCollectionSource.USAGE_EVENTS to AndroidSourceSetting(enabled = true, required = true))))

    private fun previewReply(): String = JSONObject(javaClass.getResource("/enrollment-preview.json")!!.readText()).apply {
        getJSONObject("manifest").put("studyId", study.toString()).put("participantId", participant)
        put("manifestDigest", digest)
    }.toString()

    private fun exchanges() = enrollmentExchanges() + uploadExchanges() + participantExchanges()

    private fun enrollmentExchanges() = listOf(
        // The preview's collection settings have the shape of the settings reply below, which is the one replayed.
        Exchange("enrollment-preview", previewReply()) { api.getEnrollmentPreview(study, participant, code) },
        Exchange("enroll", "\"${id("e1")}\"") {
            api.enroll(study, participant, device, getDevice(), code, digest, id("e2"), key)
        },
        Exchange("status", """{"participationStatus":"ENROLLED","serverTime":"$at","captureWindows":[]}""", { reply ->
            assertEquals(ParticipationStatus.ENROLLED, (reply as MobileParticipationStatus).participationStatus)
        }) { api.getDeviceParticipationStatus(study, participant, device, key) },
        Exchange("collection-settings", settingsReply(), { reply ->
            val settings = reply as AndroidCollectionSettings
            assertEquals(4, settings.settingsVersion)
            assertTrue(settings.sources.getValue(AndroidCollectionSource.USAGE_EVENTS).enabled)
        }) { api.getAndroidCollectionSettings(study) },
        Exchange("collection-ack", """{"msg":"SUCCESS"}""") {
            api.reportCollectionAck(study, participant, device, key, AndroidCollectionAcknowledgment(
                flavour = AndroidFlavour.open, acknowledgedSources = setOf(AndroidCollectionSource.USAGE_EVENTS),
                acknowledgedAt = OffsetDateTime.parse(at), declinedSources = setOf(AndroidCollectionSource.BATTERY),
                trigger = ConsentTrigger.ENROLLMENT, appVersion = "fixture", settingsVersion = 4,
                disclosureVersion = "consent-1", manifestDigest = digest, decisionSeq = 2))
        },
        Exchange("collection-ack-restore", """{"msg":"SUCCESS"}""") {
            api.restoreCollectionAck(study, participant, device, key,
                JSONObject().put("settingsVersion", 4).put("decisionSeq", 2).put("receipt", "v1").toString()
                    .toRequestBody("application/json".toMediaType()))
        },
    )

    private fun sensorBurst(): CollectedUploadBody<AndroidSensorSample> {
        val sample = SensorSampleEntry(id("53"), AndroidSensorType.accelerometer.name, at, zone, 0.1f, 9.8f, -0.2f, null, 3)
        val db = Room.inMemoryDatabaseBuilder(app, ChronicleDb::class.java)
            .allowMainThreadQueries().addCallback(UPLOAD_EVIDENCE_CALLBACK).build()
        return try {
            db.openHelper.writableDatabase.execSQL("INSERT INTO capture_order(queueKey) VALUES(?)", arrayOf("SENSOR:${sample.id}"))
            SensorBursts(db).encode(listOf(sample.toAndroidSensorSample(true)))
        } finally {
            db.close()
        }
    }

    private fun uploadExchanges() = listOf(
        Exchange("usage", uuidReceipt(id("a1"))) {
            api.uploadAndroidUsageEventData(study, participant, headers, rows(usageRows(), ChronicleSample::class.java))
        },
        Exchange("battery", uuidReceipt(id("b1"))) {
            api.uploadAndroidBatteryData(study, participant, headers, rows(listOf(BatterySampleEntry(id("b1"), at, zone, 37,
                "DISCHARGING", "UNPLUGGED", 291, 3812, "GOOD", "fixture").toBatterySample()), BatterySample::class.java))
        },
        Exchange("connectivity-state", rowReceipt("c1")) {
            api.uploadAndroidConnectivityStateData(study, participant, headers, rows(listOf(ConnectivityStateSampleEntry(
                "c1", at, zone, "SNAPSHOT", "WIFI", true, false, true).toAndroidConnectivityStateEvent()),
                AndroidConnectivityStateEvent::class.java))
        },
        Exchange("device-settings", rowReceipt("d1")) {
            api.uploadAndroidDeviceSettingsData(study, participant, headers, rows(listOf(DeviceSettingsSampleEntry(
                "d1", at, zone, true, 1.3f, false, false, true, "NONE", true, false, 1_000_000L, 64_000_000L,
                120, true, 7, 15, 4, 7, 3, 7, 5, 7, "VIBRATE").toAndroidDeviceSettingsEvent()),
                AndroidDeviceSettingsEvent::class.java))
        },
        Exchange("app-network-usage", rowReceipt("n1")) {
            restricted.uploadAndroidAppNetworkUsageData(study, participant, headers, rows(listOf(AppNetworkUsageSampleEntry(
                "n1", at, zone, "cl.banco.app", "WIFI", 2048, 512, 1_793_372_400_000, 1_793_376_000_000)
                .toAndroidAppNetworkUsageEvent()), AndroidAppNetworkUsageEvent::class.java))
        },
        Exchange("sensors", uuidReceipt(id("51"), id("52"))) {
            restricted.uploadAndroidSensorDataReceipt(study, participant, headers, rows(listOf(
                SensorSampleEntry(id("51"), AndroidSensorType.accelerometer.name, at, zone, 0.1f, 9.8f, -0.2f, null, 3),
                SensorSampleEntry(id("52"), AndroidSensorType.light.name, at, zone, 120f, null, null, null, null, "[120.0]"),
            ).map { it.toAndroidSensorSample() }, AndroidSensorSample::class.java))
        },
        Exchange("sensor-bursts", """{"accepted":[],"discarded":[],"settingsVersion":4}""") {
            restricted.uploadSensorBursts(study, participant, headers, sensorBurst())
        },
        Exchange("sensor-availability", "1") {
            api.reportAndroidSensorAvailability(study, participant, headers, checkNotNull(CollectedUploadBody.encodeSnapshot(
                AndroidDeviceSensorAvailability(availableSensors = setOf(AndroidSensorType.accelerometer, AndroidSensorType.light)),
                AndroidDeviceSensorAvailability::class.java)))
        },
        Exchange("upload-diagnostics", uuidReceipt(id("f1"), revision = 0)) {
            // A request the server refused whole, as the upload run records it.
            val refused = LocalUploadIssueBucket("2026-10-30", LocalUploadModuleFamily.USAGE_LIFECYCLE.name,
                UploadFailureIssue.HTTP_CLIENT_ERROR.name, 2, id("f1"), at, at, 400, UploadFailureIssue.HTTP_CLIENT_ERROR.errorType)
            api.uploadAndroidUploadDiagnostics(study, participant, headers, rows(
                LocalUploadDiagnosticsStore.of(app).toWireEvents(listOf(refused)), AndroidUploadDiagnosticEvent::class.java))
        },
        Exchange("release-diagnostics", uuidReceipt(revision = 0)) {
            api.uploadAndroidReleaseDiagnostics(study, participant, headers, checkNotNull(CollectedUploadBody.encodeSnapshot(
                releaseDiagnostics(), AndroidReleaseDiagnostics::class.java)))
        },
    )

    private fun participantExchanges() = listOf(
        Exchange("reminders", """{"participationStatus":"ENROLLED","forms":[]}""") {
            api.getMobileReminderSchedule(study, participant, device, key)
        },
        Exchange("form-access-code", """{"accessCode":"${"b".repeat(43)}","expiresAt":"$at","formKind":"APP_USAGE"}""") {
            api.createParticipantFormAccessCode(study, participant, device, key,
                CreateParticipantFormAccessCodeRequest(ParticipantFormKind.APP_USAGE, study))
        },
        Exchange("withdraw", """{"requestId":"${id("e3")}","status":"accepted","deletionJobIds":[],"alreadyWithdrawn":false}""") {
            api.withdrawCurrentEnrollment(device, key, id("e3"))
        },
    )

    /** The body as the server reads it after undoing the compression the client applies to large uploads. */
    private fun body(bytes: ByteArray, encoding: String?): ByteArray =
        if (encoding == DeflateCollectedUploads.DEFLATE) InflaterInputStream(ByteArrayInputStream(bytes)).readBytes() else bytes

    private fun answer(reply: String) =
        mock.enqueue(if (reply.isEmpty()) MockResponse().setResponseCode(204)
            else MockResponse().setHeader("Content-Type", "application/json").setBody(reply))

    @Test fun everyRequestTheOpenBuildSendsIsWrittenForTheServerReplay() {
        val dir = System.getenv("CHRONICLE_ANDROID_WIRE_DIR")?.let(::File)?.apply { mkdirs() }
        assertEquals(104, BuildConfig.VERSION_CODE)
        val requests = JSONArray()
        for (exchange in exchanges()) {
            answer(exchange.reply)
            exchange.send()
            val sent = checkNotNull(mock.takeRequest(5, TimeUnit.SECONDS)) { "${exchange.name} sent no request" }
            val bytes = body(sent.body.readByteArray(), sent.getHeader(DeflateCollectedUploads.CONTENT_ENCODING))
            val format = if (sent.getHeader("Content-Type") == "application/x-protobuf") "pb" else "json"
            val entry = JSONObject().put("name", exchange.name).put("method", sent.method)
                .put("path", checkNotNull(sent.requestUrl).encodedPath)
                .put("headers", JSONObject(sent.headers.names().associateWith { sent.getHeader(it) }))
                .put("body", if (bytes.isEmpty()) "" else "${exchange.name}.body.$format")
                .put("reply", if (exchange.read == null) "" else "${exchange.name}.reply.json")
            requests.put(entry)
            if (dir != null && bytes.isNotEmpty()) File(dir, entry.getString("body")).writeBytes(bytes)
            if (dir != null && exchange.read != null) File(dir, entry.getString("reply")).writeText(exchange.reply)
        }
        val names = (0 until requests.length()).map { requests.getJSONObject(it).getString("name") }
        // All shared routes plus the three restricted methods used by Open (network usage and both sensor formats).
        val shared = ChronicleStudyApi::class.java.methods.count { method ->
            method.annotations.any { it.annotationClass.java.name.startsWith("retrofit2.http.") }
        }
        assertEquals(shared + 3, names.distinct().size)
        dir?.let { File(it, "requests.json").writeText(requests.toString(2)) }
    }

    @Test fun everyReplyTheServersSendIsReadByTheApp() {
        val servers = System.getenv("CHRONICLE_ANDROID_WIRE_REPLIES")?.let(::File)?.listFiles { file -> file.isDirectory }
            ?.sortedBy { it.name } ?: return
        assertTrue("no server wrote a reply", servers.isNotEmpty())
        for (server in servers) for (exchange in exchanges().filter { it.read != null }) {
            val reply = File(server, "${exchange.name}.reply.json")
            assertTrue("server ${server.name} wrote no ${exchange.name} reply", reply.isFile)
            answer(reply.readText())
            val read = exchange.send()
            checkNotNull(mock.takeRequest(5, TimeUnit.SECONDS))
            checkNotNull(exchange.read)(read)
        }
    }
}

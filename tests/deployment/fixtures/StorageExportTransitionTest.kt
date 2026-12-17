package com.openlattice.chronicle.services.download

import com.geekbeast.configuration.postgres.PostgresFlavor
import com.geekbeast.mappers.mappers.ObjectMappers
import com.openlattice.chronicle.constants.CustomMediaType
import com.openlattice.chronicle.converters.PostgresDownloadCsvHttpMessageConverter
import com.openlattice.chronicle.converters.PostgresDownloadJsonHttpMessageConverter
import com.openlattice.chronicle.converters.PostgresDownloadWrapper
import com.openlattice.chronicle.converters.TimeUseDiaryDownloadCsvHttpMessageConverter
import com.openlattice.chronicle.converters.TimeUseDiaryPostgresDownloadWrapper
import com.openlattice.chronicle.converters.YamlHttpMessageConverter
import com.openlattice.chronicle.services.timeusediary.TimeUseDiaryService
import com.openlattice.chronicle.timeusediary.TimeUseDiaryDownloadDataType
import com.openlattice.chronicle.storage.PinnedPlatformConnection
import com.openlattice.chronicle.storage.ResolvedStorage
import com.openlattice.chronicle.storage.StorageResolver
import com.openlattice.chronicle.study.ParticipantDataType
import com.zaxxer.hikari.HikariDataSource
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.mockito.kotlin.mock
import org.mockito.kotlin.whenever
import org.springframework.http.MediaType
import org.springframework.mock.http.MockHttpOutputMessage
import java.nio.file.Files
import java.nio.file.Path
import java.nio.file.StandardOpenOption
import java.time.OffsetDateTime
import java.time.ZoneOffset
import java.util.UUID

/** Compile only against the December 12 source archive. See storage-preprocessing.md. */
class StorageExportTransitionTest {
    private val study = UUID.fromString("00000000-0000-4000-8000-000000000001")
    private val sessionStart = OffsetDateTime.parse("2026-01-01T01:04:59Z")
    private val mapper = ObjectMappers.newJsonMapper()
    private val csv = PostgresDownloadCsvHttpMessageConverter()
    private val json = PostgresDownloadJsonHttpMessageConverter(mapper)

    @Test fun archivedDownloads() {
        val root = Path.of(System.getenv("STORAGE_EXPORT_DIR"))
        require(root.isAbsolute)
        Files.createDirectory(root)
        val files = exports(System.getenv("STORAGE_V17_PORT").toInt())
        assertEquals(79, files.size)
        for ((name, bytes) in files) Files.write(root.resolve(name), bytes, StandardOpenOption.CREATE_NEW)
    }

    private fun jsonBytes(rows: PostgresDownloadWrapper, expected: Int): ByteArray {
        val body = MockHttpOutputMessage()
        json.write(rows, rows.javaClass, MediaType.APPLICATION_JSON, body)
        val data = mapper.readTree(body.bodyAsBytes)
        assertTrue(data.isArray)
        assertEquals(expected, data.size())
        return body.bodyAsBytes
    }

    private fun csvBytes(rows: PostgresDownloadWrapper): ByteArray {
        val text = MockHttpOutputMessage()
        csv.write(rows, rows.javaClass, CustomMediaType.TEXT_CSV, text)
        return text.bodyAsBytes
    }

    private fun exports(port: Int) = HikariDataSource().use { pool ->
        pool.jdbcUrl = "jdbc:postgresql://127.0.0.1:$port/chronicle_migration_test"
        pool.username = "testuser"
        pool.password = System.getenv("POSTGRES_PASSWORD")
        pool.maximumPoolSize = 1
        pool.connection.use { connection ->
            connection.autoCommit = false
            try {
                connection.createStatement().use { sql ->
                    sql.execute("SET LOCAL ROLE chronicle_app")
                    sql.execute("SET LOCAL app.is_admin = 'false'")
                    sql.execute("SET LOCAL app.authorized_studies = '$study'")
                    PinnedPlatformConnection.pinning(pool, connection) {
                        val source = PinnedPlatformConnection.resolve(pool)
                        val resolver = mock<StorageResolver>()
                        whenever(resolver.getPlatformStorage()).thenReturn(source)
                        whenever(resolver.getPlatformReadStorage()).thenReturn(source)
                        whenever(resolver.resolveAndGetFlavor(study)).thenReturn(ResolvedStorage(PostgresFlavor.VANILLA, source))
                        val downloads = DataDownloadService(resolver)
                        val result = linkedMapOf<String, ByteArray>()
                        for (type in ParticipantDataType.entries) {
                            val rows = download(downloads, type, setOf("fixture"))
                            val expected = when (type) {
                                ParticipantDataType.AndroidUsageEvents -> 4
                                ParticipantDataType.AndroidSensor -> 3
                                ParticipantDataType.AndroidBattery -> 3
                                ParticipantDataType.AppUsageSurvey -> 2
                                else -> 1
                            }
                            result["$type.json"] = jsonBytes(rows, expected)
                            result["$type.csv"] = csvBytes(rows)
                            result["$type.v2.json"] = jsonBytes(download(downloads, type, setOf("fixture"), typed = true), expected)
                            assertFalse(download(downloads, type, setOf("other")).iterator().hasNext())
                        }
                        questionnaireAndDiaries(resolver, downloads, result)
                        result["AndroidUsageEvents.session.csv"] = usageSession(downloads)
                        result
                    }
                }
            } finally {
                connection.rollback()
            }
        }
    }

    private fun questionnaireAndDiaries(
        resolver: StorageResolver, downloads: DataDownloadService, result: MutableMap<String, ByteArray>,
    ) {
        val responses = downloads.getQuestionnaireResponses(study,
            UUID.fromString("00000000-0000-4000-8000-000000000041")) as PostgresDownloadWrapper
        result["QuestionnaireResponses.json"] = jsonBytes(responses, 1)
        result["QuestionnaireResponses.csv"] = csvBytes(responses)
        val yaml = MockHttpOutputMessage()
        YamlHttpMessageConverter().write(responses, responses.javaClass, CustomMediaType.TEXT_YAML, yaml)
        result["QuestionnaireResponses.yaml"] = yaml.bodyAsBytes

        val source = resolver.getPlatformReadStorage()
        whenever(resolver.getPlatformReadStorage(PostgresFlavor.VANILLA)).thenReturn(source)
        val diaries = TimeUseDiaryService(resolver, mock(), mock())
        val start = OffsetDateTime.parse("2025-12-31T00:00Z")
        for (type in TimeUseDiaryDownloadDataType.entries) {
            val rows = diaries.getStudyTUDSubmissions(study, setOf("fixture"), type,
                start, start.plusDays(3)) as TimeUseDiaryPostgresDownloadWrapper
            assertEquals(type.name, 1, rows.flatten().size)
            val output = MockHttpOutputMessage()
            TimeUseDiaryDownloadCsvHttpMessageConverter().write(rows, rows.javaClass, CustomMediaType.TEXT_CSV, output)
            result["TimeUseDiary_$type.csv"] = output.bodyAsBytes
        }
    }

    private fun usageSession(downloads: DataDownloadService): ByteArray {
        val rows = downloads.getParticipantsUsageEventsData(study, setOf("fixture"), sessionStart,
            sessionStart.plusSeconds(63)) as PostgresDownloadWrapper
        return csvBytes(rows)
    }

    private fun download(service: DataDownloadService, type: ParticipantDataType, people: Set<String>, typed: Boolean = false): PostgresDownloadWrapper {
        val start = OffsetDateTime.parse("2025-12-31T00:00Z")
        val end = start.plusDays(3)
        return when (type) {
            ParticipantDataType.AndroidUsageEvents -> service.getParticipantsUsageEventsData(study, people, start, sessionStart, typed = typed)
            ParticipantDataType.AndroidUploadDiagnostics -> service.getParticipantsUploadDiagnosticsData(study, people, start, end, ZoneOffset.UTC, typed)
            ParticipantDataType.AndroidSensor -> service.getParticipantsAndroidSensorData(study, people, start, end, typed = typed)
            ParticipantDataType.AppUsageSurvey -> service.getParticipantsAppUsageSurveyData(study, people, start, end, ZoneOffset.UTC, typed)
            else -> service.getParticipantsCollectionData(study, people, type, start, end, typed)
        } as PostgresDownloadWrapper
    }
}

// Fixtures for `semgrep --test --config cwe-comprehensive.yaml cwe-comprehensive.kt`.
class StackTraceFixtures {
    fun leak(failure: Exception, body: MutableMap<String, Any>) {
        // ruleid: chronicle-stacktrace-in-response
        body["trace"] = failure.getStackTrace()
    }

    fun sanitize(failure: Exception): IllegalStateException {
        val sanitized = IllegalStateException("failed")
        // ok: chronicle-stacktrace-in-response
        sanitized.setStackTrace(failure.getStackTrace())
        return sanitized
    }
}

class LogInjectionFixtures {
    fun log(logger: org.slf4j.Logger, userId: String) {
        // ruleid: chronicle-log-injection
        logger.info("selected by " + userId)
    }

    fun migrate(db: androidx.sqlite.db.SupportSQLiteDatabase) {
        // ok: chronicle-log-injection
        db.execSQL("UPDATE `userQueue` SET seq = 0 " + "WHERE `userQueue`.seq IS NULL")
    }
}

class ControllerFixtures {
    // ruleid: chronicle-unvalidated-list-request-body
    fun missing(@RequestBody @Size(max = MAX_UPLOAD_ROWS) data: List<Row>, other: List<@Valid Row>): OK { return OK }

    // ruleid: chronicle-unvalidated-list-request-body
    fun minimum(@RequestBody @Size(min = 1) data: List<@Valid Row>): OK { return OK }

    // ok: chronicle-unvalidated-list-request-body
    fun upload(@RequestBody @Size(max = MAX_UPLOAD_ROWS) data: List<@Valid Row>): OK { return OK }

    // ok: chronicle-unvalidated-list-request-body
    fun survey(@RequestBody @Size(max = 10_000) data: List<@Valid Row>): OK { return OK }
}

class UploadFixtures {
    // ruleid: chronicle-upload-unbounded-batch
    fun missingGuard(rows: List<Row>): Int {
        require(rows.isNotEmpty())
        return persist(rows)
    }

    // ruleid: chronicle-upload-unbounded-batch
    fun constant(rows: List<Row>): Int {
        requireUploadBatchSize(1)
        return persist(rows)
    }

    // ok: chronicle-upload-unbounded-batch
    fun count(rows: List<IngestRow>, sent: Int = rows.size): Int {
        requireUploadBatchSize(sent)
        return persist(rows)
    }

    // ruleid: chronicle-upload-unbounded-batch
    fun write(rows: List<IngestRow>, sent: Int = rows.size): Int {
        requireUploadRow(rows.isNotEmpty())
        return persist(rows)
    }

    // ruleid: chronicle-upload-unbounded-batch
    private fun validate(envelope: ScreenTimeUsageEnvelope) {
        require(envelope.records.isNotEmpty())
    }

    // ruleid: chronicle-upload-unbounded-batch
    internal fun StorageIngest.wrongCount(data: List<IosBatteryEvent>): Int {
        return write(19, "battery", "readings", data, sent = 1)
    }

    // ok: chronicle-upload-unbounded-batch
    internal fun StorageIngest.battery(data: List<IosBatteryEvent>): Int {
        return write(19, "battery", "readings", data, sent = data.size)
    }

    // ok: chronicle-upload-unbounded-batch
    internal fun StorageIngest.screenTime(envelope: ScreenTimeUsageEnvelope): Int {
        return write(3, "screen", "captures", envelope.records.map { row -> row.toRow() })
    }

    // ok: chronicle-upload-unbounded-batch
    fun guarded(data: List<Row>): Int {
        requireUploadBatchSize(data.size)
        return persist(data)
    }
}

class SensorFixtures {
    private fun fingerprint(ids: List<String>) =
        // ok: chronicle-uuid-from-string
        UUID.nameUUIDFromBytes(ids.sorted().joinToString(",").toByteArray()).toString()

    fun token(ids: List<String>) =
        // ruleid: chronicle-uuid-from-string
        UUID.nameUUIDFromBytes(ids.sorted().joinToString(",").toByteArray()).toString()

    // ok: chronicle-uuid-from-string
    val sampleId: String = capture.historicalIds?.get(index) ?: UUID.nameUUIDFromBytes(
        ByteBuffer.allocate(32).putLong(capture.device.mostSignificantBits).putLong(capture.device.leastSignificantBits)
            .putInt(burst.sourceId).putLong(burst.captureSeq).putInt(burst.position(index)).array()
    ).toString()

    // ruleid: chronicle-uuid-from-string
    val accessToken = UUID.nameUUIDFromBytes(userInput.toByteArray())
}

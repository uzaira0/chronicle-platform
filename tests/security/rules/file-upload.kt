// Kotlin fixtures cover request element validation and the installed native library.
class BodyFixtures {
    // ruleid: chronicle-missing-request-body-validation-kotlin
    fun noCascade(@RequestBody @Size(max = MAX_UPLOAD_ROWS) rows: List<Row>): Int { return rows.size }

    // ruleid: chronicle-missing-request-body-validation-kotlin
    fun wrongList(@RequestBody @Size(max = 10_000) rows: List<Row>, other: List<@Valid Row>): Int { return 0 }

    // ruleid: chronicle-missing-request-body-validation-kotlin
    fun noMaximum(@RequestBody @Size(min = 1) rows: List<@Valid Row>): Int { return rows.size }

    // ok: chronicle-missing-request-body-validation-kotlin
    fun validRows(@RequestBody @Size(max = MAX_UPLOAD_ROWS) rows: List<@Valid Row>): Int { return rows.size }

    // ok: chronicle-missing-request-body-validation-kotlin
    fun validResponses(@RequestBody @Size(max = 10_000) rows: List<@Valid Row>): Int { return rows.size }
}

class NativeLibraryFixtures {
    init {
        val jar = File(javaClass.protectionDomain.codeSource.location.toURI())
        // ok: chronicle-unsafe-file-path-kotlin
        val library = File(jar.parentFile, System.mapLibraryName("chronicle_sensor"))
        System.load(library.absolutePath)
    }

    fun anotherName(request: String) {
        val jar = File(javaClass.protectionDomain.codeSource.location.toURI())
        // ruleid: chronicle-unsafe-file-path-kotlin
        val library = File(jar.parentFile, System.mapLibraryName(request))
    }

    fun anotherParent(jar: File) {
        // ruleid: chronicle-unsafe-file-path-kotlin
        val library = File(jar.parentFile, System.mapLibraryName("chronicle_sensor"))
    }
}

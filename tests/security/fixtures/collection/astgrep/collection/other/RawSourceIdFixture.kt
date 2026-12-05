// Positive fixture for collection-source-id-no-raw-string (catalog #2).
// A raw collection-source id string literal in collection code instead of a generated source enum constant.
package fixtures
fun bad() {
    val sourceId = "android_usage_events" // VIOLATION: raw string, not AndroidCollectionSource.USAGE_EVENTS.id
    println(sourceId)
}

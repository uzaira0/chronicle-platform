
#if CHRONICLE_RESEARCH
extension ResearchUploaderTests {
    func testOfflineBatteryPeerDoesNotRepeatHealthyDeliveries() async throws {
        fixture.enroll()
        targets.append(try target("b"))
        fake.answer = { request in
            request.url.host == "b.example.org" ? .failed(.delivery(.serverBusy), "HTTP 503")
                : .receipt(.init(acceptedIds: request.ids, discardedIds: [], settingsVersion: 3))
        }
        var rows: [BatteryRow] = []
        for step in 0..<3 {
            let row = batteryRow(TimeInterval(step))
            rows.append(row)
            try battery.append([row], context: contextA)
            let outcome = await upload()
            XCTAssertEqual(outcome, .sent(confirmed: 0, setAside: 0, issue: .delivery(.serverBusy)))
            XCTAssertEqual(try battery.rows(), rows)
            XCTAssertNil(try battery.journal.releaseOne(optional: [:]))
            XCTAssertEqual(fake.requests.filter { $0.url.host == "a.example.org" }.flatMap(\.ids), rows.map(\.recordId))
            XCTAssertEqual(fake.requests.filter { $0.url.host == "b.example.org" }.last?.ids, rows.map(\.recordId))
        }
        let sent = fake.requests.count
        fake.answer = { .receipt(.init(acceptedIds: $0.ids, discardedIds: [], settingsVersion: 3)) }
        let recovered = await upload()
        XCTAssertEqual(recovered, .sent(confirmed: rows.count, setAside: 0))
        XCTAssertEqual(try battery.quarantinedCount(), 0)
        XCTAssertEqual(fake.requests.dropFirst(sent).map(\.url.host), ["b.example.org"])
        XCTAssertEqual(fake.requests.last?.ids, rows.map(\.recordId))
        XCTAssertTrue(try battery.rows().isEmpty)
    }
}
#endif

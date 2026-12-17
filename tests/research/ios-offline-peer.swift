
extension ScreenTimeUploadCoordinatorTests {
    func testOfflinePeerRetainsOriginalAcrossPressureAndRestart() throws {
        var targets = makeUploadTargets(studyId: UUID().uuidString)
        for i in targets.indices { targets[i].screenTimeSchemaVersion = 2 }
        saveTargetsWithCredentials(targets)
        let row = makeScreenTimeRecord()
        let peers = Set(targets.map(\.screenTimeScope))
        try store.append(records: [row], destinations: peers)
        let healthy = targets[0], missing = targets[1]
        let transport = MockScreenTimeUploadTransport(results: [
            healthy.baseURL: .backedUp(try backupMark("1", at: healthy.screenTimeScope)),
            missing.baseURL: .failure("network unavailable")
        ])
        for attempt in 1...3 {
            let done = expectation(description: "missing peer reported")
            ScreenTimeUploadCoordinator.uploadPending(store: store, transport: transport) { _ in
                XCTFail("offline destination was counted as delivered")
                done.fulfill()
            } onError: { error in
                XCTAssertEqual(error.kind, .deliveryFailed)
                XCTAssertTrue(error.message.contains("network unavailable"))
                done.fulfill()
            }
            wait(for: [done], timeout: 5)
            XCTAssertEqual(transport.history.filter { $0.deviceId == healthy.deviceId }.flatMap(\.records), [row])
            XCTAssertEqual(transport.history.filter { $0.deviceId == missing.deviceId }.map(\.records),
                           Array(repeating: [row], count: attempt))
            XCTAssertEqual(transport.history.count, attempt + 1)
            store = ScreenTimeUsageStore(fileURL: storeURL)
            XCTAssertNil(try store.journal.releaseOne(optional: [:]))
            XCTAssertEqual(try store.readRecords(), [row])
            let proof = try XCTUnwrap(store.prepareUploadRecords().progress[row.id])
            XCTAssertEqual(proof.required, peers)
            XCTAssertEqual(proof.outcomes[healthy.screenTimeScope], .confirmed)
            if attempt == 1 {
                var late = UploadServerTarget(id: "late", name: "Later study", baseURL: "http://127.0.0.1:19998",
                    participantId: "participant", studyId: UUID().uuidString, deviceId: "late", enabled: true, isPrimary: false)
                late.screenTimeSchemaVersion = 2
                saveTargetsWithCredentials(targets + [late])
                XCTAssertTrue(UploadServerStore.enabled().contains { $0.id == late.id })
            }
        }
        let full = storeURL.deletingLastPathComponent().appendingPathComponent("simulate-full")
        let next = makeScreenTimeRecord(appName: "Mail")
        try Data().write(to: full)
        XCTAssertThrowsError(try store.append(records: [next], destinations: peers)) {
            XCTAssertEqual(($0 as? CocoaError)?.code, .fileWriteOutOfSpace)
        }
        try FileManager.default.removeItem(at: full)
        store = ScreenTimeUsageStore(fileURL: storeURL)
        XCTAssertEqual(try store.readRecords(), [row])
        for peer in peers {
            let report = try store.journal.diagnostics(at: peer)
            XCTAssertTrue(report.events.contains { $0.issueCode == "COLLECTION_PAUSED_STORAGE" })
            XCTAssertTrue(report.lossCounts.isEmpty)
        }
        let recovered = MockScreenTimeUploadTransport(results: [
            missing.baseURL: .backedUp(try backupMark("1", at: missing.screenTimeScope))
        ])
        XCTAssertEqual(upload(recovered)?.uploadedCount, 1)
        XCTAssertEqual(recovered.history.map(\.deviceId), [missing.deviceId])
        XCTAssertEqual(recovered.history.map(\.records), [[row]])
        XCTAssertEqual(try store.journal.held(.screenTime), [row.id])
        XCTAssertEqual(try store.journal.releaseOne(optional: [:]), row.id)
        XCTAssertNil(try store.journal.releaseOne(optional: [:]))
        try store.append(records: [next], destinations: peers)
        XCTAssertEqual(try store.readRecords(), [next])
    }
}

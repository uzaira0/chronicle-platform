
// Appended to ScreenTimeUsageStoreTests.swift in a disposable checkout by ios-hold-matrix.sh.
extension QueueJournalTests {
    func testTwoPeerRetentionMatrix() throws {
        // A backup boundary must strictly exceed the mark, including at the low-word rollover.
        let updates = [
            (nil as String?, "covered", "held"),
            ("0/FFFFFFFE", "covered", "held"),
            ("0/FFFFFFFF", "covered", "held"),
            ("1/0", "covered", "covered"),
            ("0/FFFFFFFF", "accepted", "released"),
            ("1/0", "accepted", "covered")
        ]
        let receipt = try reply("0/FFFFFFFF")
        var cases = 0
        for left in updates {
            for right in updates {
                for beforeSettlement in [false, true] {
                    for reverse in [false, true] {
                        let path = directory.appendingPathComponent(String(cases))
                        let row = QueueJournal.Row(id: UUID(), captured: Date(timeIntervalSince1970: 1), bytes: Data([1]))
                        let journal = QueueJournal(directory: path)
                        try journal.observe(receipt, at: a, upload: true)
                        try journal.observe(receipt, at: b, upload: true)
                        let delivery = [(row, [a: receipt, b: receipt])]
                        let steps = reverse ? [(b, right), (a, left)] : [(a, left), (b, right)]
                        let label = "case \(cases) \(left) \(right) early=\(beforeSettlement) reversed=\(reverse)"
                        if !beforeSettlement { try journal.settle(delivery, source: .battery) }
                        for (peer, update) in steps {
                            try journal.observe(reply(through: update.0, hold: update.1), at: peer)
                        }
                        if beforeSettlement { try journal.settle(delivery, source: .battery) }
                        let held = left.2 == "held" || right.2 == "held"
                        func check(_ queue: QueueJournal, afterPressure: Bool = false) throws {
                            XCTAssertEqual(try queue.held(.battery), held && !afterPressure ? [row.id] : [], label)
                            for (peer, update) in steps {
                                let report = try queue.diagnostics(at: peer)
                                let released = update.2 == "released" || (afterPressure && update.2 == "held")
                                XCTAssertEqual(report.lossCounts.map(\.lossCount), released ? [1] : [], label)
                                XCTAssertEqual(report.lossCounts.map(\.reason), released ? ["released_unconfirmed"] : [], label)
                                let spans = report.releaseSpans ?? []
                                XCTAssertEqual(spans.map(\.rowCount), released ? [1] : [], label)
                                XCTAssertEqual(spans.map(\.acceptMark), released ? ["0/FFFFFFFF"] : [], label)
                            }
                        }
                        try check(journal)
                        let reopened = QueueJournal(directory: path)
                        // Duplicate statuses and a delayed lower boundary cannot undo a release.
                        for (peer, update) in steps {
                            try reopened.observe(reply(through: update.0, hold: update.1), at: peer)
                            try reopened.observe(reply(through: "0/1"), at: peer)
                        }
                        try check(reopened)
                        XCTAssertEqual(try reopened.releaseOne(optional: [:]), held ? row.id : nil, label)
                        XCTAssertNil(try reopened.releaseOne(optional: [:]), label)
                        try check(QueueJournal(directory: path), afterPressure: true)
                        cases += 1
                    }
                }
            }
        }
        XCTAssertEqual(cases, 144)
    }
}

extension QueueJournalTests {
    func testRestoreResendsExactlyTheUncoveredPeers() throws {
        let mark = try reply("FFFFFFFF/FFFFFFFE")
        let newMark = try reply("0/2", timeline: "2")
        for covered in [Set<ScreenTimeUploadScope>(), [a], [b], [a, b]] {
            for peers in [[a, b], [b, a]] {
                let path = directory.appendingPathComponent(UUID().uuidString)
                let row = QueueJournal.Row(id: UUID(), captured: Date(timeIntervalSince1970: 1), bytes: Data("original".utf8))
                let journal = QueueJournal(directory: path)
                for peer in peers { try journal.observe(mark, at: peer, upload: true) }
                try journal.settle([(row, [a: mark, b: mark])], source: .screenTime)
                for peer in peers {
                    let boundary = covered.contains(peer) ? "FFFFFFFF/FFFFFFFF" : "FFFFFFFF/FFFFFFFE"
                    try journal.observe(reply(through: boundary), at: peer)
                }
                let expected = Set(peers).subtracting(covered)
                for peer in peers {
                    try journal.observe(reply(through: "0/1", timeline: "2"), at: peer)
                    XCTAssertThrowsError(try journal.observe(reply(through: "FFFFFFFF/FFFFFFFF", hold: "accepted"), at: peer))
                }
                let reopened = QueueJournal(directory: path)
                XCTAssertTrue(try reopened.released().isEmpty)
                XCTAssertNil(try reopened.releaseOne(optional: [:]))
                let pending = try reopened.pending(.screenTime)
                XCTAssertEqual(pending.map(\.bytes), expected.isEmpty ? [] : [row.bytes])
                if expected.isEmpty { continue }
                try reopened.saved([row.id], source: .screenTime)
                XCTAssertEqual(try reopened.destinations(.screenTime)[row.id], expected)
                let retries = Dictionary(uniqueKeysWithValues: expected.map { ($0, newMark) })
                try reopened.settle([(row, retries)], source: .screenTime)
                for peer in expected {
                    XCTAssertEqual(try reopened.held(.screenTime), [row.id])
                    try reopened.observe(reply(through: "0/3", timeline: "2"), at: peer)
                }
                XCTAssertTrue(try reopened.held(.screenTime).isEmpty)
                XCTAssertTrue(try reopened.released().isEmpty)
            }
        }
    }
}

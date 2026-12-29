# Chronicle LinkML Ontology

`chronicle.linkml.yaml` is the seed schema for moving Chronicle toward a
single source of truth for shared contracts.

The current codebase still has Kotlin/Swift/TypeScript/Android constants and
configuration classes that predate this schema. The first generator now emits:

- `docs/generated/chronicle-contracts.md`
- [Storage delivery contracts](../docs/generated/storage-state-graph.md)
- `chronicle-web/src/modern/generated/chronicle-contracts.ts`
- `deploy/cue/chronicle_contracts.gen.cue`
- `generated/domain-contracts/chronicle-domain-contracts.json`

The security guardrail compares high-risk Kotlin enums against this LinkML file
and fails if generated artifacts are stale, so new values cannot drift silently.

Authoritative migration rule:

- edit LinkML first for cross-platform/domain concepts
- regenerate downstream artifacts with `scripts/generate-chronicle-contracts.py`
- do not hand-edit generated artifacts
- keep deployment-specific secrets and environment values outside LinkML

## Follow a storage change

Run these commands from the checkout you want to examine with PyYAML and
the repository version of ast-grep on PATH. The explorer prints a local URL.
Every search, filter change, endpoint selection and CLI query scans the working
tree again. Press Enter to repeat a search after editing code.

```sh
python3 scripts/generate-chronicle-contracts.py --serve
python3 scripts/generate-chronicle-contracts.py --graph studies --direction downstream
python3 scripts/generate-chronicle-contracts.py --graph StudySnapshotRepository.settingsRevision --direction upstream
python3 scripts/generate-chronicle-contracts.py --graph Android.SharedPreferences.applied_operational_modules
python3 scripts/generate-chronicle-contracts.py --graph iOS.Keychain.UploadServerCredentialStore.service
```

Use an exact endpoint name with `--graph`. Without a name the command prints all
current edges as JSON. Add `--transitive` to follow reachable nodes. Upstream
and downstream walks stop at unresolved links. The explorer searches by text
and lets you select a node to see its direct neighbors. Source links point to
the file and line read during the scan. Failed scans clear the results.

A read points from a store to a consumer. A write points from an operation to
a store. LinkML and OpenAPI describe declared delivery routes and exports.
The scan covers SQL in server Kotlin and PostgreSQL migrations, mobile SQL
and Room, SharedPreferences, UserDefaults, Keychain, dashboard web storage,
and direct Python operator file access. It considers possible paths across
builds. Runtime branches, dynamic selectors, indirect calls and aliases can
remain unresolved or escape detection. A missing mobile checkout is flagged.
A missing server schema or failed scanner stops the query.

Keep test expectations and the [acceptance inventory](../docs/handoff/storage-acceptance.tsv)
independent. Static relationships do not prove an upload or restore succeeded.
The [earlier verification record](../docs/handoff/storage-2026-12-13.md)
describes the build tested at the time.

```sh
python3 scripts/generate-chronicle-contracts.py --check
python3 tests/security/test_storage_graph.py
python3 tests/security/test_mobile_storage_dependencies.py
node tests/security/storage-state-graph.mjs
```

The browser check uses the web project's Playwright and Chromium installation.
The existing contract check validates the generated delivery table separately.
No graph regeneration is required for a source edit.

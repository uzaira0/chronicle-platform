# Chronicle LinkML Ontology

`chronicle.linkml.yaml` is the seed schema for moving Chronicle toward a
single source of truth for shared contracts.

The current codebase still has Kotlin/Swift/TypeScript/Android constants and
configuration classes that predate this schema. The first generator now emits:

- `docs/generated/chronicle-contracts.md`
- [Interactive storage state graph](../docs/generated/storage-state-graph.html) and [Markdown reference](../docs/generated/storage-state-graph.md)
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

Start at the entry point or background job. Follow the state it reads, the
condition for each write, the visible result and the retry after interruption.
Update [the transition catalog](storage-transitions.json) and the associated
regression test together. Each edge names a unique source anchor and either a
check or an explicit gap. The generator also joins collection sources to API
operations, registered fixtures, server handlers, tables and export names.

From the full root checkout, regenerate with `python3 scripts/generate-chronicle-contracts.py`
and run `python3 scripts/generate-chronicle-contracts.py --check`. Record actual
outcomes and untested paths in the [verification record](../docs/handoff/storage-2026-12-13.md).
The generated graph checks declared relationships. It cannot establish that a
client sent the expected bytes or a restored installation reproduced them.

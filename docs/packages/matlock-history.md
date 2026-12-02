# matlock-history

Tier 1 storage for content-addressed raw snapshots and append-only mutation and
observation events. The package exports `HistoryStore`, `HistoryEvent`,
`HistoryQuery`, and the history-specific error types from `matlock_history`.
Its only Matlock dependency is Tier 0 `matlock-models`; storage uses the
standard library and does not import the vault filesystem, database, vault, or
ingest packages.

The CLI configures the store at `<state.dir>/history`. Snapshot blobs are
addressed and verified by SHA-256; events are stored in dated NDJSON logs.
Directories use mode `0700` and files mode `0600`. The store rejects unsafe
paths, symlinks, non-private permissions, invalid records, and blob/hash
mismatches.

Document writes through the local CLI are recorded with source `cli`; MCP
writes continue to use `mcp`. History queries can filter by either source.
Old records remain readable, but older binaries may reject `cli` records.

Retention is manual: `compact-prune` compacts closed daily logs and prunes
eligible snapshots according to the configured age and per-path version
floors. It leaves the active daily log untouched and supports `--dry-run`.
History data contains sensitive raw document content; see
[security and privacy](../security-and-privacy.md).

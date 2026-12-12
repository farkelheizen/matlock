# Architecture

Markdown files are authoritative; SQLite is a derived, rebuildable index.
Ingestion inventories the vault, parses and chunks changed files, and replaces
index state. For search and document reads, the vault checks the index's
processing fingerprint and the live file hash. Remote access also requires
authorization; explicitly trusted local mode bypasses it. Scan-backed
disclosure rules are optional.

Writes publish files atomically, but indexing and scanning are separate:
new or changed content can remain unavailable until indexing, and any required
scanning, catch up.

Embedding is optional. Explicit FTS-only mode uses the existing FTS5 search
path without constructing an embedding model or tokenizer; hybrid requests
report that fallback rather than claiming semantic matching. The database
validates its configured index mode and embedding identity before writes.
Incompatible mode/model/dimension changes use a separately initialized and
ingested database, preserving the existing index.

The diagram shows direct Matlock dependencies. Names after arrows are
abbreviated: `db`, `fs`, `text`, `auth`, and `history` mean the corresponding
`matlock-` packages.

```text
Tier 4  Entry point  +----------------------------------------+
                     | matlock-cli: composes all packages     |
                     +----------------------------------------+

Tier 3  Workers      +--------------------+  +-----------------+
        and adapter  | matlock-ingest     |  | matlock-scan    |
                     | -> db, fs, text,   |  | -> db           |
                     |    history         |  |                 |
                     +--------------------+  +-----------------+

                     +--------------------+
                     | matlock-mcp        |
                     | -> auth            |
                     +---------+----------+
                               |
                               v
Tier 2  Service      +--------------------+
                     | matlock-vault      |
                     | -> auth, db, fs,   |
                     |    text, history   |
                     +--------------------+

Tier 1  Infrastructure
                     +------------+ +------------+ +--------------+
                     | matlock-db | | matlock-fs | | matlock-text |
                     +------------+ +------------+ +--------------+
                     +--------------+ +-------------------+
                     | matlock-auth | | matlock-history   |
                     +--------------+ +-------------------+

Tier 0  Shared types +----------------+
                     | matlock-models |
                     +----------------+
```

Every package in tiers 1 through 4 also depends on `matlock-models`. Ingest and
scan do not depend on each other. MCP delegates search and document operations
to vault; it does not access DB or the filesystem directly.

`matlock-history` stores private, content-addressed raw snapshots and append-only
mutation/ingest events outside the vault. Vault mutations capture pre-images;
ingest records observed changes. Restore is coordinated by the CLI so the
restored bytes can be re-indexed without a vault-to-ingest dependency. History
is a local operator facility, not an MCP tool.

The [package index](packages/README.md) lists each distribution's
responsibilities.

SQLite is the implemented backend; PostgreSQL is not implemented. Keyword-only
indexing uses the lightweight tokenizer and does not require embedding or a
local LLM. Embedding support is an optional extra. Hooks are loaded by the CLI
and injected into services, not discovered implicitly by core packages.

Optional extraction hooks receive the shared Markdown AST and return typed
records. The ingestion worker hands those records to the database repository,
which atomically publishes current references with the indexed document and
retains old extraction versions for reuse. Hooks do not receive SQL access from
Matlock. Cached data remains sensitive and requires explicit retention care.

See [security and privacy](security-and-privacy.md) for the limits of
freshness, authorization, and scanning.

# Architecture

Markdown files are authoritative; SQLite is a derived, rebuildable index.
Ingestion inventories the vault, parses and chunks changed files, and replaces
index state. The vault service combines index candidates with live filesystem
hashes, authorization, and optional disclosure rules before returning data.
Writes publish files atomically, but indexing and scanning are separate:
new or changed content can remain unavailable until they catch up.

```text
matlock-cli (composition and configuration)
  -> matlock-mcp -> matlock-vault (search and document operations)
  -> matlock-ingest
  -> matlock-scan
matlock-vault, matlock-ingest, and matlock-scan use the infrastructure
packages as needed: matlock-auth, matlock-db, matlock-fs, matlock-text
  -> matlock-models
```

The diagram is a simplified flow, not a complete import graph. Ingest and scan
do not depend on each other; MCP talks to the vault rather than directly to
SQLite or the filesystem. The [package index](packages/README.md) lists each
distribution's responsibilities.

SQLite is the implemented backend; PostgreSQL is not implemented. Keyword-only
indexing uses the lightweight tokenizer and does not require embedding or a
local LLM. Embedding support is an optional extra. Hooks are loaded by the CLI
and injected into services, not discovered implicitly by core packages.

See [security and privacy](security-and-privacy.md) for the limits of
freshness, authorization, and scanning.

# Architecture

Markdown files are authoritative; SQLite is a derived, rebuildable index.
Ingestion inventories the vault, parses and chunks changed files, and replaces
index state. The vault service combines index candidates with live filesystem
hashes, authorization, and optional disclosure rules before returning data.
Writes publish files atomically, but indexing and scanning are separate:
new or changed content can remain unavailable until they catch up.

```text
                                     +---------------+
Tier 4  Entry point                  |  matlock-cli  |
                                     +-------+-------+
                                             | composes
                          +------------------+-----------------+
                          v                  v                 v
Tier 3  Workers   +----------------+  +--------------+  +-------------+
        and       | matlock-ingest |  | matlock-scan |  | matlock-mcp |
        adapter   +-------+--------+  +------+-------+  +------+------+
                          |                  |                 |
                          |                  |                 v
Tier 2  Service           |                  |         +---------------+
                          |                  |         | matlock-vault |
                          |                  |         +-------+-------+
                          |                  |                 |
                          +------------------+-----------------+
                                             | uses infrastructure
                                             v
Tier 1  Infrastructure  +------------+  +------------+  +--------------+
                        | matlock-db |  | matlock-fs |  | matlock-text |
                        +------------+  +------------+  +--------------+
                                      +--------------+
                                      | matlock-auth |
                                      +--------------+
                                             |
                                             v
Tier 0  Shared types                   +----------------+
                                       | matlock-models |
                                       +----------------+
```

The diagram groups infrastructure rather than showing every dependency:

- Ingest uses DB, filesystem, and text; scan uses DB. They do not depend on
  each other.
- MCP uses auth and delegates search and document operations to vault; it does
  not access DB or the filesystem directly.
- Vault uses auth, DB, filesystem, and text. The CLI composes all packages, and
  shared models are used across the tiers.

The [package index](packages/README.md) lists each distribution's
responsibilities.

SQLite is the implemented backend; PostgreSQL is not implemented. Keyword-only
indexing uses the lightweight tokenizer and does not require embedding or a
local LLM. Embedding support is an optional extra. Hooks are loaded by the CLI
and injected into services, not discovered implicitly by core packages.

See [security and privacy](security-and-privacy.md) for the limits of
freshness, authorization, and scanning.

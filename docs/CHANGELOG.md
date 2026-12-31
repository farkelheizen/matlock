# Changelog

## Unreleased

- Add opt-in `last_indexed_desc` sorting and indexed timestamps to MCP
  `metadata_search` results while preserving path-ascending defaults and
  cursor compatibility.
- Add private rotating MCP HTTP and tool access logs, request correlation, sanitized
  diagnostics, optional path logging, and actionable invalid-path guidance.
- Late-bind MCP access-event stderr output so service log redirection cannot leave
  successful tool calls writing to a stale stream and reporting `internal_error`.
- Bump all workspace packages and internal dependencies to 3.7.0.
- Add a bounded immutable CommonMark AST API for structured Markdown processing.
- Add typed sub-document extraction hooks, transactional SQLite version caching,
  explicit cleanup, and a header hierarchy example. Existing schema-3 indexes
  require the new explicit `migrate-index` command.

## 3.5.0 (pending release)

- Add explicit FTS-only search mode, preserve legacy implicit embedding enablement, report per-request search metadata, and expose authenticated search capabilities.

## 3.4.0 (pending release)

- Add optional static MCP bearer authentication for bearer-only and combined Google/bearer deployments, with mapped-user authorization, method auditing, loopback TLS, explicit HTTP opt-in, and enforcement of the documented 32-byte token minimum.
- Add a local MCP and concurrent-ingestion demo with fictional bearer-only and OIDC profile examples.

## 3.3.0 (pending release)

- Add client-facing MCP tool descriptions, argument guidance, and advisory read/write annotations.
- Report the installed `matlock-mcp` package version in MCP `serverInfo`.

## 3.2.0 (pending release)

- Add version-checked metadata and body writes as MCP tools and trusted-local CLI commands.
- Attribute new CLI mutations to the `cli` history source; older binaries may not read those records.

## 3.1.0 (pending release)

- Add case-sensitive path-pattern filters to MCP and CLI searches.
- Add an MCP caller guide for path filtering.

## 3.0.0 (pending release)

- Report invalid MCP tool input as `invalid_argument` instead of `internal_error`.
- Avoid repeatedly loading and validating document bodies for each vector-search chunk.
- Avoid repeatedly recomputing vector candidates across pages within a read snapshot.
- Add authenticated `get_distinct_metadata_strings` for complete, bare-array enumeration of distinct string elements in array-valued metadata.
- Fix `get_chunk` to accept the 64-character IDs returned by indexed search.
- Log sanitized OAuth client-registration failure categories without request data.
- Add opt-in, query-redacted rejected redirect diagnostics for private troubleshooting.
- Add `matlock --version` to report the installed CLI version without configuration.
- Add user guides, package references, release and deployment runbooks, and tested fictional offline and simulated MCP demos.
- Set all eleven package versions and internal requirements to the coordinated 3.0.0 release train.
- Add release artifact and lockstep checks, CI, and a manually gated trusted-publishing workflow.
- Add the unified `matlock` CLI with strict TOML/environment/override configuration, guarded index initialization, managed service composition, and config/search/ingest/scan/MCP commands.
- Add `matlock-history` with private content-addressed snapshots, append-only mutation and ingest history, safe restore, manual compaction, and retention-aware pruning.
- Add local `history`, `diff`, `restore`, and `compact-prune` commands, plus a replay-tested offline snapshot-recovery demo.
- Add `matlock-mcp` with verified Google OAuth, bounded loopback HTTP transport, request controls, and vault-backed tools.
- Add vault-owned query embedding for semantic and hybrid search without moving search logic into MCP.
- Add `matlock-scan` with asynchronous content-addressed evaluation, fail-closed scan states, ordered hooks, and bounded namespaced attributes.
- Add `matlock-ingest` with shared one-shot/watch processing, complete-inventory reconciliation, retries, and legacy backfill.
- Add atomic selected-namespace replacement and cursor-paginated scan content enumeration to `matlock-db`.
- Add `matlock-vault` with authorized freshness-aware search, privacy disclosure gates, optimistic CRUD, and request budgets.
- Add path-only ACL preauthorization so vault freshness checks can avoid opening definitively denied files.
- Add the confined `matlock-fs` vault filesystem package with stable snapshots, complete-inventory reporting, atomic publication, and expected-version operations.
- Mark the models, database, filesystem, text, and auth distributions as PEP 561 typed for downstream package checks.
- Add `matlock-text` with strict shared frontmatter parsing, body-preserving serialization, bounded chunking, tokenizer fingerprints, and optional local embeddings.
- Add `matlock-auth` with verified OIDC identity, trusted role mapping, versioned ACLs, and bounded caches.
- Start the Matlock 3 workspace with dependency-free shared domain models.
- Add the SQLite index repository with WAL transactions, schema migration/backfills, vault binding, and deterministic candidate access.

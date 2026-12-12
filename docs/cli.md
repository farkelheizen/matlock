# CLI reference

Run `matlock --version` to show the installed CLI version without a
configuration file, `matlock --help` for available commands, and
`matlock COMMAND --help` for command-specific help.
From the checkout prefix commands with `uv run --locked --all-packages`.
Global options must precede the command:

```sh
matlock --config path/to/matlock.toml --set 'ingest.file_attempts=2' ingest --once
```

`--config` selects a TOML file; repeat `--set SECTION.KEY=TOML_VALUE` for
overrides. Values use TOML syntax, including quotes for strings. See
[configuration precedence](configuration.md#precedence-and-paths).

| Command | Behavior |
| --- | --- |
| `init [--vault-id ID] [--confirm-legacy-index \| --reassign-clone]` | Initialize or validate index binding. Explicit confirmations are only for a verified legacy index or clone. Record the resulting ID in config. |
| `check-config` | Validate settings and configured hook references; emits JSON without opening the index. |
| `migrate-index --confirm` | Migrate a supported legacy index after verifying its vault binding. |
| `ingest --once` | Inventory, reconcile, and index the vault; emits a report. |
| `ingest --watch` | Watch and reconcile continuously; Ctrl-C stops the watcher. |
| `search [QUERY]` | Search locally; defaults to `--mode fts`. |
| `scan [--limit N] [--dry-run]` | Evaluate indexed content; dry-run does not persist scan results. |
| `put-document-metadata PATH --expected-version HASH --format yaml\|json --file FILE` | Shallow-patch metadata of an existing document. |
| `put-document-body PATH (--expected-version HASH \| --create) --file FILE [--literal]` | Replace a body or exclusively create a document. |
| `history [--path PATH] [--from DATE] [--to DATE] [--source SOURCE] [--op OP]` | List local mutation and ingest events as JSON. |
| `diff BEFORE_SHA256 AFTER_SHA256` | Show a text diff between two stored snapshots. |
| `restore PATH SNAPSHOT_SHA256 --confirm` | Restore exact snapshot bytes and re-index the file. Confirmation is required. |
| `compact-prune [--dry-run]` | Compact closed daily logs and prune snapshots outside configured retention floors; dry-run reports without changing history. |
| `prune-sub-documents --min-age-days N [--limit N] (--dry-run \| --confirm)` | Preview or delete a bounded batch of old extraction versions with no current references. |
| `mcp` | Start the configured authenticated MCP server on its loopback origin. |

`search`, `ingest`, `scan`, both document-write commands, `history`, `diff`,
`restore`, `compact-prune`, `migrate-index`, and `prune-sub-documents`
require explicit `auth.trusted_local = true`; `mcp` instead requires remote
auth configuration and rejects trusted-local mode. Initialization is special:
it can run before normal authentication configuration.

Existing schema-3 indexes require `migrate-index --confirm` before normal use.
Back up the index first and stop other writers during the upgrade. Cleanup
requires an age of at least one day and selects by extraction-version creation
time, not by the time it became unreferenced. `--limit` defaults to 100 and
cannot exceed 10,000. Pruning removes cached derived rows, not source files,
history snapshots, or backups; a later revert will extract the data again.

For both writes, `--file -` reads UTF-8 from stdin. Metadata input must be an
explicit YAML or JSON mapping; duplicate keys, aliases, non-string keys,
non-JSON values and configured size/depth violations are rejected. The patch
is top-level shallow: omitted keys remain, nested values are replaced, and
null is stored rather than deleted. A configured trusted merge hook controls
the final result.

The body command normally extracts first-line YAML frontmatter as a metadata
patch. Use `--literal` to preserve an initial `---` as body text; malformed
apparent frontmatter otherwise fails. Body characters and line endings are
preserved, while existing YAML frontmatter may be reserialized.

Updates require the raw-file version returned by a reviewed MCP
`get_document` response; use that response's `version`, not a later blind
lookup. The CLI has no document-read command. Separately hashing a local file
after review cannot prove that the hashed bytes are the ones reviewed if the
file changes in between. On conflict, re-read and review before retrying.
Writes return JSON with `path`, `version`, and `created`; indexing and
optional scans can lag publication. See the [write demo](demos/document-writes.md).

History output includes snapshot SHA-256 values for versions that were actually
stored. Use those hashes with `diff` and `restore`; a content hash alone does
not guarantee that its snapshot is still retained. Restore writes exact raw
bytes and catches the index up before reporting success. If indexing fails
after publication, the CLI reports a partial commit. History is local-only and
is not exposed as an MCP tool. New CLI writes use source `cli`; older Matlock
binaries may reject these newer history records. See the
[snapshot recovery demo](demos/snapshot-recovery.md).

Search options: `--mode metadata|fts|vector|semantic|hybrid`,
repeatable `--metadata-filter KEY=TOML_VALUE` and
`--attribute-filter KEY=TOML_VALUE`, one optional `--path-pattern PATTERN`,
`--limit`, `--offset`, and `--cursor`. The path filter works in every search
mode; see [path-pattern syntax and performance](packages/matlock-vault.md#search-path-patterns).
Vector mode takes repeated `--vector FLOAT` plus an embedding space from
`--embedding-space` or configuration; these flags are invalid for other modes.
Semantic mode needs an enabled compatible embedder. Hybrid mode uses the
semantic and FTS channels in neural mode, and falls back to the existing FTS
channel in FTS-only mode. Explicit `[embedding] enabled = false` avoids
constructing or downloading a model/tokenizer even when vector tools are
selected; omission preserves legacy tool-driven enablement. Attribute filters
must be allowlisted. Index mode/model/dimension changes require a separate
database, initialization, ingestion, and review of the ingestion report; see
[configuration](configuration.md#tables-and-defaults). Example:

```sh
matlock --config matlock.toml search --mode metadata --metadata-filter "category='observation'"
matlock --config matlock.toml search --mode metadata --path-pattern 'projects/**/*.md'
```

Commands normally emit JSON to stdout. Configuration/hook errors return 2;
handled operation errors return 1. Ingest reports can contain per-file failures:
inspect the report, not only the exit status. Search responses may contain
content, metadata, and paths; avoid logging them indiscriminately.

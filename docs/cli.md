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
| `ingest --once` | Inventory, reconcile, and index the vault; emits a report. |
| `ingest --watch` | Watch and reconcile continuously; Ctrl-C stops the watcher. |
| `search [QUERY]` | Search locally; defaults to `--mode fts`. |
| `scan [--limit N] [--dry-run]` | Evaluate indexed content; dry-run does not persist scan results. |
| `mcp` | Start the configured authenticated MCP server on its loopback origin. |

`search`, `ingest`, and `scan` require explicit `auth.trusted_local = true`;
`mcp` instead requires remote auth configuration and rejects trusted-local mode.
Initialization is special: it can run before normal authentication configuration.

Search options: `--mode metadata|fts|vector|semantic|hybrid`,
repeatable `--metadata-filter KEY=TOML_VALUE` and
`--attribute-filter KEY=TOML_VALUE`, `--limit`, `--offset`, and `--cursor`.
Vector mode takes repeated `--vector FLOAT` plus an embedding space from
`--embedding-space` or configuration; these flags are invalid for other modes.
Semantic and hybrid modes need an enabled compatible embedder; attribute
filters must be allowlisted. Example:

```sh
matlock --config matlock.toml search --mode metadata --metadata-filter "category='observation'"
```

Commands normally emit JSON to stdout. Configuration/hook errors return 2;
handled operation errors return 1. Ingest reports can contain per-file failures:
inspect the report, not only the exit status. Search responses may contain
content, metadata, and paths; avoid logging them indiscriminately.

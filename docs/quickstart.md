# Offline quickstart

This walkthrough uses a disposable, fictional observatory vault. It initializes
a new SQLite index, ingests two notes, and searches them. It does not configure
remote access, use a model, or require credentials. Dependency installation may
require network access; the steps below can run offline once the locked
environment is installed.

Prerequisites: a checkout, Python >=3.11, uv, and the dependencies installed
from the repository root with `uv sync --locked --all-packages`.

From the repository root on a POSIX shell:

```sh
DEMO_DIR="$(mktemp -d)"
cp -R docs/demos/observatory/. "$DEMO_DIR/"

uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" check-config
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" init
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" ingest --once
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" search sparkles
```

The config check returns `"status": "valid"`, initialization returns
`"status": "initialized"`, and ingestion returns `"processed": 2`.
The search JSON reports `"total_count": 1`, with
`candidates[0].document.path` equal to `"comet.md"`. Paths, hashes, scores, and
other fields can vary; inspect fields rather than comparing the complete JSON.
The output can contain note content and metadata, so do not use real private
vaults for shared transcripts.

The fixture explicitly sets `vault_id`, so no generated ID needs to be copied.
For a real new vault, either configure an ID before `init` or save the generated
`vault_id` from its JSON output into `[vault]` before other commands.
`auth.trusted_local = true` explicitly trusts the local CLI; it is **not**
appropriate for remote MCP. See [configuration](configuration.md).

To continue, use the [freshness and search demos](demos/README.md). The temporary
directory printed by `printf '%s\n' "$DEMO_DIR"` contains only the copied demo
and its index; remove it when finished using your normal cleanup process.

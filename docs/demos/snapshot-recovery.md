# Demo: snapshot recovery

**Audience/outcome:** A local operator observes a changed note, compares its
stored versions, restores the original raw bytes, and verifies that the index
has caught up.

Use the copied fictional observatory fixture from the repository root. This
demo uses trusted-local mode and does not require credentials, MCP, or a model.
Never point it at a real vault. The fixture's defaults store history under
`.matlock/history` beside `matlock.toml`; an explicit policy can be added as:

```toml
[state]
dir = ".matlock"

[history]
snapshot_failure_policy = "best_effort"
min_snapshot_age_days = 14
min_versions_per_path = 5
```

Run the end-to-end example:

```sh
DEMO_DIR="$(mktemp -d)"
cp -R docs/demos/observatory/. "$DEMO_DIR/"

uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" init
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" ingest --once
printf '# Comet\nThe comet drifts behind the moon.\n' > "$DEMO_DIR/vault/comet.md"
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" ingest --once
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" search sparkles

HISTORY_JSON="$(uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" history --path comet.md --source ingest --op observed_write)"
printf '%s\n' "$HISTORY_JSON"
BEFORE_SHA="$(printf '%s' "$HISTORY_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["events"][0]["snapshot_sha256"])')"
AFTER_SHA="$(printf '%s' "$HISTORY_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["events"][-1]["snapshot_sha256"])')"
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" diff "$BEFORE_SHA" "$AFTER_SHA"
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" restore comet.md "$BEFORE_SHA" --confirm
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" search sparkles
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" history --path comet.md --source restore
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" compact-prune --dry-run
```

The changed version no longer matches `sparkles`; the history response
contains two stored snapshot hashes, and the diff shows the old and new text.
Restore requires explicit confirmation, writes the selected raw bytes, and
re-indexes the note before returning. The final search finds the restored
version. The last command reports a prune dry-run and does not remove history.
See the [CLI reference](../cli.md) for filters, retention, and failure
behavior.

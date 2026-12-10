# Demo: freshness after an external edit

**Audience/outcome:** A local user learns why a changed file is temporarily
hidden rather than returning stale indexed content.

Complete the [quickstart](../quickstart.md) first; keep `DEMO_DIR` in the same
shell and run these commands from the repository root. This edits only the
copied fictional file.

```sh
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" search sparkles \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["total_count"])'
printf '# Comet\nThe comet sparkles tonight.\n' > "$DEMO_DIR/vault/comet.md"
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" search sparkles \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["total_count"])'
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" ingest --once
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" search sparkles \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["total_count"])'
```

The three printed counts are `1`, `0`, and `1`, with an ingestion report
between the latter two. The edit removes the sample frontmatter as well; the
re-ingested document is current but no longer has the old metadata.

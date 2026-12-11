# Demo: FTS and metadata filters

**Audience/outcome:** A local user compares a phrase search with an exact
metadata filter. Finish the [quickstart](../quickstart.md) in the same shell;
if you already ran the freshness demo, the edited comet no longer has its
original metadata, but the telescope example still works.

```sh
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" search sparkles
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" \
  search --mode metadata --metadata-filter "category='maintenance'"
```

The FTS result has `total_count` 1 and path `comet.md`; the metadata result has
`total_count` 1 and path `telescope.md`. Both show complete JSON envelopes and
may include body text and metadata. FTS and metadata work without an embedding
model. [Semantic search](semantic-search.md) is a separate optional demo;
vector mode also requires a vector and a matching embedding space. In explicit
FTS-only mode, hybrid search uses the same literal FTS channel and reports that
execution mode; semantic and vector-only requests remain unavailable.

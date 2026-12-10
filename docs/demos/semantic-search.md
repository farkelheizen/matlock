# Demo: optional semantic search

**Audience/outcome:** A developer tries model-backed indexing and query search.
This is not the offline baseline. Installing the `embedding` extra and obtaining
the default model and tokenizer can require network access; cache availability
depends on the underlying libraries. Downloaded models may have their own
licenses and resource requirements.

From the repository root, create a separate fictional vault and index:

```sh
SEMANTIC_DIR="$(mktemp -d)"
cp -R docs/demos/observatory/. "$SEMANTIC_DIR/"
uv run --locked --package matlock-cli --extra embedding matlock \
  --config "$SEMANTIC_DIR/matlock.toml" --set 'embedding.enabled=true' init
uv run --locked --package matlock-cli --extra embedding matlock \
  --config "$SEMANTIC_DIR/matlock.toml" --set 'embedding.enabled=true' ingest --once
uv run --locked --package matlock-cli --extra embedding matlock \
  --config "$SEMANTIC_DIR/matlock.toml" --set 'embedding.enabled=true' search 'night sky' --mode semantic
```

Expected: two notes are processed, then search returns a JSON result envelope
with candidates if the model and tokenizer load successfully. Rankings and
scores depend on model/runtime versions; do not treat them as fixed. Keep the
embedding settings consistent between ingest and search; a changed processing
profile requires re-ingestion. If the optional dependencies or model are
unavailable, the command reports an error rather than falling back to FTS.
This network/model-backed demo is not exercised by the offline CI smoke test.

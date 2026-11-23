# matlock-text

Shared strict Markdown/frontmatter parsing, serialization, chunking, and
optional embedding. Public imports include `parse_markdown`,
`serialize_markdown`, `chunk_markdown`, `ChunkOptions`, `KeywordTokenizer`,
`EmbeddingConfig`, and `create_embedder`. Matlock dependency: `matlock-models`.

Keyword indexing does not need a model. The `embedding` extra adds optional
model dependencies; model/tokenizer acquisition can require network access.
See the [semantic demo](../demos/semantic-search.md).

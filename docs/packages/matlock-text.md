# matlock-text

Shared strict Markdown/frontmatter parsing, serialization, chunking, and
optional embedding. Public imports include `parse_markdown`,
`serialize_markdown`, `chunk_markdown`, `ChunkOptions`, `KeywordTokenizer`,
`EmbeddingConfig`, and `create_embedder`. Matlock dependency: `matlock-models`.

`parse_markdown_ast` parses a Markdown body into immutable `MarkdownNode`
objects using CommonMark syntax. Nodes expose a kind, HTML tag, source content,
markup, attributes, child nodes, and optional one-based source line bounds.
The parser enforces the configured body-size limit, a 100,000-node limit, and
rejects nodes at nesting level 64 or deeper. Parse frontmatter separately with `parse_markdown`.
This AST does not change the existing chunking behavior.

Keyword indexing does not need a model. The `embedding` extra adds optional
model dependencies; model/tokenizer acquisition can require network access.
See the [semantic demo](../demos/semantic-search.md).

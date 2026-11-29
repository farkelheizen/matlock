# matlock-mcp

MCP server composition, transport controls, and tool mappings around the vault.
Import `MCPServerConfig`, `MCPTransportConfig`, `create_server`,
`register_tools`, and `run_server` from `matlock_mcp`. Matlock dependencies:
models, auth, and vault. Google authentication and loopback HTTP transport are
configured by the adapter.

Search tools accept frontmatter values through `metadata_filters`. Attribute
filters use `document.` or `chunk.` prefixes and only configured allowlisted
attribute names. Invalid input returns an MCP tool error with the
`invalid_argument` category; unexpected failures return `internal_error`.

The five search tools (`metadata_search`, `full_text_search`, `vector_search`,
`semantic_search`, and `hybrid_knowledge_search`) also accept an optional
`path_pattern` string. Null or omission disables the filter. For example,
`metadata_search({"path_pattern": "projects/**/*.md"})` enumerates eligible
indexed Markdown documents under `projects`, subject to normal pagination and
visibility checks. See the [MCP caller guide](../mcp-path-filtering.md) for
examples and [path-pattern syntax and performance](matlock-vault.md#search-path-patterns).

The authenticated `get_distinct_metadata_strings` tool accepts one required
`field` metadata path and returns a bare JSON array of distinct direct string
elements from array-valued metadata. Non-string elements are ignored; the tool
does not expose pagination or an object envelope.

The [simulation](../demos/local-mcp-simulation.md) bypasses authentication on
purpose; use the [deployment guide](../deployment/mcp-google-oidc-cloudflare.md)
for real access.

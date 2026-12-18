# Filtering MCP searches by path

This guide is for callers connected to a Matlock MCP server that includes
path-filtering support. The server must have the desired search tools enabled,
an indexed vault, and an authenticated caller with access to the documents.
Use your MCP client's tool-calling interface; the JSON examples below are the
`name` and `arguments` parameters of a `tools/call` request, not server
configuration.

## Find documents in a folder

Call `metadata_search` with a `path_pattern` to find eligible indexed
documents, without supplying metadata or attribute filters:

```json
{
  "name": "metadata_search",
  "arguments": {
    "path_pattern": "projects/**/*.md",
    "limit": 20
  }
}
```

This matches Markdown files directly under `projects` and in its
subdirectories. `metadata_search` returns document-level results including
`source_file` and `metadata`; its `content` field is `null`. It is not a
paths-only response. Only indexed documents that pass the server's
authorization, freshness, and configured disclosure checks are included.

To find a specific file, use its exact vault-relative path:

```json
{
  "name": "metadata_search",
  "arguments": {
    "path_pattern": "projects/alpha/notes.md"
  }
}
```

## Pattern syntax

Specify one case-sensitive pattern relative to the vault root, using `/`
separators. Hidden files and directories are matched normally.

| Pattern | Example matches | Does not match |
| --- | --- | --- |
| `projects/a.md` | `projects/a.md` | `projects/sub/a.md` |
| `projects/*.md` | `projects/a.md`, `projects/.draft.md` | `projects/sub/a.md` |
| `projects/**/*.md` | `projects/a.md`, `projects/sub/a.md` | `Projects/a.md` |
| `projects/**` | `projects/a.md`, `projects/sub/a.md` | `projects-other/a.md` |
| `projects/a[*].md` | `projects/a*.md` | `projects/abc.md` |

`*` matches zero or more characters within one path segment. A whole `**`
segment matches zero or more segments, including the final filename when it
appears at the end. `[*]` means a literal asterisk; `?` and other brackets are
literal characters, not wildcards. A filename containing the literal text `[*]`
cannot be specified as an exact pattern, although a broader wildcard can find
it.

Omit `path_pattern` or set it to `null` to leave paths unfiltered. An empty
string is invalid. Patterns must be valid Unicode, at most 4096 characters,
and canonical relative POSIX-style paths: do not use an absolute path,
backslashes, empty segments, `.` or `..`.

## Filter other search tools

The same optional `path_pattern` works with every search tool. For example,
search for a phrase only within a project:

```json
{
  "name": "full_text_search",
  "arguments": {
    "keyword_query": "release checklist",
    "path_pattern": "projects/alpha/**/*.md"
  }
}
```

The other tools use the following arguments alongside the same pattern:

| Tool | Required arguments besides `path_pattern` | Notes |
| --- | --- | --- |
| `metadata_search` | None | Searches documents; accepts optional `metadata_filters` and `attribute_filters`. |
| `full_text_search` | `keyword_query` | Searches indexed chunks for a phrase. |
| `vector_search` | `vector`, `embedding_space` | The vector and space must match the server's index. |
| `semantic_search` | `semantic_query` | Requires a compatible server-side query embedder. |
| `hybrid_knowledge_search` | `query` | Combines full-text and semantic search; requires a compatible embedder. |

For example, a semantic call is:

```json
{
  "name": "semantic_search",
  "arguments": {
    "semantic_query": "decisions about the launch",
    "path_pattern": "projects/alpha/**/*.md"
  }
}
```

For hybrid search, use `"name": "hybrid_knowledge_search"` and pass the text as
`"query"` instead of `"semantic_query"`. For vector search, pass the vector
and its embedding space. The values below are illustrative: replace them with
a vector of the correct dimensions and the space configured for your index.

```json
{
  "name": "vector_search",
  "arguments": {
    "vector": [1.0, 0.0],
    "embedding_space": "example-space",
    "path_pattern": "projects/alpha/**/*.md"
  }
}
```

Path, metadata, and attribute filters can be combined in one request. For
example, add `"metadata_filters": {"project": "alpha"}` to restrict results
to matching metadata as well as the path. Attribute filters must be allowlisted
by the server. Chunk-based search results can include content; multiple results
may refer to the same `source_file`.

## Read results and follow pages

Search tool results expose `results`, `total_count`, `next_cursor`, and
`truncated`. An illustrative `metadata_search` result body is:

```json
{
  "results": [
    {
      "source_file": "projects/alpha/notes.md",
      "metadata": {"project": "alpha"},
      "document_attributes": null,
      "chunk_id": null,
      "chunk_attributes": null,
      "content": null,
      "content_truncated": false,
      "score": 0.0,
      "channel": "metadata",
      "rank": 1
    }
  ],
  "total_count": 1,
  "next_cursor": null,
  "truncated": false
}
```

The exact result contents depend on the vault and caller's permissions.
`document_attributes` and `chunk_attributes` are currently `null`. Client
libraries may expose the result body differently; consult your client's MCP
tool-result API.

The default `limit` is 20 and the maximum is 100. If `next_cursor` is not
`null`, call the same tool again with the same arguments and the returned
`cursor`:

```json
{
  "name": "metadata_search",
  "arguments": {
    "path_pattern": "projects/**/*.md",
    "limit": 20,
    "cursor": "<next_cursor from the previous result>"
  }
}
```

Treat the cursor as opaque. Keep the pattern, filters, query, limit, sort
choice, and caller identity unchanged; start a new search if they change. A
changing index or access policy may also affect subsequent requests.

## Troubleshooting and performance

- An invalid pattern produces an `invalid_argument` tool error. Check that the
  pattern is not empty and is a relative path with valid segments.
- An empty result does not prove a file is absent: it may be unindexed, stale,
  inaccessible, or excluded by configured disclosure policy or other filters.
- Wildcard matching is performed in SQLite using a Python callback; exact
  patterns use equality. Performance depends on the pattern, index size,
  search channel, and query plan; a leading wildcard may require a broad scan.
  Prefer a literal directory prefix such as `projects/alpha/**/*.md` when it
  fits your search.
- Paths, metadata, and chunk content may be sensitive. Handle results and
  cursors accordingly, and use the server's normal authenticated connection.

For deployment and authentication, see the
[MCP deployment guide](deployment/mcp-google-oidc-cloudflare.md). For the
shared pattern contract, see [search path patterns](packages/matlock-vault.md#search-path-patterns).

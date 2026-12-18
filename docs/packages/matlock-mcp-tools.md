# Matlock MCP tool reference

This is the client-facing reference for the 14 tools registered by
[`matlock-mcp`](../../packages/matlock-mcp/src/matlock_mcp/registration.py).
It records the current input types, requiredness, defaults, outputs, and
tool-description/hint metadata. Schemas are generated from the Python function
signatures by FastMCP 2.14.7; the return shapes below describe the actual
serialized values in addition to the less-specific generated output schemas.

## Availability

The default tool set contains 11 tools. Servers can select any subset of the
14 registered tools. `get_search_capabilities` is included by default; an
explicit `enabled_tools` list remains an exact allowlist and does not gain it
automatically.

`vector_search`, `semantic_search`, and `hybrid_knowledge_search` can be
selected whether or not embedding is enabled. In explicit FTS-only mode,
`vector_search` and `semantic_search` remain registered and return a clear
unavailable error when called; `hybrid_knowledge_search` uses the existing FTS
channel. Explicit `[embedding].enabled = false` takes precedence over selected
vector tools. If that setting is omitted, selecting a vector tool retains the
legacy implicit embedding enablement.

## Errors

Invalid input returns the `invalid_argument` category. For an invalid document
path, the tool error text also includes fixed guidance:
`invalid_argument: path must be a canonical relative POSIX path`. The input
path itself is not echoed. Other invalid arguments continue to return
`invalid_argument`; clients matching the whole error string should account for
the additional path guidance. Unavailable or unauthorized content is not
identified to clients.

## Client-facing descriptions and hints

The **Description** shown for each tool below is the exact MCP tool
description. Argument descriptions are also exposed in `inputSchema`; they
add guidance without changing argument types, requiredness, or defaults.
Search and read tools set `readOnlyHint=true`. The four document mutation tools
set `readOnlyHint=false`, `destructiveHint=true`, and `idempotentHint=false`.
`openWorldHint` and `title` are omitted. These annotations are advisory and do
not replace authorization or validation.

FastMCP infers an `outputSchema` of a generic object with arbitrary property
values for the 12 tools returning `dict[str, object]`. `delete_document`
returns an object whose values are booleans; `get_distinct_metadata_strings`
returns `ToolResult` and has no inferred `outputSchema`. The serialized result
shapes are documented below.

Notation: `Object` means a JSON object with string keys and JSON-compatible
values (`null`, boolean, number, string, array, or object). `JSONValue` means
any of those JSON values. Fields marked optional may be omitted; nullable
fields also accept explicit `null`.

## Search tools

The five search tools share these optional arguments:

| Argument | Type | Default | Client description |
| --- | --- | --- | --- |
| `metadata_filters` | `Object \| null` | `null` | Optional equality filters on effective document metadata, including virtual metadata. Keys are dotted paths; all entries must match. Arrays match as whole values, not by membership. Example: `{"project.name":"alpha"}`. |
| `attribute_filters` | `Object \| null` | `null` | Optional equality filters on server-allowlisted attributes. Keys start with `document.` or `chunk.`, for example `document.reviewed`; all entries must match. Chunk filters cannot match document-only metadata results. |
| `limit` | `integer` | `20` | Page size from 1 to 100; default 20. |
| `cursor` | `string \| null` | `null` | Opaque `next_cursor` from a previous page. Reuse the same tool, query, filters, path pattern, limit and caller; otherwise start a new search. |
| `path_pattern` | `string \| null` | `null` | Optional case-sensitive canonical vault-relative path pattern, at most 4096 characters, using `/`. `*` matches within a segment; a whole `**` segment matches zero or more segments; `[*]` is a literal `*`. Example: `projects/**/*.md`. Omit or use null for no path filter. |

`path_pattern` must be a canonical relative path, use `/`, and be no longer
than 4096 characters. See [path filtering](../mcp-path-filtering.md) for its
syntax and examples.

All five return the same object shape:

| Field | Type | Notes |
| --- | --- | --- |
| `results` | `array<SearchHit>` | A page of matching document/chunk hits. |
| `total_count` | `integer` | Total matching count. |
| `next_cursor` | `string \| null` | `null` when there is no next page. |
| `truncated` | `boolean` | Whether results were truncated. |
| `search_meta` | `Object` | Actual per-request search mode and channel metadata, including for empty pages. |

`search_meta` contains:

| Field | Type | Notes |
| --- | --- | --- |
| `mode` | `string` | Actual executed mode: `metadata`, `fts`, `vector`, `semantic`, or `hybrid`. |
| `semantic_matching` | `boolean \| null` | `true` for server-generated neural vector queries; `false` for metadata/FTS-only execution; `null` when caller-vector semantic provenance is unknown. |
| `vector_search` | `boolean` | Whether this request executed the vector channel, independent of whether it returned a hit. |

Each `SearchHit` has:

| Field | Type | Notes |
| --- | --- | --- |
| `source_file` | `string` | Vault-relative Markdown path. |
| `metadata` | `Object` | Effective document metadata. |
| `document_attributes` | `null` | Currently always `null`. |
| `chunk_id` | `string \| null` | `null` for document-only metadata hits. |
| `chunk_attributes` | `null` | Currently always `null`. |
| `content` | `string \| null` | Chunk text, or `null` when no chunk is attached. |
| `content_truncated` | `boolean` | Currently `false`. |
| `score` | `number` | Search score. For vector hits this is also the distance. |
| `channel` | `string` | Current values: `metadata`, `fts`, or `vector`. |
| `rank` | `integer \| null` | Rank assigned by the search operation. |
| `last_indexed_at` | `string \| null` | UTC timestamp of the latest successful index write for the document. This is not filesystem modification time and may advance after a configuration-driven re-index. |
| `distance` | `number` | Present only for vector-channel hits. |

### `metadata_search`

**Description:** “Find authorized, current documents by metadata, attributes
and/or path. Filters are optional. Returns a page with `results`,
`total_count`, `next_cursor` and `truncated`; document hits have null
`chunk_id` and `content`.”

**Arguments:** The shared search arguments above. All are optional; no query
argument is required.

**Returns:** The shared search result object. Metadata-only hits have
`chunk_id` and `content` set to `null`.

`metadata_search` also accepts:

| Argument | Type | Default | Notes |
| --- | --- | --- | --- |
| `sort` | `string` | `"default"` | `default` preserves path ascending. `last_indexed_desc` orders by the latest successful index timestamp descending, then path ascending. |

The `last_indexed_desc` order is useful for recently processed documents. It
does not represent the filesystem modification time: a successful re-index can
advance `last_indexed_at` without a file edit. The value is included in the
opaque cursor fingerprint, so continue paginating with the same `sort` value.

### `full_text_search`

**Description:** “Find authorized, current chunks matching a literal
full-text phrase. Returns a page with `results`, `total_count`,
`next_cursor` and `truncated`.”

| Argument | Type | Required | Notes |
| --- | --- | --- | --- |
| `keyword_query` | `string` | Yes | Nonempty phrase to match as literal full text, not an FTS query expression. |
| Shared search arguments | — | No | As listed above. |

**Returns:** The shared search result object.

### `vector_search`

**Description:** “Find authorized, current chunks using a vector in the
configured embedding space. Returns a page with `results`, `total_count`,
`next_cursor` and `truncated`; vector hits include `distance`.”

| Argument | Type | Required | Notes |
| --- | --- | --- | --- |
| `vector` | `array<number>` | Yes | Nonempty, finite, nonzero numeric vector matching the index dimensions. |
| `embedding_space` | `string` | Yes | Embedding-space identifier matching the index. |
| Shared search arguments | — | No | As listed above. |

**Returns:** The shared search result object; vector hits also include
`distance`.

### `semantic_search`

**Description:** “Find authorized, current chunks by embedding query text
with the configured server-side embedder. Returns a page with `results`,
`total_count`, `next_cursor` and `truncated`.”

| Argument | Type | Required | Notes |
| --- | --- | --- | --- |
| `semantic_query` | `string` | Yes | Text to embed for semantic search. |
| Shared search arguments | — | No | As listed above. |

**Returns:** The shared search result object.

In FTS-only mode, the selected tool remains registered and returns a clear
unavailable error when called.

### `hybrid_knowledge_search`

**Description:** “Find authorized, current chunks by combining literal
full-text and semantic search with reciprocal-rank fusion in neural mode; in
FTS-only mode, searches the literal full-text channel. Returns a page with
`results`, `total_count`, `next_cursor` and `truncated.”

| Argument | Type | Required | Notes |
| --- | --- | --- | --- |
| `query` | `string` | Yes | Nonempty text used as a literal full-text phrase and as the semantic query. |
| Shared search arguments | — | No | As listed above. |

**Returns:** The shared search result object.

In FTS-only mode, `search_meta.mode` is `fts`, `semantic_matching` is `false`,
and `vector_search` is `false`; the result is not reciprocal-rank fusion.

## Metadata and read tools

### `get_search_capabilities`

**Description:** “Return the selected server search channels without exposing
index details.”

No arguments. This authenticated, read-only tool reports selected server
capabilities, not document authorization or index completeness:

| Field | Type | Values/meaning |
| --- | --- | --- |
| `mode` | `string` | `fts_only` or `neural`, based on configured mode. |
| `semantic_matching` | `boolean` | True when neural mode is active and semantic or hybrid search is selected. |
| `vector_search` | `boolean` | True when neural mode is active and vector, semantic, or hybrid search is selected. |
| `hybrid_search` | `boolean` | True when hybrid search is selected, in either mode. |

It uses the normal authentication, principal, hook, rate-limit, and error
controls. It does not expose paths, model names, dimensions, library or OS
versions, URLs, ports, environment variables, secrets, document counts, or
index contents. Use per-call `search_meta` to determine how a specific request
actually ran.

### `get_distinct_metadata`

**Description:** “List distinct authorized scalar values at an effective
metadata path; arrays and objects are excluded. Returns `field`, `values`,
`total_count`, `next_cursor` and `truncated`.”

| Argument | Type | Required | Default | Client description |
| --- | --- | --- | --- | --- |
| `field` | `string` | Yes | — | Dotted metadata path of identifiers, at most 128 characters, for example `project.name`. |
| `limit` | `integer` | No | `10` | Page size from 1 to 100; default 10. |
| `cursor` | `string \| null` | No | `null` | Opaque `next_cursor` from a previous page; reuse the same field, limit and caller. |

Returns an object:

| Field | Type |
| --- | --- |
| `field` | `string` |
| `values` | `array<JSONValue>` |
| `total_count` | `integer` |
| `next_cursor` | `string \| null` |
| `truncated` | `boolean` |

### `get_distinct_metadata_strings`

**Description:** “List sorted distinct direct string elements from arrays at
an authorized effective metadata path. Ignores non-string elements and
non-array values. Returns a JSON array encoded in one text content item; there
is no pagination.”

| Argument | Type | Required | Client description |
| --- | --- | --- | --- |
| `field` | `string` | Yes | Dotted metadata path of identifiers, at most 128 characters, for example `project.name`. |

Returns a bare JSON array of strings, encoded as one MCP text content item
(for example, the text `["alpha","beta"]`). It has no `structuredContent` and
no inferred output schema. Non-string array elements are ignored; there is no
pagination.

### `get_chunk`

**Description:** “Read an authorized, current indexed chunk. Returns
`chunk_id`, `source_path`, `ordinal`, `text` and `content_sha256`.”

| Argument | Type | Required | Client description |
| --- | --- | --- | --- |
| `chunk_id` | `string` | Yes | Chunk identifier: 24 or 64 lowercase hexadecimal characters. |

Returns a chunk object:

| Field | Type |
| --- | --- |
| `chunk_id` | `string` |
| `source_path` | `string` |
| `ordinal` | `integer` |
| `text` | `string` |
| `content_sha256` | `string` |

### `get_document`

**Description:** “Read an authorized, current Markdown document. Returns
`path`, separate `metadata` and `body`, and the raw-file `version`. Metadata
and body may be sanitized by server policy. Review this result before using
its version to update or delete.”

| Argument | Type | Required | Client description |
| --- | --- | --- | --- |
| `path` | `string` | Yes | Canonical vault-relative Markdown path using `/`, for example `projects/notes.md`. |

Returns a document object:

| Field | Type |
| --- | --- |
| `path` | `string` |
| `metadata` | `Object` |
| `body` | `string` |
| `version` | `string` |

`version` is the current raw-file SHA-256 used for optimistic concurrency by
the write tools.

## Write and delete tools

All successful write tools return the same object:

| Field | Type | Notes |
| --- | --- | --- |
| `path` | `string` | Vault-relative path. |
| `version` | `string` | SHA-256 of the resulting raw file. |
| `created` | `boolean` | Whether the operation created the file. |

### `put_document`

**Description:** “Create or update a Markdown document with separate metadata
and body. Metadata is written as YAML frontmatter; frontmatter in `body` is
not extracted. Supply metadata or body; creation requires body and updates
require a reviewed version. Returns `path`, `version` and `created`. Indexing
and scans may delay subsequent visibility.”

| Argument | Type | Required by schema | Default | Behavioral notes |
| --- | --- | --- | --- | --- |
| `path` | `string` | Yes | — | Canonical vault-relative Markdown path using `/`, for example `projects/notes.md`. |
| `metadata` | `Object \| null` | No | `null` | JSON object to merge into frontmatter metadata; not YAML or JSON text. Omission preserves metadata on update. Default merge is top-level shallow replacement; a trusted server hook may change it. |
| `body` | `string \| null` | No | `null` | Markdown body. An empty body is valid; creation requires body. Omission preserves body on update. Initial frontmatter-looking text remains body and is not extracted into metadata. |
| `expected_version` | `string \| null` | No | `null` | Raw-file SHA-256 version from the `get_document` response whose contents were reviewed. On conflict, read and review again. Required for updates; omit for exclusive creation. |

**Returns:** The common write result. The input schema only requires `path`;
creation/update constraints are enforced by the operation.

### `put_document_metadata`

**Description:** “Patch metadata of an existing document, using exactly one
of an object or YAML text and a reviewed version. Returns `path`, `version`
and `created`; indexing and scans may delay visibility.”

| Argument | Type | Required by schema | Default | Behavioral notes |
| --- | --- | --- | --- | --- |
| `path` | `string` | Yes | — | Canonical vault-relative Markdown path using `/`, for example `projects/notes.md`. |
| `expected_version` | `string` | Yes | — | Raw-file SHA-256 version from the `get_document` response whose contents were reviewed. On conflict, read and review again. |
| `metadata` | `Object \| null` | No | `null` | JSON object patch, mutually exclusive with `metadata_yaml`. By default, top-level keys replace existing values; nested values replace and null is stored. A trusted server hook may change the merge. |
| `metadata_yaml` | `string \| null` | No | `null` | YAML mapping text for the same metadata patch, mutually exclusive with `metadata`; strict parsing applies. |

Exactly one of `metadata` and `metadata_yaml` must be supplied. The operation
updates an existing document only. **Returns:** the common write result.

### `put_document_body`

**Description:** “Create or update a Markdown body. By default, initial YAML
frontmatter is extracted and patched into metadata, so this may also change
metadata. Invalid apparent frontmatter is rejected. Returns `path`, `version`
and `created`; indexing and scans may delay visibility.”

| Argument | Type | Required by schema | Default | Behavioral notes |
| --- | --- | --- | --- | --- |
| `path` | `string` | Yes | — | Canonical vault-relative Markdown path using `/`, for example `projects/notes.md`. |
| `body` | `string` | Yes | — | Body to write; initial YAML frontmatter is extracted unless `literal` is true. An empty body is valid. |
| `expected_version` | `string \| null` | No | `null` | Raw-file SHA-256 version from the `get_document` response whose contents were reviewed. On conflict, read and review again. Required for updates; omit for exclusive creation. |
| `literal` | `boolean` | No | `false` | If true, preserve initial frontmatter-looking text as body rather than extracting metadata; default false. |

When `literal` is false, valid initial frontmatter is extracted and patched
into metadata; invalid apparent frontmatter is rejected. **Returns:** the
common write result.

### `delete_document`

**Description:** “Delete an authorized current Markdown document using a
reviewed version. Returns `deleted: true` on success. A reported index cleanup
error can occur after file deletion has committed.”

| Argument | Type | Required | Client description |
| --- | --- | --- | --- |
| `path` | `string` | Yes | Canonical vault-relative Markdown path using `/`, for example `projects/notes.md`. |
| `expected_version` | `string` | Yes | Raw-file SHA-256 version from the `get_document` response whose contents were reviewed. On conflict, read and review again. |

Returns `{"deleted": true}` on success (`deleted: boolean`). Deletion is
destructive; like the three write tools, which may overwrite existing content,
it is annotated with `destructiveHint=true` and `idempotentHint=false`.

## Source of truth

The registered signatures and descriptions are in
[`registration.py`](../../packages/matlock-mcp/src/matlock_mcp/registration.py).
Tool availability and the default set are in
[`config.py`](../../packages/matlock-mcp/src/matlock_mcp/config.py). Search
result serialization is implemented alongside registration; document, chunk,
write, and distinct-metadata fields come from the corresponding model types.
See the [MCP package guide](./matlock-mcp.md) for behavior and deployment
context.

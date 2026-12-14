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
Invalid document paths include fixed guidance after the category, for example
`invalid_argument: path must be a canonical relative POSIX path`. Clients
comparing the entire previous error string must account for the guidance.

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

The authenticated, read-only `get_search_capabilities` tool takes no
arguments. It reports the configured search mode and selected semantic,
vector, and hybrid capabilities without exposing index or environment details.
It is in the default tool set, but explicit `enabled_tools` lists remain
unchanged. Each of the five search tools also returns `search_meta` describing
the actual per-request mode and channel use; caller-supplied vector provenance
is reported as unknown rather than asserted.

## Document writes

`put_document_metadata` requires `path`, `expected_version`, and exactly one
of `metadata` (an object) or `metadata_yaml` (YAML text). It only updates
existing documents. `put_document_body` requires `path` and `body`, accepts
`expected_version` for updates (omit it for exclusive creation), and accepts
`literal` (default false). Initial YAML frontmatter is extracted from the
body and shallow-patched into metadata unless `literal` is true. Invalid
apparent frontmatter is rejected. Embedded metadata can therefore change
metadata even in a body write.

Both tools return `path`, `version`, and `created`. Get the expected version
from the same `get_document` response whose contents you reviewed; a conflict
requires a fresh read and review. Omitted metadata keys remain, nested maps and
arrays replace, and null is stored. Strict bounded parsing rejects duplicate
or non-string keys, aliases and non-JSON values. Trusted merge hooks and
normal authorization, snapshot policy and atomic publication apply. YAML
frontmatter can be reserialized; body text and line endings are preserved.
The published file may not be visible until indexing and required scans catch
up. The tools are in the default tool set, but explicit `enabled_tools` lists
must name them individually. See the [write demo](../demos/document-writes.md).

The [simulation](../demos/local-mcp-simulation.md) bypasses authentication on
purpose; use the [deployment guide](../deployment/mcp-google-oidc-cloudflare.md)
for real access.

See the [MCP tool reference](matlock-mcp-tools.md) for all registered tools,
their generated argument schemas, return shapes, descriptions, and current
MCP hint metadata.

## MCP access logging

The CLI records newline-delimited JSON in
`[state].dir/logs/mcp-access.jsonl`, rotating at 10 MB (10,000,000 bytes) with
five backups.
Tool-call events also remain on stderr. HTTP request and tool-call events are
separate: an HTTP 200 can contain a failed MCP tool call. HTTP events include
a server-generated `request_id`, UTC timestamp, method, normalized route
category, status when available, outcome and duration. Long-lived HTTP streams
are recorded when they finish or disconnect.

Tool events include an `operation_id`, timestamp, tool, outcome and duration,
plus `request_id` when an HTTP request is available. Authenticated events
include `user_name` and `auth_method`; failures include a stage and may include
a fixed reason code or exception class. Unexpected-error diagnostics on stderr
include the operation ID. IDs are server-generated and are not returned to MCP
clients. Unrecognized tool names are logged as `unknown`.

Request bodies, tokens, headers, URL queries, document bodies, metadata,
search text, and raw exception messages are not included in access events.
Document paths and search path patterns require the private
`[mcp].log_paths = true` opt-in; enabling it also adds those values to
stderr tool events, even when an authenticated call is later denied. Existing
history and some other diagnostics may contain paths regardless. Protect all
logs as sensitive.

If a tool-event write fails, Matlock emits a critical diagnostic and normally
returns an internal error. A successfully committed mutation is not reported as
failed solely because its event could not be written. HTTP-event write failures
also produce a critical diagnostic; they do not change an already processed
response. A constructed server used outside the CLI has no file log unless an
`AccessLog` is explicitly supplied through `AccessEvents`.

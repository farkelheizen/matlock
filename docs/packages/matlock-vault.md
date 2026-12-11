# matlock-vault

Authorized search and document CRUD over repository, filesystem, text, and
auth. Import `VaultService`, `FreshnessBudget`, `ScanDisclosurePolicy`,
`DocumentResult`, and `WriteResult` from `matlock_vault`. Matlock dependencies:
models, auth, db, fs, text, and history.

Invalid paths, filter attributes, and limits raise `InvalidInput`, a
`ModelValidationError` and `ValueError` subtype. Invalid pagination cursors
raise `InvalidCursor`.

The configured index mode, rather than temporary embedder availability,
determines search behavior. In FTS-only mode, hybrid search uses the existing
FTS candidate and visibility path; semantic-only and vector-only requests
fail clearly. Index mode and embedding identity are checked before startup
search and within write transactions, so incompatible changes require a
separate index rather than in-place reuse.

## Search path patterns

`SearchRequest.path_pattern` optionally restricts all search modes to one
vault-relative path pattern. Null or omission applies no path filter; an empty
pattern is invalid. Matching is case-sensitive, including for hidden paths.
Paths must be canonical relative POSIX-style paths, valid Unicode, and at most
4096 characters; absolute paths, backslashes, empty segments, `.` and `..`
are invalid.

- A plain path matches exactly, not all descendants: `projects/note.md`.
- `*` matches zero or more characters within one path segment:
  `projects/*.md` matches `projects/note.md`, but not `projects/sub/note.md`.
- `**` as a whole segment matches zero or more complete segments:
  `projects/**/*.md` matches both examples above; `projects/**` also matches
  files at any depth beneath `projects`.
- `[*]` matches a literal asterisk. Other brackets and `?` are literal.
  Consequently, a filename containing the literal three-character sequence
  `[*]` cannot be specified as an exact path-pattern match; a broader wildcard
  can still find it.

The index applies the predicate in SQLite using a Python matching callback,
with an indexed literal-prefix range when applicable. Performance can vary with
the pattern, index size, channel, and SQLite query plan; leading wildcards may
require broad scans. Filtering does not bypass authorization, freshness, or
configured scan-disclosure checks. Cursors are tied to the pattern used for
the original search.

When configured with a history store, writes record audit events and capture
required pre-image snapshots before update/delete. The service also implements
the internal restore operation used by the local CLI; restore is not exposed
as an MCP tool. The CLI injects index catch-up so this package does not depend
on `matlock-ingest`.

`VaultService.get_distinct_metadata_strings(field, principal=None)` returns the
complete, sorted tuple of distinct direct string elements from array values at
a valid dotted metadata path. Missing and non-array values contribute nothing;
non-string array elements are skipped without coercion. Each contributing
document still passes the vault's authorization, freshness, and configured
scan-disclosure checks.

For remote use, provide an authenticated principal and authorizer; local
trusted mode is a separate explicit choice. See
[security and privacy](../security-and-privacy.md) for stale results, versions,
and optional scan disclosure.

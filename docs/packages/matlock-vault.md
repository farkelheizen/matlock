# matlock-vault

Authorized search and document CRUD over repository, filesystem, text, and
auth. Import `VaultService`, `FreshnessBudget`, `ScanDisclosurePolicy`,
`DocumentResult`, and `WriteResult` from `matlock_vault`. Matlock dependencies:
models, auth, db, fs, text, and history.

Invalid paths, filter attributes, and limits raise `InvalidInput`, a
`ModelValidationError` and `ValueError` subtype. Invalid pagination cursors
raise `InvalidCursor`.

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

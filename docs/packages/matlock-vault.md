# matlock-vault

Authorized search and document CRUD over repository, filesystem, text, and
auth. Import `VaultService`, `FreshnessBudget`, `ScanDisclosurePolicy`,
`DocumentResult`, and `WriteResult` from `matlock_vault`. Matlock dependencies:
models, auth, db, fs, and text.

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

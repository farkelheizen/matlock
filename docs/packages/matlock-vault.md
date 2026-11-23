# matlock-vault

Authorized search and document CRUD over repository, filesystem, text, and
auth. Import `VaultService`, `FreshnessBudget`, `ScanDisclosurePolicy`,
`DocumentResult`, and `WriteResult` from `matlock_vault`. Matlock dependencies:
models, auth, db, fs, and text.

For remote use, provide an authenticated principal and authorizer; local
trusted mode is a separate explicit choice. See
[security and privacy](../security-and-privacy.md) for stale results, versions,
and optional scan disclosure.

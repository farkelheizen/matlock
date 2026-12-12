# matlock-db

SQLite-backed derived-index repository. Public imports include
`DatabaseConfig`, `IndexRepository`, `SQLiteIndexRepository`,
`initialize_repository`, and `open_repository`. It owns schema, transactions,
index binding, and query candidates; it does not read vault files or authorize
requests. Matlock dependency: `matlock-models`. PostgreSQL is not implemented.

Repository callers must close opened repositories. See the repository tests for
transaction, migration, and vault-binding behavior.

The SQLite repository stores extraction versions and current document
references alongside the index. `configure_sub_documents` validates declared
fields and optionally creates a table; `replace_document` commits its
sub-document batches with the parent and chunks. Extractors themselves are
never executed by the repository. The common table key is
`(doc_sha256, parser_name, parser_version, sub_document_id)`. Current rows are
those referenced by `sub_document_references`; unreferenced versions remain
until explicitly pruned. See the [configuration reference](../configuration.md#sub-document-extractors)
and [header demo](../demos/sub-document-headers.md).

Vector candidate pages for the same query reuse a snapshot-scoped computation.
Vector searches load and validate each referenced document once per computation,
rather than repeating its body for every chunk.
The cache is discarded when the snapshot closes; authorization and freshness
checks remain the vault service's responsibility.

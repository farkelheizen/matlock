# matlock-db

SQLite-backed derived-index repository. Public imports include
`DatabaseConfig`, `IndexRepository`, `SQLiteIndexRepository`,
`initialize_repository`, and `open_repository`. It owns schema, transactions,
index binding, and query candidates; it does not read vault files or authorize
requests. Matlock dependency: `matlock-models`. PostgreSQL is not implemented.

Repository callers must close opened repositories. See the repository tests for
transaction, migration, and vault-binding behavior.

Vector candidate pages for the same query reuse a snapshot-scoped computation.
Vector searches load and validate each referenced document once per computation,
rather than repeating its body for every chunk.
The cache is discarded when the snapshot closes; authorization and freshness
checks remain the vault service's responsibility.

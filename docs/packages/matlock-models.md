# matlock-models

Dependency-free shared records and validation. It does not own I/O or policy.
Import `Principal`, `ResourceScope`, `SearchRequest`, `SearchResult`,
`IndexedDocument`, `Chunk`, `IngestReport`, or `ScanResult` from
`matlock_models`. `canonical_relative_path` and `canonical_sha256` validate
boundary values. No Matlock dependencies.

See [architecture](../architecture.md) and the model package tests for
constructor contracts and validation failures.

`SubDocumentField`, `SubDocumentDefinition`, and `SubDocumentBatch` describe
typed extraction columns and validated record batches without depending on a
database backend.

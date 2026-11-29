# matlock-ingest

One-shot and watched ingestion of Markdown into the derived index. Import
`IngestPipeline`, `IngestConfig`, `DocumentContext`, and `VaultWatcher` from
`matlock_ingest`. The same path processing is used for batch and watcher
updates; incomplete inventory must not prune the index. Matlock dependencies:
models, db, fs, text, and history.

The CLI loads optional metadata hooks and passes them in; this package does not
load deployment hooks by name. When configured, ingestion records changed raw
Markdown bytes as observed versions and records confirmed deletions. History
capture does not replace the ingest report or parsing/indexing outcome.

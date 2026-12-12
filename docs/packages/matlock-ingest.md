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

Optional `SubDocumentExtractor` instances pair a typed dataclass with a
Markdown AST hook and a storage definition. Hooks do not receive a database
connection or table. Ingestion executes them before repository replacement;
hook failures leave the previous indexed version intact. Extraction is skipped
when the exact document and parser version are already cached.

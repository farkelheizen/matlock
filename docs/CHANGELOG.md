# Changelog

## Unreleased

- Add the confined `matlock-fs` vault filesystem package with stable snapshots, complete-inventory reporting, atomic publication, and expected-version operations.
- Mark the models, database, filesystem, and text distributions as PEP 561 typed for downstream package checks.
- Add `matlock-text` with strict shared frontmatter parsing, body-preserving serialization, bounded chunking, tokenizer fingerprints, and optional local embeddings.
- Start the Matlock 3 workspace with dependency-free shared domain models.
- Add the SQLite index repository with WAL transactions, schema migration/backfills, vault binding, and deterministic candidate access.

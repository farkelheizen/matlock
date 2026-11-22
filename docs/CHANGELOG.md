# Changelog

## Unreleased

- Add `matlock-vault` with authorized freshness-aware search, privacy disclosure gates, optimistic CRUD, and request budgets.
- Add path-only ACL preauthorization so vault freshness checks can avoid opening definitively denied files.
- Add the confined `matlock-fs` vault filesystem package with stable snapshots, complete-inventory reporting, atomic publication, and expected-version operations.
- Mark the models, database, filesystem, text, and auth distributions as PEP 561 typed for downstream package checks.
- Add `matlock-text` with strict shared frontmatter parsing, body-preserving serialization, bounded chunking, tokenizer fingerprints, and optional local embeddings.
- Add `matlock-auth` with verified OIDC identity, trusted role mapping, versioned ACLs, and bounded caches.
- Start the Matlock 3 workspace with dependency-free shared domain models.
- Add the SQLite index repository with WAL transactions, schema migration/backfills, vault binding, and deterministic candidate access.

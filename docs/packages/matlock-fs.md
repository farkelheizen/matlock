# matlock-fs

Confined vault filesystem operations. Import `VaultFS`, `MarkdownInventory`,
`UnsafePath`, and `ConcurrentModification` from `matlock_fs`. The filesystem
offers bounded snapshots, inventory, atomic publication, and expected-version
operations; use it as a context manager or close it. It does not make
authorization decisions. Matlock dependency: `matlock-models`.

See [security and privacy](../security-and-privacy.md) for guarantees and the
uncoordinated-writer race limitation.

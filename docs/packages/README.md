# Package references

Each package is independently buildable. The CLI composes the services; it is
the normal starting point for end users. These pages describe the exported
surface and responsibilities, not a promise that every internal module is a
stable API. Public imports below come from each package's `__init__.py`.

| Tier | Distribution | Purpose |
| --- | --- | --- |
| 0 | [matlock-models](matlock-models.md) | Shared types and validation. |
| 1 | [matlock-db](matlock-db.md) | SQLite index repository. |
| 1 | [matlock-fs](matlock-fs.md) | Confined vault filesystem. |
| 1 | [matlock-history](matlock-history.md) | Private raw snapshots and mutation/observation history. |
| 1 | [matlock-text](matlock-text.md) | Markdown, chunking, optional embedding. |
| 1 | [matlock-auth](matlock-auth.md) | OIDC identity and policy. |
| 2 | [matlock-vault](matlock-vault.md) | Authorized, freshness-aware search and CRUD. |
| 3 | [matlock-ingest](matlock-ingest.md) | Batch and watched indexing. |
| 3 | [matlock-scan](matlock-scan.md) | Content-addressed scanning. |
| 3 | [matlock-mcp](matlock-mcp.md) | MCP transport and tools. |
| 4 | [matlock-cli](matlock-cli.md) | Configuration, composition, and CLI. |

Dependency direction is downward: tier 1 does not import other tier 1
packages; tier 3 packages do not import each other; MCP must not access the
filesystem or DB directly. See [architecture](../architecture.md).
Release versions are lockstep and internal distribution requirements are
exactly pinned to the same version. Python >=3.11 is required.

After 3.3.0 is actually published, an end user will be able to install the CLI
with `python -m pip install 'matlock-cli==3.3.0'`; this includes the ten
required Matlock distributions. Until publication, use the
[checkout installation](../../README.md#get-started). Optional model-backed
search uses the `matlock-cli[embedding]` extra.

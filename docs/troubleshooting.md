# Troubleshooting

Start with `matlock --help`, `matlock COMMAND --help`, and
`matlock --config path/to/matlock.toml check-config`. Configuration/hook
errors return status 2; handled operation errors return status 1. Avoid sharing
logs, response JSON, config files, tokens, private paths, or note content.

| Symptom | Check |
| --- | --- |
| Vault root missing or inaccessible | The directory must exist and be accessible. Relative paths resolve against the selected config file; `MATLOCK_SECOND_BRAIN_ROOT` must be absolute. |
| Missing or mismatched `vault_id` | Save the ID printed by `init` into config and use the matching vault/index pair. Do not use clone or legacy confirmation unless you have verified its meaning. |
| Unknown configuration key or empty value | Check spelling and TOML types. Explicit empty values fail; `MATLOCK_MCP_CONFIG` has been removed. See [configuration](configuration.md). |
| No search result after an edit | Run `ingest --once` and inspect its report. Changed or missing files are hidden until current; configured scan disclosure can keep them hidden until scans pass. |
| Ingestion leaves an old index entry | Inspect per-file failures. Malformed frontmatter and incomplete inventory can prevent processing; last-good data is not necessarily visible when the live file is stale. |
| `resource_exhausted` | A request exceeded its freshness budget; the entire request fails. Narrow the query or review configured limits rather than expecting partial results. |
| Semantic search fails or has no result | Install the embedding extra, make the model/tokenizer available, use matching model/space/dimensions, and re-ingest after profile changes. |
| Remote startup rejects local trust | Use a separate MCP config with `trusted_local = false`, Google credentials, role mappings, ACLs, HTTPS base origin, and client redirect allowlist. |
| MCP connection/login fails | Check tunnel routing, Google's `/auth/callback`, actual client redirect URI, allowed account, role/ACL, and endpoint path. Do not disable auth or trust forwarded identity to make it work. |
| MCP request fails | Compare the request and tool events in the private access log using their IDs; inspect the matching operation ID in sanitized stderr diagnostics. HTTP 200 does not guarantee tool success. |
| Remote result is absent | Check both `search` and `read` ACLs, current index, scan disclosure status, and enabled tool selection. Denial and missing content can be intentionally indistinguishable. |

Review [security and privacy](security-and-privacy.md) before changing
authorization or scan settings. Real Gemini/Tunnel/OIDC acceptance remains
unverified until the [external checklist](demos/gemini-cloudflare-oidc-acceptance.md)
passes.

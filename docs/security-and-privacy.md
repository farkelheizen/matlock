# Security and privacy

## Trust boundaries

- Local search, ingest, and scan require `auth.trusted_local = true`. This is a
  trust decision for the local process, not authentication. MCP rejects that
  mode and requires configured Google authentication, user-role mappings, and
  ACL rules.
- Remote authorization defaults to deny; explicit deny takes precedence.
  Search results require both search and read permission. Never treat a tunnel
  or forwarded identity header as a substitute for application authentication.
- The filesystem layer confines paths to the configured vault, rejects unsafe
  traversal and links, and uses atomic publication with version checks. External
  uncoordinated writers can still race after the final check.
- A vault result is eligible only when its index profile and live file hash
  match. Missing or stale files are hidden, including from counts and metadata
  results. Request freshness-budget exhaustion fails the request rather than
  returning a partial page. This is not a transaction spanning files and SQLite.

## Scanning is optional and limited

Secret-oriented scanning is not a general sensitivity classifier. Without an
enabled scan-backed disclosure policy, do not claim scanner protection.
When disclosure is enabled, missing, stale, pending, skipped, errored, malformed,
or fingerprint-mismatched scan results fail closed. Scanning is asynchronous:
a committed write may remain hidden until indexing and required scans finish.
The scanner processes document bodies and chunks, **not** paths, frontmatter,
or virtual metadata. Protect those separately using ACLs, policy, and trusted
hooks. No scanner can guarantee detection of all secrets.

## Operational care

Supply secrets through the environment or your secret manager, not TOML,
examples, logs, or repository files. Protect SQLite indexes, OAuth state,
backups, and any logs: derived data may contain private content. Treat hooks as
trusted code; a metadata-merge hook is responsible for caller-specific
authorization of the resulting metadata scope. Review enabled MCP tools and
ACLs before exposing the service. See the [deployment guide](deployment/mcp-google-oidc-cloudflare.md).

The real Gemini GUI through Cloudflare Tunnel with Google OIDC has not been
accepted end-to end. Passing local tests or a simulated MCP demo is not evidence
of real deployment security or acceptance.

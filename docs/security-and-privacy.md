# Security and privacy

## Trust boundaries

- Local search, ingest, scan, and document writes require `auth.trusted_local = true`. This is a
  trust decision for the local process, not authentication. MCP rejects that
  mode and requires at least one configured remote authentication method,
  user-role mappings, and ACL rules. Google remains the default; optional
  static bearer authentication maps all token holders to one configured user.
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

## Static bearer limitations

A static bearer token is a shared credential, not an individual login. Anyone
who obtains it acts as its single configured `[auth.users]` identity and is
limited by that identity's roles, ACLs, enabled tools, and the per-user rate
limit. That limit applies to authenticated tool calls, not failed
authentication attempts; there is no process-wide authentication lockout. Do
not assume the public tunnel or edge limits failed attempts unless those
deployment-specific protections are separately configured. Use Google OAuth
when callers need independent login identity or per-person revocation. A
removed user-role mapping causes future bearer requests to fail authorization;
rotate the credential and restart the service to invalidate the previous
token.

Bearer-only mode does not publish OAuth/protected-resource discovery metadata.
Clients must support setting `Authorization: Bearer <token>` directly; never
put the token in a URL, tool argument, or log. Successful tool-call audit
events record the mapped username and authentication method (`google` or
`bearer`) along with the tool outcome, not the credential.

Bearer authentication requires native TLS for the local listener unless
`allow_bearer_http = true` explicitly permits a trusted loopback HTTP hop. A
public HTTPS tunnel protects only the client-to-tunnel connection; it does not
encrypt a separate plaintext tunnel-to-origin connection. Keep the listener
loopback-only, protect TLS private keys and secret-manager access, and use
native TLS whenever the local origin hop is not fully trusted.

## Operational care

Supply secrets through the environment or your secret manager, not TOML,
examples, logs, or repository files. Protect SQLite indexes, OAuth state,
backups, and any logs: derived data may contain private content. History
snapshots contain exact raw Markdown bytes and can include secrets or deleted
content; event logs include paths, hashes, principal identifiers, and operation
status. Keep the configured `[state].dir` on a private local filesystem: the
history store uses `0700` directories and `0600` files, and rejects unsafe
links and permissions. These modes do not replace host-level access controls,
encrypted backups, or secure disposal.

MCP access logs include authenticated usernames and operation metadata. The
optional `[mcp].log_paths` setting adds validated document paths and search
patterns to both the private access file and stderr tool events, including
authenticated calls that are subsequently denied. It is off by default. Some
history-failure diagnostics and history events contain paths independently of
this option. Access logs omit request bodies, credentials, query strings, and
client IPs. Rotation limits ordinary file growth but is not secure deletion.

History and restore commands are local operator operations that require
`auth.trusted_local = true`; trusted-local mode is not remote authentication.
Restore is not exposed as an MCP tool. Capture is best-effort by default for
ordinary operations; `history.snapshot_failure_policy = "fail_closed"` makes a
failed required pre-image prevent an MCP update/delete or CLI update. Ingest observation
failures do not substitute for the existing ingest result. Retention runs only
when an operator invokes `compact-prune`; compaction may coalesce repeated
observation noise, while mutation, delete, restore, and required transition
events are preserved. A dry-run is available before pruning.

Treat hooks as trusted code; a metadata-merge hook is responsible for
caller-specific authorization of the resulting metadata scope. Review enabled
MCP tools and ACLs before exposing the service. See the
[deployment guide](deployment/mcp-google-oidc-cloudflare.md).

The real Gemini GUI through Cloudflare Tunnel with Google OIDC has not been
accepted end-to end. Passing local tests or a simulated MCP demo is not evidence
of real deployment security or acceptance.

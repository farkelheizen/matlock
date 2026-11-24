# MCP deployment: Google OIDC and Cloudflare Tunnel

**Status:** This describes the intended configuration, not a passed deployment
acceptance. The [real Gemini acceptance run](../demos/gemini-cloudflare-oidc-acceptance.md)
requires access to the actual client, tunnel, and Google account.

## Prerequisites

- An initialized, populated index with a configured, matching `vault_id`.
  Use a separate trusted-local configuration for local `init` and `ingest`;
  remote MCP must not use `trusted_local = true`.
- A public HTTPS origin and Cloudflare Tunnel routing that origin to the
  loopback MCP origin, default `http://127.0.0.1:8081`. Keep the origin bound to
  loopback. `base_url` is an HTTPS **origin**, not an `/mcp` path.
- A Google OAuth client configured for the public origin's
  `/auth/callback`; verify the callback in your deployed FastMCP version.
  Supply the real client ID, secret, and an independent signing key using your
  deployment's secure secret mechanism. Never commit them.
- Identify the MCP client's actual redirect URI separately from Google's
  upstream callback; allow only the client's required redirect URI(s).
  The client's redirect behavior must be confirmed during real acceptance.

## Example remote configuration

Replace the example domain, account, client ID, vault path, ID, and client
redirect URI with your own deployment values. These are illustrative
placeholders, not functional credentials.

```toml
[vault]
root = "vault"
vault_id = "my-local-vault"

[database]
path = "index.sqlite3"

[auth]
trusted_local = false

[auth.users]
"reader@example.test" = ["reader"]

[[auth.rules]]
subject = "role:reader"
actions = ["search", "read"]
effect = "allow"

[mcp]
enabled = true
base_url = "https://matlock.example.test"
google_client_id = "replace-with-google-client-id"
allowed_emails = ["reader@example.test"]
allowed_redirect_uris = ["https://client.example.test/oauth/callback"]
enabled_tools = ["metadata_search", "full_text_search", "get_document"]

[mcp.transport]
host = "127.0.0.1"
port = 8081
path = "/mcp"
```

This example intentionally grants read/search only. No ACL rule means deny;
adding write/delete tools without separately reviewed ACLs does not grant those
actions. Protect the vault, SQLite index, and OAuth state directory. State is
stored in `.matlock/oauth-state` relative to config by default; on POSIX it
must be owned by the process user and inaccessible to group/others.

Inject `MATLOCK_GOOGLE_CLIENT_SECRET` and `MATLOCK_MCP_SIGNING_KEY` through your
secret manager; the signing key must be at least 32 characters. Then run:

```sh
matlock --config remote.toml check-config
matlock --config remote.toml mcp
```

Use the tunnel provider's current instructions to create and route a named
tunnel to the loopback origin. The public MCP endpoint is the HTTPS origin
plus `/mcp`. Limit request sizes and rate limits according to your environment;
the defaults are 8 MiB and 60 calls/minute. Forwarded headers do not establish
identity, and the server disables proxy-header trust. Google is the initial
provider scope; do not assume other OIDC providers are supported as deployments.

OAuth client registration HTTP failures produce a JSON event on standard error with
the HTTP status and a fixed error category. The event excludes redirect URIs,
request bodies, credentials, and provider error descriptions. An
`invalid_redirect_uri` category means a requested client redirect was not
allowed; compare the exact client URI with `allowed_redirect_uris` privately.
`other` or `unavailable` means the response did not contain a recognized error
category.

For a private demo, `MATLOCK_MCP_DIAGNOSTIC_REDIRECTS=1` enables additional
warnings showing rejected redirect origins and paths. It is off by default;
set it to `0` or unset it and restart the server to disable it. URL credentials,
queries, and fragments are omitted, and entries are bounded. **Paths can contain
private identifiers or even secrets**; protect the log, do not share it, and
enable this only temporarily on a trusted system. This setting does not change
redirect validation.

## Validate and stop

Run the [acceptance checklist](../demos/gemini-cloudflare-oidc-acceptance.md)
with a fictional vault. Verify both an authorized read and an unauthorized
denial without logging tokens, note content, or private metadata. Disconnect the
client, stop the tunnel and server, revoke temporary credentials, and remove
temporary state using your normal deployment cleanup procedure. Treat captured
logs and SQLite as sensitive.

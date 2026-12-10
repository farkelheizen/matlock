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

## Optional static bearer token

The existing example above remains Google-only. For bearer-only mode, use a
mapped user and ACL as usual, then add these settings; no Google client
credentials or OIDC configuration are needed:

```toml
[mcp]
enabled = true
google_enabled = false
bearer_enabled = true
bearer_username = "reader@example.test"
base_url = "https://matlock.example.test"
enabled_tools = ["metadata_search", "full_text_search", "get_document"]

[mcp.transport]
host = "127.0.0.1"
port = 8081
path = "/mcp"
tls_certfile = "/etc/matlock/tls/fullchain.pem"
tls_keyfile = "/etc/matlock/tls/private-key.pem"
```

The selected `bearer_username` must exist in `[auth.users]`. Every holder of
the token receives that identity's roles and is subject to the same ACLs,
enabled tools, and per-user rate limit. Keep the existing `base_url` as the
public HTTPS origin. Native TLS requires a matching certificate/key pair; the
peer connecting to the loopback origin (such as the tunnel connector) must
verify the certificate against its origin hostname.

Generate a high-entropy token (at least 32 random bytes, for example
`openssl rand -hex 32`) and provide it only through a secret manager or the
service environment as `MATLOCK_MCP_BEARER_TOKEN`. Do not put it in TOML,
command-line arguments, shell history, URLs, logs, or repository files. If
`bearer_token_env` names a different environment variable, provide the token
under that name instead. Matlock rejects tokens shorter than 32 bytes. The
MCP client must send `Authorization: Bearer <token>` directly. Bearer-only
mode intentionally publishes no OAuth/protected-resource discovery metadata,
so clients that require OAuth discovery cannot use this mode.

For VS Code Copilot HTTP server configuration, use an environment reference
instead of storing the token in the configuration:

```json
"headers": {
  "Authorization": "Bearer ${MATLOCK_MCP_BEARER_TOKEN}"
}
```

That variable must be available to the process running the connecting Copilot
client; the server's environment is not forwarded to VS Code. Native Copilot
HTTP headers do not automatically receive values from editor input prompts or
SecretStorage. Use a credential mechanism supported by your client and do not
commit a real token.

To run both methods, leave `google_enabled` enabled (the default), set
`bearer_enabled = true`, and configure `bearer_username` plus the bearer token
environment variable. The Google client ID, secret, signing key, and allowed
redirects remain required for Google login; bearer callers use the direct
Authorization header. Existing Google-only deployments need no new settings.

When native TLS is not configured, `allow_bearer_http = true` is an explicit
opt-in to a trusted loopback HTTP origin hop. The server still binds only to a
loopback IP. Public HTTPS at Cloudflare does not encrypt a separate
plain-HTTP connector-to-origin hop; use native TLS and the tunnel connector's
origin-certificate verification when that hop is not fully trusted.

Rotate the token by updating the secret and client header together, then
restarting Matlock; the previous token is no longer accepted after restart.
Removing the mapped user's `[auth.users]` entry also makes subsequent bearer
requests fail authorization. Tool-call audit events record the mapped username,
the authentication method, and the outcome, never the token.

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

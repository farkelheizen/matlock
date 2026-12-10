# Local MCP and concurrent ingestion

**Outcome:** run Matlock's HTTP MCP server locally while its ingestion watcher
continuously indexes the selected demo vault.

## Requirements

- The locked Matlock workspace dependencies.
- `kch`, `dsec`, and `evar`, with the operator's existing local profile selected
  outside this repository.
- A disposable local profile that uses an isolated demo vault and index, enables
  the MCP server, and binds it only to loopback.
- Select an OIDC-enabled profile for one run and a bearer-only profile for the
  other. Actual credentials and local settings stay outside this repository.

Do not run the demo against a real vault, shared index, or the Bill2 deployment.
The runner does not create or modify configuration. Its own status messages
show the authentication mode and aggregate ingestion counts; the server and
watcher may also produce logs.

## Example profiles

These are fictional, non-secret examples, not your local settings. Copy each
profile to a separate private directory outside the repository. Create its
`vault` directory and add fictional notes. Relative vault, database, and state
paths are resolved from the directory containing the TOML file. Use a new,
separate index and state directory for each profile; do not reuse an existing
deployment's index or OAuth state.

### Bearer only

```toml
[vault]
root = "vault"
vault_id = "demo-bearer-vault"

[database]
path = "index.sqlite3"

[state]
dir = ".matlock"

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
google_enabled = false
bearer_enabled = true
bearer_username = "reader@example.test"
base_url = "http://127.0.0.1:8082"
allow_bearer_http = true
enabled_tools = ["metadata_search", "full_text_search", "get_document"]

[mcp.transport]
host = "127.0.0.1"
port = 8082
path = "/mcp"
```

Provide a newly generated high-entropy token through the secret workflow as
`MATLOCK_MCP_BEARER_TOKEN`; never put its value in TOML, command arguments,
shell history, or logs. The client must supply the same token separately.
This example explicitly opts into plaintext HTTP for a trusted loopback hop;
do not expose it through a tunnel. For TLS and token requirements, see
[configuration](../configuration.md#optional-static-bearer-authentication).

### Google OIDC

```toml
[vault]
root = "vault"
vault_id = "demo-oidc-vault"

[database]
path = "index.sqlite3"

[state]
dir = ".matlock"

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
google_enabled = true
bearer_enabled = false
base_url = "https://matlock.example.test"
allowed_emails = ["reader@example.test"]
allowed_redirect_uris = ["https://client.example.test/oauth/callback"]
enabled_tools = ["metadata_search", "full_text_search", "get_document"]

[mcp.transport]
host = "127.0.0.1"
port = 8083
path = "/mcp"
```

Replace the fictional origin, email, and client redirect URI with the values for
your own isolated OAuth setup. Supply the Google client ID as the non-secret
`MATLOCK_GOOGLE_CLIENT_ID` setting, and inject `MATLOCK_GOOGLE_CLIENT_SECRET`
and `MATLOCK_MCP_SIGNING_KEY` through the secret workflow. A real login requires
a working HTTPS origin routed to this demo's loopback listener, a Google OAuth
client with that origin's `/auth/callback` registered, and the connecting MCP
client's redirect URI allowed above. Use a separate setup, not the existing
Bill2 tunnel or OAuth state. See the [OIDC deployment guide](../deployment/mcp-google-oidc-cloudflare.md).

## Run

Select the desired TOML file via `MATLOCK_CONFIG` in the environment passed to
the commands below. Use your own `evar` scope for non-secret settings and your
own `kch`/`dsec` manifest and target to inject credentials, without printing
them. Check inherited `MATLOCK_*` variables: they can override the selected
file. Choose an unused port and verify the paths in the private `check-config`
output before initializing the new index. If you change the bearer-only port,
also update its `base_url` to match.

From the repository root, with the selected profile and credentials supplied
through your local workflow:

```sh
uv run --locked --all-packages matlock check-config
uv run --locked --all-packages matlock init
uv run --locked --all-packages python docs/demos/local_mcp_concurrency.py
```

Initialize each profile's new index once. Run the demo with OIDC enabled, then
select the bearer-only profile externally and run it again. The server and
watcher are separate processes using the same selected profile. The runner
refuses non-loopback MCP binds and stops both processes when interrupted. Make
a change to a fictional note in the disposable demo vault to observe ingestion
progress while the MCP server is available.

If the profile cannot be loaded, inspect it privately with the normal Matlock
configuration check; do not copy its values into this repository.

# Configuration reference

Matlock reads TOML, selected `MATLOCK_*` environment variables, and repeatable
CLI `--set section.key=TOML_VALUE` overrides. Unknown keys, invalid types, and
explicitly empty environment values are errors. Never place secrets in TOML
or pass them with `--set`: Google client secret and MCP signing key are
environment-only.

## Precedence and paths

The config path is selected by `--config`, then `MATLOCK_CONFIG`, then
`./matlock.toml`. An explicitly selected missing file is an error. For most
settings, precedence is CLI `--set` > environment > TOML > default. Paths in
TOML and `--set` are relative to the selected config file's directory unless
absolute. `MATLOCK_SECOND_BRAIN_ROOT` must be an accessible absolute directory.

**Implementation exception:** when present, `MATLOCK_GOOGLE_CLIENT_ID`,
`MATLOCK_GOOGLE_ALLOWED_EMAILS`, `MATLOCK_MCP_ALLOWED_REDIRECT_URIS`,
`MATLOCK_MCP_RATE_LIMIT_PER_MINUTE`, and `MATLOCK_FILE_ACL_POLICY_PATH` are
read directly from the environment and take precedence over the equivalent
`--set` value too. Avoid setting both until this is reconciled. The removed
`MATLOCK_MCP_CONFIG` is rejected; use `MATLOCK_CONFIG`.

## Minimal local configuration

```toml
[vault]
root = "vault"
vault_id = "my-local-vault"

[database]
path = "index.sqlite3"

[state]
dir = ".matlock"

[history]
snapshot_failure_policy = "best_effort"
min_snapshot_age_days = 14
min_versions_per_path = 5

[auth]
trusted_local = true
```

The root directory must exist. `matlock init` creates the index and binds the
configured ID; a generated ID from `init` must be added to config for normal
startup. The default database path is `.matlock/index.sqlite3` relative to the
config file. Never reassign an index to a different vault without explicitly
verifying a clone; see [CLI](cli.md).

History storage defaults to `<state.dir>/history` (therefore
`.matlock/history` beside the config file). History capture is enabled; there
is no enable/disable switch. The database path remains independently
configurable and retains its existing default.

## Tables and defaults

| Table | Keys and behavior |
| --- | --- |
| `[vault]` | `root` (required), `vault_id` (required for normal startup). |
| `[state]` | `dir = ".matlock"`; base directory for private Matlock state, resolved relative to the config file. |
| `[history]` | `snapshot_failure_policy = "best_effort"` or `"fail_closed"`; `min_snapshot_age_days = 14` (1–36500); `min_versions_per_path = 5` (1–100000). Retention floors apply when the operator explicitly runs `compact-prune`. |
| `[database]` | `path`; `busy_timeout_ms = 5000` (1–60000); `busy_retry_attempts = 3` (1–3). |
| `[text]` | `max_file_bytes = 1310720`, `max_frontmatter_bytes = 262144`, `max_metadata_bytes = 65536`, `max_body_bytes = 1048576`, `max_depth = 16`. |
| `[ingest]` | `reconciliation_interval = 300`, `file_attempts = 3`, `backoff_base = 1`, `backoff_cap = 30`, `coalesce_window = 0.2`, `queue_poll_interval = 0.5`; durations are seconds. |
| `[ingest.chunking]` | `target_tokens = 400`, `max_tokens = 512`, `overlap_tokens = 50`; overlap must be smaller than target, and target no greater than maximum. |
| `[embedding]` | `enabled = false`; optional `model_name`, `dimensions`, `max_input_tokens`, `cache_dir`, `space`. Defaults when enabled are `BAAI/bge-small-en-v1.5`, 384 dimensions, and 512 input tokens; default space is model name. |
| `[auth]` | `trusted_local = false`; Google settings include `issuer`, `audience`, `discovery_url`, `jwks_uri`, `jwks_ttl_seconds`, `identity_ttl_seconds`, `policy_path`, and `rules`. |
| `[auth.users]` | Maps verified user names to arrays of roles. |
| `[scan]` | `enabled = false`, `disclosure_enabled = false`, `scanner_identity`, `scanner_version`, `max_content_bytes = 1048576`, `batch_size = 100`; optional `prompt`, `prompt_file`, `auditor`, hooks, heuristic rules, and attribute hooks. |
| `[vault.policy]` | `freshness_max_bytes = 67108864`, `freshness_max_files = 10000`, and `attribute_filter_allowlist`. |
| `[mcp]` | `enabled = false`, `google_enabled = true`; Google `base_url`, `google_client_id`, `allowed_emails`, `allowed_redirect_uris`, `state_dir`; shared `enabled_tools`, `rate_limit_per_minute`, `max_argument_bytes`, and `name`. |
| `[mcp.transport]` | Google listener: `host = "127.0.0.1"`, `port = 8081`, `path = "/mcp"`, `max_request_bytes = 8388608`. Host must be a loopback IP. |
| `[mcp.local]` | `enabled = false`; local `host = "127.0.0.1"`, `port = 8082`, `path = "/mcp"`, `max_request_bytes = 8388608`, `base_url` (defaults to the listener HTTP origin), `credential_file` (required), `state_dir = ".matlock/local-oauth-state"`, `allowed_redirect_uris` (required), and `registration_only_redirect_uris = []`. |

The default MCP tool set includes `put_document_metadata` and
`put_document_body`. Explicit `enabled_tools` lists do not gain additional
tools automatically; include either name deliberately and configure suitable
ACLs before exposing writes. See the [MCP tool reference](packages/matlock-mcp.md#document-writes).

## Local OAuth listener

The Google and local OAuth listeners can be enabled independently; when MCP
is enabled at least one must be enabled. Existing configurations default to
Google only. When Google is disabled its credentials are not required.
Both listeners use the same users, roles, ACLs, hooks, and enabled tools.
They must use different socket addresses. A tunnel must route **only** to the
Google listener, never to the local listener. The shared `max_argument_bytes`
must not exceed either enabled listener's `max_request_bytes`.

For example, add the following to a configuration with an initialized vault
and index, replacing the redirect with the actual client callback:

```toml
[auth.users]
alice = ["reader"]

[[auth.rules]]
subject = "role:reader"
actions = ["search", "read"]
effect = "allow"

[mcp]
enabled = true
google_enabled = false

[mcp.local]
enabled = true
credential_file = "private/accounts.json"
allowed_redirect_uris = ["http://127.0.0.1:*/callback"]
```

Create the credential file's parent directory with owner-only permissions
before provisioning an account. Credential and local state storage currently
require POSIX owner-only permissions and fail closed on unsupported platforms.
Credentials are salted scrypt hashes; the password is requested interactively,
not placed in TOML. Unversioned credential records from earlier development
builds are upgraded after a successful sign-in. `allowed_redirect_uris` is an
explicit allowlist; loopback wildcard ports are supported for `localhost` and
`127.0.0.1`. Do not allow
redirects you do not trust.

Some clients register additional callbacks that they do not use locally. To
accept their metadata without allowing those callbacks to receive authorization
responses, optionally list their exact URIs in `registration_only_redirect_uris`.
These entries do not by themselves authorize a redirect; `allowed_redirect_uris`
remains the authorization allowlist, including when a URI appears in both
lists. Wildcards are not supported in the registration-only
list. When it is nonempty, every authorization request must explicitly supply
an allowed `redirect_uri`. Registration and authorization are still subject to
the client's registered redirect URIs.

For example, the installed VS Code desktop client was observed registering the
following additional callbacks; actual end-to-end compatibility remains
unverified:

```toml
[mcp.local]
allowed_redirect_uris = ["http://127.0.0.1:*"]
registration_only_redirect_uris = [
  "http://127.0.0.1/",
  "https://vscode.dev/redirect",
  "https://insiders.vscode.dev/redirect",
]
```

The client may fall back to another loopback port if its preferred callback port
is occupied. Authorization still requires the selected URI to match the
client's registration, so that fallback may fail.

The local listener uses HTTP on the same host, not TLS. It rejects unexpected
Host and Origin headers, but loopback is not a security boundary against other
processes running as the same user. Grants and client registrations are held
in memory and are invalidated on restart. Access tokens last 15 minutes and
refresh tokens last 24 hours; refresh rotates tokens and replay revokes the
active token family. Password changes and account removal invalidate that
user's grants on subsequent checks. VS Code compatibility has not been
accepted end-to-end. See [security and privacy](security-and-privacy.md).

`scan.enabled` is parsed, but is not consulted when dispatching `matlock scan`
or enabling disclosure in the current implementation. The command runs a scan;
`scan.disclosure_enabled` independently controls vault disclosure enforcement.
There is no automatic background scanner implied by either setting.

## ACLs and hooks

ACL rules may be inline as `[[auth.rules]]` or in a separate TOML file with
`[[rules]]`, selected by `auth.policy_path` or `MATLOCK_FILE_ACL_POLICY_PATH`;
do not use both inline and file rules. Each rule has `subject` (`*`, `user:...`,
or `role:...`), `actions` (search/read/write/delete), `effect` (`allow` or
`deny`), and optional canonical `path_prefix`, `content_type`, or `project`.
Default deny and explicit-deny precedence apply. Search requires search and
read; metadata-scoped write rules require a trusted merge hook.

Hook references use `module:function`. Supported locations include
`ingest.hooks.metadata`, `vault.hooks.merge_metadata`,
`vault.hooks.read_sanitize`, `mcp.hooks.pre_call` (array),
`scan.hooks.pre_scan`, `prompt_context`, `risk_policy`, `post_scan`,
`scan.heuristic_rules`, and `scan.attribute_hooks`. Modules must be importable
and have inspectable Python source. Hook signatures and async/sync requirements
are validated at startup. Hooks are trusted code. Scan prompts must contain
`{content}` and require an auditor; choose `prompt` or `prompt_file`, not both.

## Environment variables

| Variable | Purpose |
| --- | --- |
| `MATLOCK_CONFIG` | Config file path. |
| `MATLOCK_SECOND_BRAIN_ROOT` | Absolute vault root. |
| `MATLOCK_MCP_BASE_URL`, `MATLOCK_MCP_STATE_DIR` | Public HTTPS origin and OAuth state directory. |
| `MATLOCK_MCP_ALLOWED_REDIRECT_URIS`, `MATLOCK_MCP_ENABLED_TOOLS`, `MATLOCK_GOOGLE_ALLOWED_EMAILS` | Comma-separated lists. |
| `MATLOCK_MCP_RATE_LIMIT_PER_MINUTE` | Positive per-minute limit. |
| `MATLOCK_MCP_DIAGNOSTIC_REDIRECTS` | Set to `1` to log rejected redirect origins and paths for troubleshooting; `0` or unset disables it. See the deployment guide's privacy warning. |
| `MATLOCK_GOOGLE_CLIENT_ID` | Google OAuth client ID. |
| `MATLOCK_GOOGLE_CLIENT_SECRET`, `MATLOCK_MCP_SIGNING_KEY` | Required when the Google listener is enabled; signing key must be at least 32 characters. |
| `MATLOCK_FILE_ACL_POLICY_PATH` | Separate TOML ACL rules file. |
| `MATLOCK_INDEX_VAULT_ATTESTED` | Explicit confirmation for a verified unbound legacy index; never bypasses ID validation. |

See the [deployment guide](deployment/mcp-google-oidc-cloudflare.md) for a
remote example, secret handling, and limitations.

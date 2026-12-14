# Configuration reference

Matlock reads TOML, selected `MATLOCK_*` environment variables, and repeatable
CLI `--set section.key=TOML_VALUE` overrides. Unknown keys, invalid types, and
explicitly empty environment values are errors. Never place secrets in TOML
or pass them with `--set`: Google client secret, MCP signing key, and the
optional static MCP bearer token are environment-only.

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
| `[[ingest.extractors]]` | Optional typed Markdown extraction hook, record type, parser identity/version, SQLite table, and `auto_create` (default `false`); see below. |
| `[embedding]` | `enabled = false`; optional `model_name`, `dimensions`, `max_input_tokens`, `cache_dir`, `space`. Defaults when enabled are `BAAI/bge-small-en-v1.5`, 384 dimensions, and 512 input tokens; default space is model name. |
| `[auth]` | `trusted_local = false`; remote settings include `issuer`, `audience`, `discovery_url`, `jwks_uri`, `jwks_ttl_seconds`, `identity_ttl_seconds`, `policy_path`, and `rules`. Google is the supported OIDC provider; MCP also supports an optional static bearer method. |
| `[auth.users]` | Maps verified user names to arrays of roles. |
| `[scan]` | `enabled = false`, `disclosure_enabled = false`, `scanner_identity`, `scanner_version`, `max_content_bytes = 1048576`, `batch_size = 100`; optional `prompt`, `prompt_file`, `auditor`, hooks, heuristic rules, and attribute hooks. |
| `[vault.policy]` | `freshness_max_bytes = 67108864`, `freshness_max_files = 10000`, and `attribute_filter_allowlist`. |
| `[mcp]` | `enabled = false`; `google_enabled = true`, `bearer_enabled = false`; `bearer_username`, `bearer_token_env = "MATLOCK_MCP_BEARER_TOKEN"`, and `allow_bearer_http = false`; Google settings include `base_url`, `google_client_id`, `allowed_emails`, `allowed_redirect_uris`, and `state_dir`; also `enabled_tools`, `rate_limit_per_minute`, `max_argument_bytes`, and `name`. |
| `[mcp.transport]` | `host = "127.0.0.1"`, `port = 8081`, `path = "/mcp"`, `max_request_bytes = 8388608`; optional paired `tls_certfile` and `tls_keyfile` paths enable native TLS. Host must be a loopback IP. |

## Sub-document extractors

Each configured synchronous hook receives an immutable Markdown AST and returns
a list of instances of its configured dataclass. Its annotations define SQLite
columns: `str`, `int`, `float`, `bool`, and nullable forms such as
`str | None` are supported. Include a non-null `sub_document_id: str`; IDs must
be unique for that document and extractor version. Return an empty list for
zero items. Hooks are trusted Python code, not sandboxed, and must be
deterministic and independent of file path and external state.

```toml
[[ingest.extractors]]
hook = "matlock_ingest.header_parser_example:extract"
record_type = "matlock_ingest.header_parser_example:Header"
parser_id = "header-parser-example"
parser_version = "0.1.2"
table = "headers"
auto_create = true
```

The CLI loads hooks and derives column metadata; database code owns SQL and
transactions. `auto_create = true` creates a missing compatible table;
otherwise it must already exist. Existing incompatible tables are rejected,
not modified. A parser ID stays bound to its table. Give each extractor a
distinct parser ID and table, and change `parser_version` when its code,
record schema, or output-affecting parser semantics change. The stored
implementation fingerprint enforces this for detected changes.

For a pre-created header table, use SQLite DDL such as the following after
initializing the index and set `auto_create = false`:

```sql
CREATE TABLE headers (
    doc_sha256 TEXT NOT NULL,
    parser_name TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    sub_document_id TEXT NOT NULL,
    parent_header_id TEXT,
    header_text TEXT NOT NULL,
    level INTEGER NOT NULL,
    ord_pos INTEGER NOT NULL,
    PRIMARY KEY (doc_sha256, parser_name, parser_version, sub_document_id),
    FOREIGN KEY (doc_sha256, parser_name, parser_version)
        REFERENCES sub_document_versions(doc_sha256, parser_name, parser_version)
        ON DELETE CASCADE
);
```

The stored `parser_name` is the configured `parser_id`. Integers are signed
64-bit; floats must be finite. Text fields are limited to 1 MiB and IDs to
512 UTF-8 bytes. An extractor may return at most 100,000 records.

Versions are cached by raw-file SHA-256, parser ID and parser version, including
empty results. A change to an extractor's configuration forces re-indexing;
reverting identical content can reuse cached output. Errors preserve the last
complete index state. Old versions can contain sensitive derived data after
the file changes or is deleted: protect the index and its backups accordingly.
The [header demo](demos/sub-document-headers.md) demonstrates the feature.

An explicit `[embedding] enabled = false` selects FTS-only mode even when
vector, semantic, or hybrid MCP tools are selected. This mode does not construct
or download an embedding model or tokenizer. The selected vector and semantic
tools remain registered but return an unavailable error; hybrid search uses
FTS. If `enabled` is omitted, selecting one of those tools preserves legacy
implicit embedding enablement.

Do not switch an existing database between FTS-only and neural modes or change
its embedding model/dimensions in place. Configure a separate database path,
run `matlock init` and `matlock ingest --once`, and review the ingestion report
before using the new index. Scan-derived disclosure attributes belong to that
separate index and may need to be scanned again before content becomes visible.

The default MCP tool set includes `put_document_metadata` and
`put_document_body`. Explicit `enabled_tools` lists do not gain additional
tools automatically; include either name deliberately and configure suitable
ACLs before exposing writes. See the [MCP tool reference](packages/matlock-mcp.md#document-writes).

## MCP access logs

The CLI writes MCP access events to `[state].dir/logs/mcp-access.jsonl` and
continues to write tool-call events to stderr. The state and log directories
must be private and owned by the process user; newly created directories use
`0700` and log files use `0600`. Startup fails if the log cannot be opened
safely. The log rotates when the next event would exceed 10 MB (10,000,000
bytes), keeping five
backups (`.1` through `.5`).

Document paths and search path patterns are omitted from access events by
default. To enable them in these private logs:

```toml
[mcp]
log_paths = true
```

This setting also exposes those values in tool-call events on stderr. Only
validated, bounded values after any pre-call hook are recorded; authenticated
calls can still be denied. Other existing diagnostics and history events may
contain paths regardless of this setting. Protect both outputs and the
separate mutation history. See [MCP access logging](packages/matlock-mcp.md#mcp-access-logging)
for event fields and failure behavior.

## Optional static bearer authentication

Google remains enabled by default, so existing Google-only configurations
continue to work unchanged. Set `bearer_enabled = true` to add a static bearer
credential alongside Google, or set both `google_enabled = false` and
`bearer_enabled = true` for bearer-only operation. At least one method must be
enabled. Combined mode still requires the existing Google configuration and
also requires the bearer settings below.

Bearer authentication maps every holder of the token to one configured
`[auth.users]` identity. That identity's roles and the existing `[auth.rules]`
ACLs decide access; the token does not carry client-selected usernames or
roles. The username must already be mapped, and removing that mapping causes
subsequent bearer requests to fail authorization. The per-user rate limit is
shared with Google calls for the same mapped user.

Example bearer-only settings (add the ordinary `[vault]`, `[database]`,
`[state]`, and ACL settings required by your installation):

```toml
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
base_url = "https://matlock.example.test"
enabled_tools = ["metadata_search", "full_text_search", "get_document"]

[mcp.transport]
host = "127.0.0.1"
port = 8081
path = "/mcp"
tls_certfile = "/etc/matlock/tls/fullchain.pem"
tls_keyfile = "/etc/matlock/tls/private-key.pem"
```

Provide a high-entropy token (at least 32 random bytes; for example, generate
one with `openssl rand -hex 32`) through the environment variable named by
`bearer_token_env`, which defaults to `MATLOCK_MCP_BEARER_TOKEN`. Keep it in a
secret manager or service environment, never TOML, `--set`, command history,
logs, or source control. The token is validated and only its SHA-256 digest is
retained by the application; values shorter than 32 bytes are rejected, and
the secret remains available to the process environment. Rotate it by updating
the secret and client header together, then
restarting the service; the previous token is no longer accepted after restart.
Restarting terminates active MCP sessions but cannot undo operations that have
already completed.

Bearer-only mode uses a static credential, not an OAuth login flow. It
publishes no OAuth/protected-resource discovery metadata, so configure the MCP
client to send `Authorization: Bearer <token>` directly; clients that require
OAuth discovery are not compatible with bearer-only mode. Combined mode keeps
Google's OAuth discovery/login support and also accepts the bearer header.
Neither mode changes which tools are enabled or the ACL checks.

For VS Code Copilot HTTP server configuration, use an environment reference
rather than a literal token, for example:

```json
"headers": {
  "Authorization": "Bearer ${MATLOCK_MCP_BEARER_TOKEN}"
}
```

The variable must be available to the process running the connecting Copilot
client; the Matlock server's environment is not forwarded to the client.
Editor input prompts or SecretStorage values are not automatically available
to native Copilot HTTP headers. Choose a credential mechanism supported by the
client, and do not commit a real token in workspace configuration.

Bearer credentials require native TLS on the loopback listener unless
`allow_bearer_http = true` is explicitly set. Native TLS requires both
certificate and key paths; the pair is validated at startup and the peer
connecting to the loopback origin must verify a certificate valid for its
origin hostname. The listener remains loopback-only. The HTTP opt-in is for a
deliberately trusted local origin hop only: public HTTPS at a tunnel does not
encrypt a separate plain-HTTP hop from the tunnel connector to Matlock.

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
| `MATLOCK_MCP_BEARER_TOKEN` | Default secret environment variable for the static bearer credential; override its name with `mcp.bearer_token_env`. |
| `MATLOCK_MCP_DIAGNOSTIC_REDIRECTS` | Set to `1` to log rejected redirect origins and paths for troubleshooting; `0` or unset disables it. See the deployment guide's privacy warning. |
| `MATLOCK_GOOGLE_CLIENT_ID` | Google OAuth client ID. |
| `MATLOCK_GOOGLE_CLIENT_SECRET`, `MATLOCK_MCP_SIGNING_KEY` | Required secrets when Google authentication is enabled; signing key must be at least 32 characters. |
| `MATLOCK_FILE_ACL_POLICY_PATH` | Separate TOML ACL rules file. |
| `MATLOCK_INDEX_VAULT_ATTESTED` | Explicit confirmation for a verified unbound legacy index; never bypasses ID validation. |

See the [deployment guide](deployment/mcp-google-oidc-cloudflare.md) for a
remote example, secret handling, and limitations.

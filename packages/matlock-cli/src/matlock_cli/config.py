from __future__ import annotations

import math
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from matlock_auth import ACLRule, OIDCConfig, RuleEffect
from matlock_db import DatabaseConfig
from matlock_ingest import IngestConfig
from matlock_mcp import MCPServerConfig, MCPTransportConfig
from matlock_mcp.config import DEFAULT_TOOLS, VECTOR_TOOLS, bearer_token_digest
from matlock_scan import ScannerConfig
from matlock_text import ChunkOptions, EmbeddingConfig, TextConfig
from matlock_vault import FreshnessBudget

_TOP_LEVEL_KEYS = frozenset(
    {
        "vault",
        "state",
        "history",
        "database",
        "text",
        "ingest",
        "embedding",
        "auth",
        "scan",
        "mcp",
        "audit",
    }
)
_SECRET_KEYS = frozenset(
    {"client_secret", "google_client_secret", "signing_key", "bearer_token"}
)
_ENV_FIELDS: dict[str, tuple[str, ...]] = {
    "MATLOCK_SECOND_BRAIN_ROOT": ("vault", "root"),
    "MATLOCK_MCP_BASE_URL": ("mcp", "base_url"),
    "MATLOCK_MCP_STATE_DIR": ("mcp", "state_dir"),
    "MATLOCK_MCP_ALLOWED_REDIRECT_URIS": ("mcp", "allowed_redirect_uris"),
    "MATLOCK_MCP_RATE_LIMIT_PER_MINUTE": ("mcp", "rate_limit_per_minute"),
    "MATLOCK_MCP_ENABLED_TOOLS": ("mcp", "enabled_tools"),
    "MATLOCK_GOOGLE_ALLOWED_EMAILS": ("mcp", "allowed_emails"),
    "MATLOCK_GOOGLE_CLIENT_ID": ("mcp", "google_client_id"),
}
_COMMA_LIST_ENV = frozenset(
    {
        "MATLOCK_MCP_ALLOWED_REDIRECT_URIS",
        "MATLOCK_MCP_ENABLED_TOOLS",
        "MATLOCK_GOOGLE_ALLOWED_EMAILS",
    }
)


class ConfigurationError(ValueError):
    """Raised when the unified Matlock configuration is invalid."""


@dataclass(frozen=True, slots=True)
class VaultConfig:
    root: Path
    vault_id: str | None = None


@dataclass(frozen=True, slots=True)
class DatabaseOptions:
    path: Path
    busy_timeout_ms: int = 5000
    busy_retry_attempts: int = 3


@dataclass(frozen=True, slots=True)
class StateOptions:
    directory: Path


@dataclass(frozen=True, slots=True)
class HistoryOptions:
    snapshot_failure_policy: str
    min_snapshot_age_days: int
    min_versions_per_path: int


@dataclass(frozen=True, slots=True)
class AuthOptions:
    trusted_local: bool
    oidc: OIDCConfig | None
    user_roles: Mapping[str, frozenset[str]]
    rules: tuple[ACLRule, ...]


@dataclass(frozen=True, slots=True)
class AttributeHookOptions:
    name: str
    module: str
    allowlisted_keys: frozenset[str]


@dataclass(frozen=True, slots=True)
class ExtractorOptions:
    hook: str
    record_type: str
    parser_id: str
    parser_version: str
    table: str
    auto_create: bool


@dataclass(frozen=True, slots=True)
class ScanOptions:
    enabled: bool
    config: ScannerConfig
    prompt_template: str | None
    auditor: str | None
    hooks: Mapping[str, str]
    attribute_hooks: tuple[AttributeHookOptions, ...]
    heuristic_rules: Mapping[str, str]
    disclosure_enabled: bool


@dataclass(frozen=True, slots=True)
class HookReferences:
    metadata: str | None
    merge_metadata: str | None
    read_sanitize: str | None
    mcp_pre_call: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AppConfig:
    config_path: Path
    vault: VaultConfig
    state: StateOptions
    history: HistoryOptions
    database: DatabaseOptions
    text: TextConfig
    chunking: ChunkOptions
    ingest: IngestConfig
    embedding: EmbeddingConfig | None
    embedding_space: str | None
    auth: AuthOptions
    scan: ScanOptions
    hooks: HookReferences
    extractors: tuple[ExtractorOptions, ...]
    freshness_budget: FreshnessBudget
    attribute_filter_allowlist: Mapping[str, tuple[str, ...]]
    mcp: MCPServerConfig | None
    legacy_binding_confirmed: bool

    def database_config(
        self,
        vault_id: str,
        *,
        embedding_identity: str | None = None,
        embedding_model: str | None = None,
        embedding_version: str | None = None,
    ) -> DatabaseConfig:
        dimensions = None if self.embedding is None else self.embedding.dimensions
        space = None if self.embedding is None else self.embedding_space
        return DatabaseConfig(
            self.database.path,
            vault_id,
            self.database.busy_timeout_ms,
            self.database.busy_retry_attempts,
            dimensions,
            space,
            embedding_identity,
            embedding_model,
            embedding_version,
        )


def resolve_config_path(
    cli_path: str | os.PathLike[str] | None,
    env: Mapping[str, str],
    *,
    cwd: Path | None = None,
) -> Path:
    if cli_path is not None:
        value = os.fspath(cli_path)
        if not value:
            raise ConfigurationError("--config must not be empty")
    elif "MATLOCK_CONFIG" in env:
        value = env["MATLOCK_CONFIG"]
        if not value:
            raise ConfigurationError("MATLOCK_CONFIG must not be empty")
    else:
        value = "matlock.toml"
    selected = Path(value).expanduser()
    if not selected.is_absolute():
        selected = (Path.cwd() if cwd is None else cwd) / selected
    return selected.resolve()


def parse_cli_overrides(values: tuple[str, ...] | list[str]) -> dict[str, object]:
    overrides: dict[str, object] = {}
    for item in values:
        key, separator, raw_value = item.partition("=")
        if not separator or not key or not raw_value:
            raise ConfigurationError("--set values must use section.key=TOML_VALUE")
        try:
            parsed = tomllib.loads(f"value = {raw_value}")
        except tomllib.TOMLDecodeError as exc:
            raise ConfigurationError(f"Invalid --set value for {key}") from exc
        overrides[key] = parsed["value"]
    return overrides


def load_config(
    path: str | os.PathLike[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, object] | None = None,
    initialization_only: bool = False,
) -> AppConfig:
    selected_env = os.environ if env is None else env
    if "MATLOCK_MCP_CONFIG" in selected_env:
        raise ConfigurationError("MATLOCK_MCP_CONFIG was removed; use MATLOCK_CONFIG")
    config_path = resolve_config_path(path, selected_env)
    environment = _environment_overrides(selected_env)
    config_is_explicit = path is not None or "MATLOCK_CONFIG" in selected_env
    try:
        with config_path.open("rb") as stream:
            raw = tomllib.load(stream)
    except FileNotFoundError as exc:
        if config_is_explicit:
            raise ConfigurationError(f"Cannot read configuration file: {config_path}") from exc
        raw = {}
    except OSError as exc:
        raise ConfigurationError(f"Cannot read configuration file: {config_path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigurationError(f"Invalid TOML configuration: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigurationError("configuration must be a TOML table")
    _migrate_legacy_tables(raw)
    _reject_unknown(raw, _TOP_LEVEL_KEYS, "root")
    _reject_toml_secrets(raw)

    merged = _copy_table(raw)
    for parts, value in environment.items():
        _set_nested(merged, parts, value)
    for key, value in ({} if overrides is None else overrides).items():
        if not isinstance(key, str):
            raise ConfigurationError("CLI override keys must be strings")
        _set_dotted(merged, key, value)
    _reject_toml_secrets(merged)
    base = config_path.parent

    vault_table = _table(merged, "vault")
    _reject_unknown(vault_table, {"root", "vault_id", "hooks", "policy"}, "vault")
    root = _path(vault_table.get("root"), base, "vault.root", required=True)
    if not root.is_dir() or not os.access(root, os.R_OK | os.X_OK):
        raise ConfigurationError("vault.root must be an accessible existing directory")
    vault_id = _optional_string(vault_table.get("vault_id"), "vault.vault_id")

    state_table = _table(merged, "state")
    _reject_unknown(state_table, {"dir"}, "state")
    state = StateOptions(
        _path(state_table.get("dir", ".matlock"), base, "state.dir")
    )

    history_table = _table(merged, "history")
    _reject_unknown(
        history_table,
        {"snapshot_failure_policy", "min_snapshot_age_days", "min_versions_per_path"},
        "history",
    )
    snapshot_failure_policy = _string(
        history_table,
        "snapshot_failure_policy",
        "best_effort",
    )
    if snapshot_failure_policy not in {"best_effort", "fail_closed"}:
        raise ConfigurationError(
            "snapshot_failure_policy must be 'best_effort' or 'fail_closed'"
        )
    history = HistoryOptions(
        snapshot_failure_policy=snapshot_failure_policy,
        min_snapshot_age_days=_integer(
            history_table,
            "min_snapshot_age_days",
            14,
            1,
            36500,
        ),
        min_versions_per_path=_integer(
            history_table,
            "min_versions_per_path",
            5,
            1,
            100000,
        ),
    )

    database_table = _table(merged, "database")
    _reject_unknown(database_table, {"path", "busy_timeout_ms", "busy_retry_attempts"}, "database")
    database = DatabaseOptions(
        _path(database_table.get("path", ".matlock/index.sqlite3"), base, "database.path"),
        _integer(database_table, "busy_timeout_ms", 5000, 1, 60000),
        _integer(database_table, "busy_retry_attempts", 3, 1, 3),
    )

    text_table = _table(merged, "text")
    _reject_unknown(
        text_table,
        {
            "max_file_bytes",
            "max_frontmatter_bytes",
            "max_metadata_bytes",
            "max_body_bytes",
            "max_depth",
        },
        "text",
    )
    text_defaults = TextConfig()
    text = TextConfig(
        **{
            name: _integer(text_table, name, default, 1, 64 * 1024 * 1024)
            for name, default in (
                ("max_file_bytes", text_defaults.max_file_bytes),
                ("max_frontmatter_bytes", text_defaults.max_frontmatter_bytes),
                ("max_metadata_bytes", text_defaults.max_metadata_bytes),
                ("max_body_bytes", text_defaults.max_body_bytes),
                ("max_depth", text_defaults.max_depth),
            )
        }
    )

    ingest_table = _table(merged, "ingest")
    _reject_unknown(
        ingest_table,
        {
            "reconciliation_interval",
            "reconcile_interval_seconds",
            "file_attempts",
            "retry_attempts",
            "backoff_base",
            "retry_base_seconds",
            "backoff_cap",
            "coalesce_window",
            "queue_poll_interval",
            "chunking",
            "hooks",
            "extractors",
        },
        "ingest",
    )
    chunk_table = _table(ingest_table, "chunking")
    _reject_unknown(
        chunk_table, {"target_tokens", "max_tokens", "overlap_tokens"}, "ingest.chunking"
    )
    chunking = ChunkOptions(
        _integer(chunk_table, "target_tokens", 400, 1, 100000),
        _integer(chunk_table, "max_tokens", 512, 1, 100000),
        _integer(chunk_table, "overlap_tokens", 50, 0, 99999),
    )
    ingest = IngestConfig(
        reconciliation_interval=_number(
            ingest_table,
            "reconciliation_interval",
            300.0,
            1,
        ),
        file_attempts=_integer(
            ingest_table,
            "file_attempts",
            3,
            1,
            100,
        ),
        backoff_base=_number(
            ingest_table,
            "backoff_base",
            1.0,
            0,
        ),
        backoff_cap=_number(ingest_table, "backoff_cap", 30.0, 0),
        coalesce_window=_number(ingest_table, "coalesce_window", 0.2, 0),
        queue_poll_interval=_number(ingest_table, "queue_poll_interval", 0.5, 0.000001),
    )
    ingest_hook_table = _table(ingest_table, "hooks", "ingest.hooks")
    _reject_unknown(ingest_hook_table, {"metadata", "configured"}, "ingest.hooks")
    configured_hooks = ingest_hook_table.get("configured", [])
    if not isinstance(configured_hooks, list) or not all(
        isinstance(item, str) for item in configured_hooks
    ):
        raise ConfigurationError("ingest.hooks.configured must be an array of module:function")
    metadata_ref = ingest_hook_table.get("metadata")
    if configured_hooks:
        if len(configured_hooks) != 1 or metadata_ref is not None:
            raise ConfigurationError(
                "legacy ingest.hooks.configured supports exactly one metadata hook"
            )
        metadata_ref = configured_hooks[0]
    metadata_ref = _hook_reference(metadata_ref, "ingest.hooks.metadata")

    embedding_table = _table(merged, "embedding")
    _reject_unknown(
        embedding_table,
        {"enabled", "model_name", "dimensions", "max_input_tokens", "cache_dir", "space"},
        "embedding",
    )
    mcp_table = _table(merged, "mcp")
    _reject_unknown(
        mcp_table,
        {
            "enabled",
            "google_enabled",
            "bearer_enabled",
            "bearer_username",
            "bearer_token_env",
            "allow_bearer_http",
            "log_paths",
            "base_url",
            "google_client_id",
            "allowed_emails",
            "allowed_redirect_uris",
            "state_dir",
            "enabled_tools",
            "rate_limit_per_minute",
            "max_argument_bytes",
            "name",
            "transport",
            "hooks",
        },
        "mcp",
    )
    transport_table = _table(mcp_table, "transport", "mcp.transport")
    _reject_unknown(
        transport_table,
        {
            "host",
            "port",
            "path",
            "max_request_bytes",
            "tls_certfile",
            "tls_keyfile",
        },
        "mcp.transport",
    )
    mcp_hook_table = _table(mcp_table, "hooks", "mcp.hooks")
    _reject_unknown(mcp_hook_table, {"pre_call"}, "mcp.hooks")
    mcp_enabled = _boolean(mcp_table, "enabled", False)
    mcp_tools = _string_list(mcp_table, "enabled_tools", None)
    if "enabled_tools" not in mcp_table:
        mcp_tools = list(DEFAULT_TOOLS)
    embedding_enabled = _boolean(embedding_table, "enabled", False)
    if (
        mcp_enabled
        and "enabled" not in embedding_table
        and set(mcp_tools) & VECTOR_TOOLS
    ):
        embedding_enabled = True
    embedding: EmbeddingConfig | None = None
    embedding_space: str | None = None
    if embedding_enabled:
        cache_dir_value = embedding_table.get("cache_dir")
        cache_dir = (
            None if cache_dir_value is None else _path(cache_dir_value, base, "embedding.cache_dir")
        )
        embedding = EmbeddingConfig(
            model_name=_string(embedding_table, "model_name", "BAAI/bge-small-en-v1.5"),
            dimensions=_integer(embedding_table, "dimensions", 384, 1, 65536),
            max_input_tokens=_integer(embedding_table, "max_input_tokens", 512, 1, 100000),
            cache_dir=cache_dir,
        )
        embedding_space = _string(embedding_table, "space", embedding.model_name)
    elif embedding_table.get("space") is not None:
        raise ConfigurationError("embedding.space requires embedding.enabled=true")

    auth_table = _table(merged, "auth")
    _reject_unknown(
        auth_table,
        {
            "trusted_local",
            "issuer",
            "audience",
            "discovery_url",
            "jwks_uri",
            "jwks_ttl_seconds",
            "identity_ttl_seconds",
            "rules",
            "users",
            "policy_path",
        },
        "auth",
    )
    trusted_local = _boolean(auth_table, "trusted_local", False)
    users = _role_mappings(auth_table.get("users", {}))
    rules = _load_acl_rules(auth_table.get("rules", []), "auth.rules")
    policy_path_value = selected_env.get("MATLOCK_FILE_ACL_POLICY_PATH")
    if policy_path_value == "":
        raise ConfigurationError("MATLOCK_FILE_ACL_POLICY_PATH must not be empty")
    if policy_path_value is None:
        policy_path_value = auth_table.get("policy_path")
    if policy_path_value is not None:
        policy_path = _path(policy_path_value, base, "auth.policy_path")
        if rules:
            raise ConfigurationError("Configure ACL rules inline or through policy_path, not both")
        rules = _read_acl_file(policy_path)

    mcp: MCPServerConfig | None = None
    oidc: OIDCConfig | None = None
    if mcp_enabled and not initialization_only:
        google_enabled = _boolean(mcp_table, "google_enabled", True)
        bearer_enabled = _boolean(mcp_table, "bearer_enabled", False)
        bearer_username = _optional_string(
            mcp_table.get("bearer_username"), "mcp.bearer_username"
        )
        bearer_token_env = _string(
            mcp_table, "bearer_token_env", "MATLOCK_MCP_BEARER_TOKEN"
        )
        allow_bearer_http = _boolean(mcp_table, "allow_bearer_http", False)
        base_url = _string(mcp_table, "base_url", "")
        client_id: str | None = None
        client_secret: str | None = None
        signing_key: str | None = None
        allowed_emails: list[str] = []
        redirects: list[str] = []
        state_dir: Path | None = None
        if google_enabled:
            client_id = _environment_or_string(
                selected_env,
                "MATLOCK_GOOGLE_CLIENT_ID",
                mcp_table.get("google_client_id"),
                "mcp.google_client_id",
            )
            client_secret = _required_environment(selected_env, "MATLOCK_GOOGLE_CLIENT_SECRET")
            signing_key = _required_environment(selected_env, "MATLOCK_MCP_SIGNING_KEY")
            allowed_emails = _string_list(
                mcp_table,
                "allowed_emails",
                _comma_environment(selected_env, "MATLOCK_GOOGLE_ALLOWED_EMAILS"),
            )
            redirects = _string_list(
                mcp_table,
                "allowed_redirect_uris",
                _comma_environment(selected_env, "MATLOCK_MCP_ALLOWED_REDIRECT_URIS"),
            )
            state_dir = _path(
                mcp_table.get("state_dir", ".matlock/oauth-state"),
                base,
                "mcp.state_dir",
            )
        token_digest: bytes | None = None
        if bearer_enabled:
            if bearer_username is None:
                raise ConfigurationError(
                    "mcp.bearer_username must match a configured [auth.users] identity"
                )
            if bearer_username.strip().lower() not in users:
                raise ConfigurationError(
                    "mcp.bearer_username must match a configured [auth.users] identity"
                )
            try:
                token_digest = bearer_token_digest(selected_env.get(bearer_token_env))
            except ValueError:
                raise ConfigurationError(
                    "the configured MCP bearer-token environment variable is missing or invalid"
                ) from None
        transport = MCPTransportConfig(
            host=_string(transport_table, "host", "127.0.0.1"),
            port=_integer(transport_table, "port", 8081, 1, 65535),
            path=_string(transport_table, "path", "/mcp"),
            max_request_bytes=_integer(
                transport_table,
                "max_request_bytes",
                8 * 1024 * 1024,
                1,
                64 * 1024 * 1024,
            ),
            tls_certfile=(
                None
                if transport_table.get("tls_certfile") is None
                else _path(transport_table.get("tls_certfile"), base, "mcp.transport.tls_certfile")
            ),
            tls_keyfile=(
                None
                if transport_table.get("tls_keyfile") is None
                else _path(transport_table.get("tls_keyfile"), base, "mcp.transport.tls_keyfile")
            ),
        )
        mcp = MCPServerConfig(
            base_url=base_url,
            google_client_id=client_id,
            google_client_secret=client_secret,
            signing_key=signing_key,
            allowed_emails=frozenset(allowed_emails),
            allowed_redirect_uris=tuple(redirects),
            state_dir=state_dir,
            transport=transport,
            enabled_tools=frozenset(mcp_tools),
            embedding_space=embedding_space,
            query_embedding_available=embedding is not None,
            name=_string(mcp_table, "name", "Matlock 3"),
            max_argument_bytes=_integer(
                mcp_table,
                "max_argument_bytes",
                8 * 1024 * 1024,
                1,
                transport.max_request_bytes,
            ),
            rate_limit_per_minute=_environment_or_integer(
                selected_env,
                "MATLOCK_MCP_RATE_LIMIT_PER_MINUTE",
                mcp_table,
                "rate_limit_per_minute",
                60,
                1,
                1_000_000,
            ),
            google_enabled=google_enabled,
            bearer_enabled=bearer_enabled,
            bearer_username=bearer_username,
            bearer_token_env=bearer_token_env,
            bearer_token_digest=token_digest,
            allow_bearer_http=allow_bearer_http,
            log_paths=_boolean(mcp_table, "log_paths", False),
        )
        if trusted_local:
            raise ConfigurationError("MCP cannot run with auth.trusted_local enabled")
        if not users:
            raise ConfigurationError("Remote MCP requires [auth.users] role mappings")
        if google_enabled:
            assert client_id is not None
            issuer = _string(auth_table, "issuer", "https://accounts.google.com")
            audience = _string(auth_table, "audience", client_id)
            if audience != client_id:
                raise ConfigurationError("auth.audience must match the Google OAuth client ID")
            oidc = OIDCConfig(
                issuer=issuer,
                audience=audience,
                discovery_url=_optional_string(
                    auth_table.get("discovery_url"), "auth.discovery_url"
                ),
                jwks_uri=_optional_string(auth_table.get("jwks_uri"), "auth.jwks_uri"),
                jwks_ttl_seconds=_integer(auth_table, "jwks_ttl_seconds", 3600, 3600, 21600),
                identity_ttl_seconds=_integer(auth_table, "identity_ttl_seconds", 60, 60, 300),
            )
    elif not trusted_local and not initialization_only:
        raise ConfigurationError(
            "Set auth.trusted_local=true for local operations or enable remote [mcp]"
        )
    auth = AuthOptions(trusted_local, oidc, MappingProxyType(users), tuple(rules))

    scan_table = merged.get("scan", merged.get("audit", {}))
    if not isinstance(scan_table, dict):
        raise ConfigurationError("[scan] must be a TOML table")
    _reject_unknown(
        scan_table,
        {
            "enabled",
            "scanner_identity",
            "scanner_version",
            "max_content_bytes",
            "batch_size",
            "prompt",
            "prompt_file",
            "auditor",
            "hooks",
            "attribute_hooks",
            "heuristic_rules",
            "disclosure_enabled",
        },
        "scan",
    )
    scan_hooks = _table(scan_table, "hooks", "scan.hooks")
    _reject_unknown(
        scan_hooks, {"pre_scan", "prompt_context", "risk_policy", "post_scan"}, "scan.hooks"
    )
    normalized_scan_hooks: dict[str, str] = {}
    for name, value in scan_hooks.items():
        reference = _hook_reference(value, f"scan.hooks.{name}")
        if reference is None:
            raise ConfigurationError(f"scan.hooks.{name} must not be empty")
        normalized_scan_hooks[name] = reference
    if "prompt" in scan_table and "prompt_file" in scan_table:
        raise ConfigurationError("Set only one of scan.prompt and scan.prompt_file")
    prompt = _optional_string(scan_table.get("prompt"), "scan.prompt")
    prompt_file = scan_table.get("prompt_file")
    if prompt_file is not None:
        prompt_path = _path(prompt_file, base, "scan.prompt_file")
        try:
            if prompt_path.stat().st_size > 1024 * 1024:
                raise ConfigurationError("scan.prompt_file exceeds 1 MiB")
            prompt = prompt_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigurationError("Cannot read scan.prompt_file") from exc
    auditor = _hook_reference(scan_table.get("auditor"), "scan.auditor")
    if (auditor is None) != (prompt is None):
        raise ConfigurationError("Configure both scan.auditor and a scan prompt")
    if prompt is not None and "{content}" not in prompt:
        raise ConfigurationError("scan prompt must contain the {content} placeholder")
    attribute_hooks = _attribute_hook_options(scan_table.get("attribute_hooks", []))
    heuristic_rules = _heuristic_rule_options(scan_table.get("heuristic_rules", []))
    scan = ScanOptions(
        enabled=_boolean(scan_table, "enabled", False),
        config=ScannerConfig(
            scanner_identity=_string(scan_table, "scanner_identity", "matlock-secret-scan"),
            scanner_version=_string(scan_table, "scanner_version", "1"),
            max_content_bytes=_integer(
                scan_table,
                "max_content_bytes",
                1_048_576,
                1,
                64 * 1024 * 1024,
            ),
            batch_size=_integer(scan_table, "batch_size", 100, 1, 10000),
        ),
        prompt_template=prompt,
        auditor=auditor,
        hooks=MappingProxyType(normalized_scan_hooks),
        attribute_hooks=attribute_hooks,
        heuristic_rules=MappingProxyType(heuristic_rules),
        disclosure_enabled=_boolean(scan_table, "disclosure_enabled", False),
    )
    vault_policy_table = _table(vault_table, "policy", "vault.policy")
    _reject_unknown(
        vault_policy_table,
        {"freshness_max_bytes", "freshness_max_files", "attribute_filter_allowlist"},
        "vault.policy",
    )
    freshness_budget = FreshnessBudget(
        max_bytes=_integer(
            vault_policy_table, "freshness_max_bytes", 64 * 1024 * 1024, 0, 1024 * 1024 * 1024
        ),
        max_files=_integer(vault_policy_table, "freshness_max_files", 10000, 0, 1_000_000),
    )
    allowlist = _attribute_filter_allowlist(
        vault_policy_table.get("attribute_filter_allowlist", {})
    )
    hook_references = HookReferences(
        metadata=metadata_ref,
        merge_metadata=_optional_hook(vault_table, "merge_metadata", "vault"),
        read_sanitize=_optional_hook(vault_table, "read_sanitize", "vault"),
        mcp_pre_call=_mcp_hook_references(mcp_table),
    )
    legacy_binding_confirmed = _boolean_value(
        selected_env.get("MATLOCK_INDEX_VAULT_ATTESTED", "false"),
        "MATLOCK_INDEX_VAULT_ATTESTED",
    )
    return AppConfig(
        config_path=config_path,
        vault=VaultConfig(root, vault_id),
        state=state,
        history=history,
        database=database,
        text=text,
        chunking=chunking,
        ingest=ingest,
        embedding=embedding,
        embedding_space=embedding_space,
        auth=auth,
        scan=scan,
        hooks=hook_references,
        extractors=_extractor_options(ingest_table.get("extractors", [])),
        freshness_budget=freshness_budget,
        attribute_filter_allowlist=MappingProxyType(allowlist),
        mcp=mcp,
        legacy_binding_confirmed=legacy_binding_confirmed,
    )


def _environment_overrides(env: Mapping[str, str]) -> dict[tuple[str, ...], object]:
    result: dict[tuple[str, ...], object] = {}
    for name, parts in _ENV_FIELDS.items():
        if name not in env:
            continue
        value = env[name]
        if value == "":
            raise ConfigurationError(f"{name} must not be empty")
        if name == "MATLOCK_SECOND_BRAIN_ROOT":
            root = Path(value).expanduser()
            if (
                not root.is_absolute()
                or not root.is_dir()
                or not os.access(root, os.R_OK | os.X_OK)
            ):
                raise ConfigurationError(
                    "MATLOCK_SECOND_BRAIN_ROOT must be an accessible absolute directory"
                )
        if name == "MATLOCK_MCP_RATE_LIMIT_PER_MINUTE":
            result[parts] = _parse_integer_string(value, name)
        elif name in _COMMA_LIST_ENV:
            result[parts] = [item.strip() for item in value.split(",")]
        else:
            result[parts] = value
    return result


def _attribute_filter_allowlist(value: object) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, dict):
        raise ConfigurationError("vault.policy.attribute_filter_allowlist must be a table")
    result: dict[str, tuple[str, ...]] = {}
    for namespace, keys in value.items():
        if not isinstance(namespace, str) or not namespace.strip():
            raise ConfigurationError("attribute filter namespaces must be non-empty strings")
        if not isinstance(keys, list) or any(
            not isinstance(key, str) or not key.strip() for key in keys
        ):
            raise ConfigurationError(
                "attribute filter allowlist values must be arrays of non-empty strings"
            )
        normalized = tuple(key.strip() for key in keys)
        if len(set(normalized)) != len(normalized):
            raise ConfigurationError("attribute filter allowlist keys must be unique")
        result[namespace] = normalized
    return result


def _migrate_legacy_tables(raw: dict[str, Any]) -> None:
    if "audit" in raw and "scan" in raw:
        raise ConfigurationError("Use either legacy [audit] or [scan], not both")
    ingest = raw.get("ingest")
    if isinstance(ingest, dict):
        for old, new in (
            ("vault_path", "root"),
            ("database_path", "path"),
        ):
            if old in ingest:
                table_name, key = ("vault", new) if old == "vault_path" else ("database", new)
                target = raw.setdefault(table_name, {})
                if not isinstance(target, dict) or key in target:
                    raise ConfigurationError(f"Conflicting legacy setting ingest.{old}")
                target[key] = ingest.pop(old)
        for old, new in (
            ("reconcile_interval_seconds", "reconciliation_interval"),
            ("retry_attempts", "file_attempts"),
            ("retry_base_seconds", "backoff_base"),
        ):
            if old in ingest:
                if new in ingest:
                    raise ConfigurationError(f"Conflicting legacy setting ingest.{old}")
                migrated_value = ingest.pop(old)
                if old == "busy_timeout_ms":
                    database = raw.setdefault("database", {})
                    if not isinstance(database, dict) or new in database:
                        raise ConfigurationError(f"Conflicting legacy setting ingest.{old}")
                    database[new] = migrated_value
                else:
                    ingest[new] = migrated_value
        if "busy_timeout_ms" in ingest:
            database = raw.setdefault("database", {})
            if not isinstance(database, dict) or "busy_timeout_ms" in database:
                raise ConfigurationError("Conflicting legacy setting ingest.busy_timeout_ms")
            database["busy_timeout_ms"] = ingest.pop("busy_timeout_ms")
        old_embedding = ingest.pop("embedding", None)
        if old_embedding is not None:
            if "embedding" in raw or not isinstance(old_embedding, dict):
                raise ConfigurationError("Conflicting or invalid legacy ingest.embedding table")
            converted = dict(old_embedding)
            if "model" in converted:
                converted["model_name"] = converted.pop("model")
            converted["enabled"] = True
            raw["embedding"] = converted
    if "audit" in raw:
        raw["scan"] = raw.pop("audit")


def _reject_toml_secrets(value: object, key: str = "") -> None:
    if key.casefold() in _SECRET_KEYS:
        raise ConfigurationError(
            f"Secrets such as {key} must be provided through environment variables"
        )
    if isinstance(value, dict):
        for child_key, child_value in value.items():
            _reject_toml_secrets(child_value, str(child_key))
    elif isinstance(value, list):
        for child in value:
            _reject_toml_secrets(child, key)


def _copy_table(table: dict[str, Any]) -> dict[str, Any]:
    return {
        key: _copy_table(value)
        if isinstance(value, dict)
        else list(value)
        if isinstance(value, list)
        else value
        for key, value in table.items()
    }


def _set_dotted(table: dict[str, Any], key: str, value: object) -> None:
    parts = tuple(key.split("."))
    if not parts or any(not part for part in parts):
        raise ConfigurationError(f"Invalid configuration override key: {key}")
    _set_nested(table, parts, value)


def _set_nested(table: dict[str, Any], parts: tuple[str, ...], value: object) -> None:
    current = table
    for part in parts[:-1]:
        existing = current.setdefault(part, {})
        if not isinstance(existing, dict):
            raise ConfigurationError(f"Configuration section {part} is not a table")
        current = existing
    current[parts[-1]] = value


def _table(
    parent: dict[str, Any],
    name: str,
    label: str | None = None,
) -> dict[str, Any]:
    value = parent.get(name, {})
    if not isinstance(value, dict):
        raise ConfigurationError(f"[{label or name}] must be a TOML table")
    return value


def _reject_unknown(table: dict[str, Any], allowed: set[str] | frozenset[str], label: str) -> None:
    unknown = sorted(set(table) - set(allowed))
    if unknown:
        raise ConfigurationError(f"Unknown key(s) in [{label}]: {', '.join(unknown)}")


def _path(value: object, base: Path, label: str, *, required: bool = False) -> Path:
    if not isinstance(value, str) or not value:
        if required:
            raise ConfigurationError(f"{label} must be a non-empty path")
        raise ConfigurationError(f"{label} must be a non-empty path")
    path = Path(value).expanduser()
    return (base / path).resolve() if not path.is_absolute() else path.resolve()


def _string(table: dict[str, Any], name: str, default: str) -> str:
    value = table.get(name, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{name} must be a non-empty string")
    return value.strip()


def _optional_string(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{label} must be a non-empty string when supplied")
    return value.strip()


def _boolean(table: dict[str, Any], name: str, default: bool) -> bool:
    value = table.get(name, default)
    if not isinstance(value, bool):
        raise ConfigurationError(f"{name} must be a bool")
    return value


def _boolean_value(value: str, name: str) -> bool:
    normalized = value.casefold()
    if normalized not in {"true", "false"}:
        raise ConfigurationError(f"{name} must be 'true' or 'false'")
    return normalized == "true"


def _integer(
    table: dict[str, Any],
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    value = table.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ConfigurationError(f"{name} must be an integer from {minimum} to {maximum}")
    return value


def _number(table: dict[str, Any], name: str, default: float, minimum: float) -> float:
    value = table.get(name, default)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < minimum
    ):
        raise ConfigurationError(f"{name} must be a number at least {minimum}")
    return float(value)


def _string_list(
    table: dict[str, Any],
    name: str,
    environment_value: list[str] | None = None,
) -> list[str]:
    value = environment_value if environment_value is not None else table.get(name)
    if value is None:
        return []
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ConfigurationError(f"{name} must be an array of non-empty strings")
    normalized = [item.strip() for item in value]
    if len(set(normalized)) != len(normalized):
        raise ConfigurationError(f"{name} must not contain duplicates")
    return normalized


def _parse_integer_string(value: str, name: str) -> int:
    if not value.isascii() or not value.isdecimal():
        raise ConfigurationError(f"{name} must be a positive integer")
    return int(value)


def _comma_environment(env: Mapping[str, str], name: str) -> list[str] | None:
    if name not in env:
        return None
    value = env[name]
    return [item.strip() for item in value.split(",")]


def _environment_or_string(
    env: Mapping[str, str],
    name: str,
    toml_value: object,
    label: str,
) -> str:
    value = env[name] if name in env else toml_value
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{label} must be provided and non-empty")
    return value.strip()


def _required_environment(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if not isinstance(value, str) or not value:
        raise ConfigurationError(f"{name} must be provided through the environment")
    return value


def _environment_or_integer(
    env: Mapping[str, str],
    env_name: str,
    table: dict[str, Any],
    key: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    if env_name not in env:
        return _integer(table, key, default, minimum, maximum)
    value = _parse_integer_string(env[env_name], env_name)
    if not minimum <= value <= maximum:
        raise ConfigurationError(f"{env_name} must be from {minimum} to {maximum}")
    return value


def _hook_reference(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigurationError(f"{label} must use module:function syntax")
    module, separator, function = value.partition(":")
    if not separator or not module or not function or ":" in function:
        raise ConfigurationError(f"{label} must use module:function syntax")
    return value


def _optional_hook(table: dict[str, Any], name: str, label: str) -> str | None:
    hooks = _table(table, "hooks", f"{label}.hooks")
    allowed = {"merge_metadata", "read_sanitize"} if label == "vault" else set()
    _reject_unknown(hooks, allowed, f"{label}.hooks")
    return _hook_reference(hooks.get(name), f"{label}.hooks.{name}")


def _mcp_hook_references(table: dict[str, Any]) -> tuple[str, ...]:
    hooks = _table(table, "hooks", "mcp.hooks")
    _reject_unknown(hooks, {"pre_call"}, "mcp.hooks")
    raw = hooks.get("pre_call", [])
    if not isinstance(raw, list):
        raise ConfigurationError("mcp.hooks.pre_call must be an array of module:function strings")
    references = tuple(_hook_reference(value, "mcp.hooks.pre_call") for value in raw)
    if any(value is None for value in references):
        raise ConfigurationError("mcp.hooks.pre_call entries must not be empty")
    return tuple(value for value in references if value is not None)


def _role_mappings(value: object) -> dict[str, frozenset[str]]:
    if not isinstance(value, dict):
        raise ConfigurationError("[auth.users] must be a table mapping emails to roles")
    result: dict[str, frozenset[str]] = {}
    for user, roles in value.items():
        if not isinstance(user, str) or not isinstance(roles, list):
            raise ConfigurationError("auth.users values must be arrays of role names")
        if any(not isinstance(role, str) or not role.strip() for role in roles):
            raise ConfigurationError("auth.users roles must be non-empty strings")
        result[user] = frozenset(roles)
    return result


def _load_acl_rules(value: object, label: str) -> list[ACLRule]:
    if not isinstance(value, list):
        raise ConfigurationError(f"{label} must be an array of tables")
    result: list[ACLRule] = []
    for position, raw in enumerate(value):
        if not isinstance(raw, dict):
            raise ConfigurationError(f"{label}[{position}] must be a table")
        _reject_unknown(
            raw,
            {"subject", "actions", "effect", "path_prefix", "content_type", "project"},
            f"{label}[{position}]",
        )
        try:
            actions = raw["actions"]
            if not isinstance(actions, list):
                raise ValueError("actions must be an array")
            effect = RuleEffect(raw["effect"])
            result.append(
                ACLRule(
                    subject=raw["subject"],
                    actions=frozenset(actions),
                    effect=effect,
                    path_prefix=raw.get("path_prefix"),
                    content_type=raw.get("content_type"),
                    project=raw.get("project"),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigurationError(f"Invalid {label}[{position}] rule") from exc
    return result


def _read_acl_file(path: Path) -> list[ACLRule]:
    try:
        if path.stat().st_size > 1024 * 1024:
            raise ConfigurationError("ACL policy file exceeds 1 MiB")
        with path.open("rb") as stream:
            raw = tomllib.load(stream)
    except OSError as exc:
        raise ConfigurationError("Cannot read ACL policy file") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigurationError(f"Invalid ACL TOML: {exc}") from exc
    _reject_unknown(raw, {"rules"}, "ACL root")
    return _load_acl_rules(raw.get("rules", []), "rules")


def _extractor_options(value: object) -> tuple[ExtractorOptions, ...]:
    if not isinstance(value, list):
        raise ConfigurationError("ingest.extractors must be an array of tables")
    result: list[ExtractorOptions] = []
    for position, item in enumerate(value):
        if not isinstance(item, dict):
            raise ConfigurationError(f"ingest.extractors[{position}] must be a table")
        _reject_unknown(
            item,
            {"hook", "record_type", "parser_id", "parser_version", "table", "auto_create"},
            "ingest.extractors",
        )
        hook = _hook_reference(_string(item, "hook", ""), "ingest.extractors.hook")
        record_type = _hook_reference(
            _string(item, "record_type", ""), "ingest.extractors.record_type"
        )
        if hook is None or record_type is None:
            raise ConfigurationError("extractor hook and record_type must be configured")
        result.append(
            ExtractorOptions(
                hook,
                record_type,
                _string(item, "parser_id", ""),
                _string(item, "parser_version", ""),
                _string(item, "table", ""),
                _boolean(item, "auto_create", False),
            )
        )
    if len({item.parser_id for item in result}) != len(result):
        raise ConfigurationError("extractor parser IDs must be unique")
    if len({item.table.lower() for item in result}) != len(result):
        raise ConfigurationError("extractor table names must be unique")
    return tuple(result)


def _attribute_hook_options(value: object) -> tuple[AttributeHookOptions, ...]:
    if not isinstance(value, list):
        raise ConfigurationError("scan.attribute_hooks must be an array of tables")
    result: list[AttributeHookOptions] = []
    for position, item in enumerate(value):
        if not isinstance(item, dict):
            raise ConfigurationError(f"scan.attribute_hooks[{position}] must be a table")
        _reject_unknown(item, {"name", "module", "allowlisted_keys"}, "scan.attribute_hooks")
        name = _string(item, "name", "")
        module = _hook_reference(item.get("module"), "scan.attribute_hooks.module")
        keys = _string_list(item, "allowlisted_keys")
        if module is None:
            raise ConfigurationError("scan.attribute_hooks.module must be configured")
        result.append(AttributeHookOptions(name, module, frozenset(keys)))
    return tuple(result)


def _heuristic_rule_options(value: object) -> dict[str, str]:
    if not isinstance(value, list):
        raise ConfigurationError("scan.heuristic_rules must be an array of tables")
    result: dict[str, str] = {}
    for position, item in enumerate(value):
        if not isinstance(item, dict):
            raise ConfigurationError(f"scan.heuristic_rules[{position}] must be a table")
        _reject_unknown(item, {"name", "module"}, "scan.heuristic_rules")
        name = _string(item, "name", "")
        module = _hook_reference(item.get("module"), "scan.heuristic_rules.module")
        if module is None or name in result:
            raise ConfigurationError(
                "Heuristic rules require unique names and module:function values"
            )
        result[name] = module
    return result

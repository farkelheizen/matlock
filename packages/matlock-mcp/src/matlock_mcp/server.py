from __future__ import annotations

import inspect
from collections.abc import Callable, Sequence
from importlib.metadata import version as package_version

from fastmcp import FastMCP
from fastmcp.server.auth.auth import AuthProvider
from matlock_auth import AuthService
from matlock_vault import VaultService

from .auth import MCPGoogleProvider
from .config import VECTOR_TOOLS, MCPServerConfig, tool_selection
from .controls import (
    AccessEvents,
    CallControls,
    PreCallHook,
    RollingLimiter,
    configure_safe_logging,
)
from .local_auth import MCPLocalProvider
from .registration import register_tools


def _validated_hooks(hooks: Sequence[PreCallHook]) -> tuple[PreCallHook, ...]:
    if isinstance(hooks, (str, bytes)):
        raise ValueError("hooks must be a sequence of pre-call callbacks")
    selected = tuple(hooks)
    for hook in selected:
        if not callable(hook):
            raise ValueError("hooks must contain only callable values")
        try:
            inspect.signature(hook).bind("tool", {}, "user@example.com", object())
        except (TypeError, ValueError) as exc:
            raise ValueError("pre-call hook has an incompatible signature") from exc
    return selected


def create_server(
    vault: VaultService,
    auth_service: AuthService,
    config: MCPServerConfig,
    hooks: Sequence[PreCallHook] = (),
    *,
    events: AccessEvents | None = None,
) -> FastMCP:
    if not config.google_enabled or config.local_oauth is not None:
        raise ValueError(
            "create_server supports Google only; use run_local_listeners for local OAuth"
        )
    return _create_server(
        vault, auth_service, config, hooks, lambda: MCPGoogleProvider(config),
        RollingLimiter(config.rate_limit_per_minute), events=events,
    )


def _create_server(
    vault: VaultService,
    auth_service: AuthService,
    config: MCPServerConfig,
    hooks: Sequence[PreCallHook],
    provider_factory: Callable[[], AuthProvider],
    limiter: RollingLimiter,
    *,
    events: AccessEvents | None = None,
    local_listener: bool = False,
) -> FastMCP:
    selection = tool_selection(config)
    selected = selection.enabled_tools
    if selected & VECTOR_TOOLS and vault.embedding_space != config.embedding_space:
        raise ValueError("MCP and vault embedding spaces do not match")
    if selected & {"semantic_search", "hybrid_knowledge_search"} and vault.query_embedder is None:
        raise ValueError("semantic tools require a configured vault query embedder")
    ordered_hooks = _validated_hooks(hooks)
    configure_safe_logging()
    server = FastMCP(
        config.name,
        version=package_version("matlock-mcp"),
        auth=provider_factory(),
        mask_error_details=True,
        strict_input_validation=True,
        tasks=False,
    )
    server.add_middleware(
        CallControls(
            server,
            auth_service,
            config,
            limiter,
            ordered_hooks,
            events,
            local_listener=local_listener,
        )
    )
    register_tools(server, vault, selection, auth_service)
    return server


def _create_listener_servers(
    vault: VaultService,
    auth_service: AuthService,
    config: MCPServerConfig,
    hooks: Sequence[PreCallHook] = (),
) -> tuple[FastMCP | None, FastMCP]:
    local = config.local_oauth
    if local is None:
        raise ValueError("local listener configuration is required")
    limiter = RollingLimiter(config.rate_limit_per_minute)
    google_server = (
        _create_server(
            vault, auth_service, config, hooks, lambda: MCPGoogleProvider(config), limiter
        )
        if config.google_enabled else None
    )
    local_server = _create_server(
        vault,
        auth_service,
        config,
        hooks,
        lambda: MCPLocalProvider(
            local.base_url,
            local.credential_file,
            local.state_dir,
            local.allowed_redirect_uris,
            registration_only_redirect_uris=local.registration_only_redirect_uris,
        ),
        limiter,
        local_listener=True,
    )
    return google_server, local_server


def run_local_listeners(
    vault: VaultService,
    auth_service: AuthService,
    config: MCPServerConfig,
    hooks: Sequence[PreCallHook] = (),
) -> None:
    from .transport import _run_listener_servers

    google_server, local_server = _create_listener_servers(vault, auth_service, config, hooks)
    _run_listener_servers(google_server, local_server, config)

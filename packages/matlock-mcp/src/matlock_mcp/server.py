from __future__ import annotations

import inspect
from collections.abc import Sequence
from importlib.metadata import version as package_version

from fastmcp import FastMCP
from matlock_auth import AuthService
from matlock_vault import VaultService

from .auth import MCPBearerProvider, MCPGoogleProvider
from .config import VECTOR_TOOLS, MCPServerConfig, tool_selection
from .controls import (
    AccessEvents,
    CallControls,
    PreCallHook,
    RollingLimiter,
    configure_safe_logging,
)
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
    selection = tool_selection(config)
    selected = selection.enabled_tools
    if (
        selected & VECTOR_TOOLS
        and vault.embedding_enabled
        and vault.embedding_space != config.embedding_space
    ):
        raise ValueError("MCP and vault embedding spaces do not match")
    if (
        selected & {"semantic_search", "hybrid_knowledge_search"}
        and vault.embedding_enabled
        and vault.query_embedder is None
    ):
        raise ValueError("semantic tools require a configured vault query embedder")
    ordered_hooks = _validated_hooks(hooks)
    configure_safe_logging()
    provider = (
        MCPGoogleProvider(config, None if events is None else events.access_log)
        if config.google_enabled
        else MCPBearerProvider(config, None if events is None else events.access_log)
    )
    server = FastMCP(
        config.name,
        version=package_version("matlock-mcp"),
        auth=provider,
        mask_error_details=True,
        strict_input_validation=True,
        tasks=False,
    )
    server.add_middleware(
        CallControls(
            server,
            auth_service,
            config,
            RollingLimiter(config.rate_limit_per_minute),
            ordered_hooks,
            events,
        )
    )
    register_tools(server, vault, selection, auth_service)
    return server

"""MCP transport and tool adapters for Matlock 3."""

from .config import (
    MCPLocalOAuthConfig,
    MCPServerConfig,
    MCPTransportConfig,
    ToolSelection,
    tool_selection,
)
from .controls import AccessEvents, PreCallHook
from .errors import HookDenied, MCPCallRejected
from .local_auth import provision_local_account, remove_local_account
from .registration import register_tools
from .server import create_server, run_local_listeners
from .transport import run_server

__all__ = [
    "AccessEvents",
    "HookDenied",
    "MCPCallRejected",
    "MCPLocalOAuthConfig",
    "MCPServerConfig",
    "MCPTransportConfig",
    "PreCallHook",
    "ToolSelection",
    "create_server",
    "provision_local_account",
    "register_tools",
    "remove_local_account",
    "run_local_listeners",
    "run_server",
    "tool_selection",
]

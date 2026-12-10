"""MCP transport and tool adapters for Matlock 3."""

from .config import MCPServerConfig, MCPTransportConfig, ToolSelection, tool_selection
from .controls import AccessEvents, PreCallHook
from .errors import HookDenied, MCPCallRejected
from .registration import register_tools
from .server import create_server
from .transport import run_server

__all__ = [
    "AccessEvents",
    "HookDenied",
    "MCPCallRejected",
    "MCPServerConfig",
    "MCPTransportConfig",
    "PreCallHook",
    "ToolSelection",
    "create_server",
    "register_tools",
    "run_server",
    "tool_selection",
]

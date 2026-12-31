from __future__ import annotations

import inspect
import json
import logging
import math
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, TextIO, get_type_hints
from uuid import uuid4

import mcp.types
from fastmcp import FastMCP
from fastmcp.exceptions import NotFoundError, ToolError
from fastmcp.server.dependencies import get_access_token, get_http_request
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.tool import FunctionTool, ToolResult
from matlock_auth import AuthService
from matlock_models import Principal, canonical_relative_path
from matlock_vault import (
    AccessDenied,
    DocumentNotFound,
    InvalidCursor,
    InvalidInput,
    ResourceExhausted,
    VaultError,
)
from pydantic import TypeAdapter, ValidationError

from .access_log import _REQUEST_ID, AccessLog
from .auth import authenticated_principal_from_access_token
from .config import ALL_TOOLS, MCPServerConfig
from .errors import HookDenied, MCPCallRejected

current_principal: ContextVar[Principal | None] = ContextVar("matlock_mcp_principal", default=None)

_LOG_PREFIXES = ("fastmcp", "mcp", "httpx", "httpcore", "uvicorn")
_MUTATING_TOOLS = frozenset(
    {"put_document", "put_document_metadata", "put_document_body", "delete_document"}
)


class PreCallHook(Protocol):
    def __call__(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        user_email: str,
        principal: Principal,
    ) -> Mapping[str, object]: ...


class RollingLimiter:
    def __init__(
        self,
        limit: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_accounts: int = 4096,
        max_attempts: int = 100_000,
    ) -> None:
        for value in (limit, max_accounts, max_attempts):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError("limiter values must be positive integers")
        self.limit = limit
        self.clock = clock
        self.max_accounts = max_accounts
        self.max_attempts = max_attempts
        self._accounts: dict[str, deque[float]] = {}
        self._attempt_count = 0
        self._lock = threading.Lock()

    def check(self, principal: Principal) -> None:
        key = principal.user_name
        with self._lock:
            now = self.clock()
            if not math.isfinite(now):
                raise MCPCallRejected("internal_error")
            for account, account_events in tuple(self._accounts.items()):
                while account_events and account_events[0] <= now - 60:
                    account_events.popleft()
                    self._attempt_count -= 1
                if not account_events:
                    del self._accounts[account]
            selected_events = self._accounts.get(key)
            if selected_events and selected_events[-1] > now:
                raise MCPCallRejected("internal_error")
            if selected_events and len(selected_events) >= self.limit:
                retry_after = max(1, math.ceil(selected_events[0] + 60 - now))
                raise MCPCallRejected("rate_limited", retry_after)
            if self._attempt_count >= self.max_attempts:
                raise MCPCallRejected("resource_exhausted")
            if selected_events is None:
                if len(self._accounts) >= self.max_accounts:
                    raise MCPCallRejected("resource_exhausted")
                selected_events = self._accounts[key] = deque()
            selected_events.append(now)
            self._attempt_count += 1


@dataclass(slots=True)
class AccessEvents:
    stream: TextIO = field(default_factory=lambda: sys.stderr)
    access_log: AccessLog | None = None

    def emit(self, event: Mapping[str, object]) -> None:
        try:
            if self.access_log is not None:
                self.access_log.emit(event)
        finally:
            self.stream.write(
                json.dumps(event, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n"
            )
            self.stream.flush()


def configure_safe_logging() -> None:
    for name in tuple(logging.root.manager.loggerDict):
        if any(name == prefix or name.startswith(prefix + ".") for prefix in _LOG_PREFIXES):
            logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    for prefix in _LOG_PREFIXES:
        logging.getLogger(prefix).setLevel(logging.CRITICAL + 1)


def _encoded(arguments: Mapping[str, Any], limit: int) -> str:
    if any(not isinstance(key, str) for key in arguments):
        raise MCPCallRejected("invalid_argument")
    try:
        encoded = json.dumps(
            arguments,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
        if len(encoded.encode("utf-8")) > limit:
            raise MCPCallRejected("too_large")
        return encoded
    except MCPCallRejected:
        raise
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError) as exc:
        raise MCPCallRejected("invalid_argument") from exc


def _validate_arguments(
    function: Callable[..., Any], arguments: object, max_bytes: int
) -> dict[str, Any]:
    if not isinstance(arguments, dict) or any(not isinstance(key, str) for key in arguments):
        raise MCPCallRejected("invalid_argument")
    _encoded(arguments, max_bytes)
    try:
        signature = inspect.signature(function)
        bound = signature.bind(**arguments)
        bound.apply_defaults()
        hints = get_type_hints(function)
        validated: dict[str, Any] = {}
        for name, value in bound.arguments.items():
            annotation = hints.get(name)
            validated[name] = (
                TypeAdapter(annotation).validate_python(value, strict=True)
                if annotation is not None
                else value
            )
        return validated
    except MCPCallRejected:
        raise
    except (TypeError, ValueError, NameError, ValidationError) as exc:
        raise MCPCallRejected("invalid_argument") from exc


def _isolated(arguments: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    decoded: object = json.loads(_encoded(arguments, max_bytes))
    if not isinstance(decoded, dict) or any(not isinstance(key, str) for key in decoded):
        raise MCPCallRejected("invalid_argument")
    return {key: value for key, value in decoded.items()}


def require_principal() -> Principal:
    principal = current_principal.get()
    if principal is None:
        raise MCPCallRejected("unauthenticated")
    return principal


def _invalid_argument_message(name: str, arguments: object) -> str:
    if name in {
        "get_document",
        "put_document",
        "put_document_metadata",
        "put_document_body",
        "delete_document",
    } and isinstance(arguments, dict):
        path = arguments.get("path")
        if path is not None:
            try:
                canonical_relative_path(path)
            except (TypeError, ValueError):
                return "invalid_argument: path must be a canonical relative POSIX path"
    return "invalid_argument"


class CallControls(Middleware):
    def __init__(
        self,
        server: FastMCP,
        auth_service: AuthService,
        config: MCPServerConfig,
        limiter: RollingLimiter,
        hooks: tuple[PreCallHook, ...] = (),
        events: AccessEvents | None = None,
    ) -> None:
        self.server = server
        self.auth_service = auth_service
        self.config = config
        self.limiter = limiter
        self.hooks = hooks
        self.events = events if events is not None else AccessEvents()

    async def on_call_tool(
        self,
        context: MiddlewareContext[mcp.types.CallToolRequestParams],
        call_next: CallNext[mcp.types.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        name = context.message.name
        started = time.monotonic()
        operation_id = uuid4().hex
        event: dict[str, object] = {
            "event": "mcp_tool_call",
            "timestamp": datetime.now(UTC).isoformat(),
            "operation_id": operation_id,
            "tool": name if name in ALL_TOOLS else "unknown",
            "outcome": "internal_error",
        }
        try:
            request_id = get_http_request().scope.get(_REQUEST_ID)
        except RuntimeError:
            request_id = None
        if isinstance(request_id, str):
            event["request_id"] = request_id
        succeeded = False
        stage = "authentication"
        identity_token: Token[Principal | None] | None = None
        try:
            authenticated = authenticated_principal_from_access_token(
                get_access_token(), self.config, self.auth_service
            )
            if authenticated is None:
                raise MCPCallRejected("unauthenticated")
            principal, auth_method = authenticated
            event["user_name"] = principal.user_name
            event["auth_method"] = auth_method
            stage = "rate_limit"
            self.limiter.check(principal)
            stage = "tool_lookup"
            try:
                tool = await self.server.get_tool(name)
            except NotFoundError as exc:
                raise MCPCallRejected("invalid_argument") from exc
            if not isinstance(tool, FunctionTool) or tool.task_config.mode != "forbidden":
                raise MCPCallRejected("internal_error")
            stage = "arguments"
            arguments = _validate_arguments(
                tool.fn,
                context.message.arguments or {},
                self.config.max_argument_bytes,
            )
            stage = "pre_call_hook"
            for hook in self.hooks:
                try:
                    rewritten = hook(
                        name,
                        _isolated(arguments, self.config.max_argument_bytes),
                        principal.user_name,
                        principal,
                    )
                except HookDenied as exc:
                    raise MCPCallRejected("unavailable") from exc
                except Exception as exc:
                    logging.getLogger(__name__).error(
                        "MCP pre-call hook failed operation_id=%s (%s)",
                        operation_id,
                        type(exc).__name__,
                    )
                    raise MCPCallRejected("internal_error") from None
                if not isinstance(rewritten, Mapping):
                    raise MCPCallRejected("invalid_argument")
                arguments = _validate_arguments(
                    tool.fn,
                    dict(rewritten),
                    self.config.max_argument_bytes,
                )
            if self.config.log_paths:
                for field in ("path", "path_pattern"):
                    path = arguments.get(field)
                    if not isinstance(path, str) or len(path) > 4096:
                        continue
                    try:
                        canonical_relative_path(path)
                        path.encode("utf-8")
                    except (TypeError, ValueError, UnicodeEncodeError):
                        pass
                    else:
                        event[field] = path
            identity_token = current_principal.set(principal)
            tool_message = context.message.model_copy(update={"arguments": arguments})
            stage = "vault"
            result = await call_next(context.copy(message=tool_message))
            event["outcome"] = "success"
            succeeded = True
            return result
        except MCPCallRejected as exc:
            event["outcome"] = exc.category
            if exc.retry_after is not None:
                event["retry_after"] = exc.retry_after
            message = (
                _invalid_argument_message(name, context.message.arguments)
                if exc.category == "invalid_argument"
                else exc.category
            )
            if message != exc.category:
                event["reason_code"] = "invalid_path"
            raise ToolError(message) from None
        except ResourceExhausted:
            event["outcome"] = "resource_exhausted"
            raise ToolError("resource_exhausted") from None
        except (AccessDenied, DocumentNotFound):
            event["outcome"] = "unavailable"
            raise ToolError("unavailable") from None
        except (InvalidInput, InvalidCursor):
            event["outcome"] = "invalid_argument"
            message = _invalid_argument_message(name, context.message.arguments)
            if message != "invalid_argument":
                event["reason_code"] = "invalid_path"
            raise ToolError(message) from None
        except ToolError as exc:
            if isinstance(exc.__cause__, (InvalidInput, InvalidCursor)):
                event["outcome"] = "invalid_argument"
                message = _invalid_argument_message(name, context.message.arguments)
                if message != "invalid_argument":
                    event["reason_code"] = "invalid_path"
                raise ToolError(message) from None
            error_type = type(exc.__cause__ if exc.__cause__ is not None else exc).__name__[:128]
            event["error_type"] = error_type
            logging.getLogger(__name__).error(
                "MCP tool call failed operation_id=%s stage=%s (%s)",
                operation_id, stage, error_type,
            )
            raise ToolError("internal_error") from None
        except VaultError as exc:
            event["outcome"] = "unavailable"
            event["error_type"] = type(exc).__name__[:128]
            logging.getLogger(__name__).error(
                "MCP vault operation failed operation_id=%s stage=%s (%s)",
                operation_id, stage, type(exc).__name__,
            )
            raise ToolError("unavailable") from None
        except Exception as exc:
            event["outcome"] = "internal_error"
            event["error_type"] = type(exc).__name__[:128]
            logging.getLogger(__name__).error(
                "MCP tool call failed operation_id=%s stage=%s (%s)",
                operation_id, stage, type(exc).__name__,
            )
            raise ToolError("internal_error") from None
        finally:
            if identity_token is not None:
                current_principal.reset(identity_token)
            if not succeeded:
                event["stage"] = stage
            event["duration_ms"] = max(0, round((time.monotonic() - started) * 1000))
            try:
                self.events.emit(event)
            except Exception as exc:
                logging.getLogger(__name__).critical(
                    "MCP access event emission failed operation_id=%s (%s)",
                    operation_id,
                    type(exc).__name__,
                )
                if not (succeeded and name in _MUTATING_TOOLS):
                    raise ToolError("internal_error") from None

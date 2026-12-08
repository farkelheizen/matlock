from __future__ import annotations

import ipaddress
import json
import socket
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager

import uvicorn
from fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import MCPServerConfig, MCPTransportConfig
from .controls import AccessEvents, configure_safe_logging
from .local_auth import _local_host_and_origin_forms

_REGISTRATION_ERRORS = frozenset(
    {
        "invalid_request",
        "invalid_redirect_uri",
        "invalid_client_metadata",
        "invalid_software_statement",
        "unapproved_software_statement",
        "server_error",
    }
)
_MAX_ERROR_BYTES = 4096


class LocalOriginGuard:
    def __init__(self, app: ASGIApp, origin: str) -> None:
        self.app = app
        hosts, origins = _local_host_and_origin_forms(origin)
        self.hosts = {host.encode("ascii") for host in hosts}
        self.origins = {value.encode("ascii") for value in origins}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            hosts = [v for k, v in scope["headers"] if k.lower() == b"host"]
            origins = [v for k, v in scope["headers"] if k.lower() == b"origin"]
            if (
                len(hosts) != 1
                or hosts[0] not in self.hosts
                or len(origins) > 1
                or (origins and origins[0] not in self.origins)
            ):
                await Response(status_code=403)(scope, receive, send)
                return
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await self.app(scope, receive, send)


class RequestSizeLimit:
    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def _reject(self, send: Send, status: int, body: bytes) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        content_lengths = [
            value for key, value in scope.get("headers", []) if key.lower() == b"content-length"
        ]
        if len(content_lengths) > 1:
            await self._reject(send, 400, b"invalid_request")
            return
        if content_lengths:
            raw_length = content_lengths[0]
            if not raw_length or any(byte < 48 or byte > 57 for byte in raw_length):
                await self._reject(send, 400, b"invalid_request")
                return
            normalized_length = raw_length.lstrip(b"0") or b"0"
            maximum_length = str(self.max_bytes).encode("ascii")
            if len(normalized_length) > len(maximum_length) or (
                len(normalized_length) == len(maximum_length) and normalized_length > maximum_length
            ):
                await self._reject(send, 413, b"too_large")
                return

        parts: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            size += len(body)
            if size > self.max_bytes:
                await self._reject(send, 413, b"too_large")
                return
            parts.append(body)
            if not message.get("more_body", False):
                break

        pending = True

        async def replay() -> Message:
            nonlocal pending
            if pending:
                pending = False
                return {
                    "type": "http.request",
                    "body": b"".join(parts),
                    "more_body": False,
                }
            return await receive()

        await self.app(scope, replay, send)


class RegistrationFailureEvents:
    def __init__(self, app: ASGIApp, events: AccessEvents | None = None) -> None:
        self.app = app
        self.events = events if events is not None else AccessEvents()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != "/register":
            await self.app(scope, receive, send)
            return

        status = 0
        body: bytearray | None = bytearray()

        async def capture(message: Message) -> None:
            nonlocal status, body
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and 400 <= status <= 599:
                part = message.get("body", b"")
                if body is not None:
                    if len(body) + len(part) <= _MAX_ERROR_BYTES:
                        body.extend(part)
                    else:
                        body = None
                if not message.get("more_body", False):
                    error = "unavailable"
                    if body is not None:
                        try:
                            data = json.loads(body)
                        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                            pass
                        else:
                            code = data.get("error") if isinstance(data, dict) else None
                            error = (
                                code
                                if isinstance(code, str) and code in _REGISTRATION_ERRORS
                                else "other"
                            )
                    self.events.emit(
                        {"event": "oauth_registration_failure", "status": status, "error": error}
                    )
            await send(message)

        await self.app(scope, receive, capture)


def run_server(server: FastMCP, transport_config: MCPTransportConfig) -> None:
    if not isinstance(server, FastMCP):
        raise TypeError("server must be a FastMCP instance")
    if not isinstance(transport_config, MCPTransportConfig):
        raise TypeError("transport_config must be an MCPTransportConfig")
    configure_safe_logging()
    server.run(
        transport="http",
        host=transport_config.host,
        port=transport_config.port,
        path=transport_config.path,
        show_banner=False,
        log_level="warning",
        middleware=[
            Middleware(RegistrationFailureEvents),
            Middleware(
                RequestSizeLimit,
                max_bytes=transport_config.max_request_bytes,
            ),
        ],
        uvicorn_config={
            "access_log": False,
            "log_config": None,
            "proxy_headers": False,
            "workers": 1,
        },
    )


def _listener_app(
    google_server: FastMCP | None,
    local_server: FastMCP,
    config: MCPServerConfig,
) -> ASGIApp:
    local = config.local_oauth
    if local is None or config.google_enabled != (google_server is not None):
        raise ValueError("listener servers do not match configuration")
    local_app = local_server.http_app(path=local.transport.path)
    routes: dict[tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, int], ASGIApp] = {
        (ipaddress.ip_address(local.transport.host), local.transport.port): LocalOriginGuard(
            RegistrationFailureEvents(
                RequestSizeLimit(local_app, local.transport.max_request_bytes)
            ),
            local.base_url,
        )
    }
    applications = [local_app]
    if google_server is not None:
        google_app = google_server.http_app(
            path=config.transport.path,
            middleware=[
                Middleware(RegistrationFailureEvents),
                Middleware(RequestSizeLimit, max_bytes=config.transport.max_request_bytes),
            ],
        )
        key = (ipaddress.ip_address(config.transport.host), config.transport.port)
        if key in routes:
            raise ValueError("listener socket addresses must be distinct")
        routes[key] = google_app
        applications.append(google_app)

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncGenerator[None, None]:
        async with AsyncExitStack() as stack:
            for app in applications:
                await stack.enter_async_context(app.router.lifespan_context(app))
            yield

    lifecycle = Starlette(lifespan=lifespan)

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await lifecycle(scope, receive, send)
            return
        address = scope.get("server")
        try:
            key = (ipaddress.ip_address(address[0]), address[1]) if address else None
        except ValueError:
            key = None
        target = routes.get(key) if key is not None else None
        if target is None:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await Response(status_code=503)(scope, receive, send)
            return
        await target(scope, receive, send)

    return dispatch


def _run_listener_servers(
    google_server: FastMCP | None,
    local_server: FastMCP,
    config: MCPServerConfig,
) -> None:
    local = config.local_oauth
    if local is None:
        raise ValueError("local listener configuration is required")
    app = _listener_app(google_server, local_server, config)
    transports = [local.transport]
    if google_server is not None:
        transports.append(config.transport)
    configure_safe_logging()
    with ExitStack() as stack:
        sockets = []
        for transport in transports:
            address = ipaddress.ip_address(transport.host)
            family = socket.AF_INET if address.version == 4 else socket.AF_INET6
            listener = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
            if family == socket.AF_INET6:
                listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            listener.bind((transport.host, transport.port))
            sockets.append(listener)
        for listener in sockets:
            listener.listen(socket.SOMAXCONN)
        server = uvicorn.Server(
            uvicorn.Config(
                app, log_level="warning", log_config=None, access_log=False,
                proxy_headers=False, ws="none", workers=1,
            )
        )
        server.run(sockets=sockets)
        if not server.started:
            raise RuntimeError("MCP listener startup failed")

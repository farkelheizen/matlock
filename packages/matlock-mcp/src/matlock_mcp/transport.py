from __future__ import annotations

import json

from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import MCPTransportConfig
from .controls import AccessEvents, configure_safe_logging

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
    uvicorn_config: dict[str, object] = {
        "access_log": False,
        "log_config": None,
        "proxy_headers": False,
        "workers": 1,
    }
    if transport_config.tls_certfile is not None:
        uvicorn_config["ssl_certfile"] = str(transport_config.tls_certfile)
        assert transport_config.tls_keyfile is not None
        uvicorn_config["ssl_keyfile"] = str(transport_config.tls_keyfile)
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
        uvicorn_config=uvicorn_config,
    )

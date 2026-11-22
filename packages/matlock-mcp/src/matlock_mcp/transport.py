from __future__ import annotations

from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import MCPTransportConfig
from .controls import configure_safe_logging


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
            Middleware(
                RequestSizeLimit,
                max_bytes=transport_config.max_request_bytes,
            )
        ],
        uvicorn_config={
            "access_log": False,
            "log_config": None,
            "proxy_headers": False,
            "workers": 1,
        },
    )

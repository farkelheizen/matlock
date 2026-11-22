from __future__ import annotations

import asyncio
import unittest
from typing import Any
from unittest.mock import patch

from fastmcp import FastMCP
from matlock_mcp.config import MCPTransportConfig
from matlock_mcp.transport import RequestSizeLimit, run_server


class RequestSizeLimitTests(unittest.TestCase):
    def test_server_uses_loopback_transport_without_proxy_header_trust(self) -> None:
        server = FastMCP("transport-test", tasks=False)
        config = MCPTransportConfig(host="::1", port=8123, path="/rpc", max_request_bytes=4096)
        with patch.object(server, "run") as run:
            run_server(server, config)

        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["host"], "::1")
        self.assertEqual(kwargs["port"], 8123)
        self.assertEqual(kwargs["path"], "/rpc")
        self.assertEqual(kwargs["transport"], "http")
        self.assertFalse(kwargs["uvicorn_config"]["proxy_headers"])
        self.assertFalse(kwargs["uvicorn_config"]["access_log"])
        middleware = kwargs["middleware"]
        self.assertEqual(len(middleware), 1)
        self.assertIs(middleware[0].cls, RequestSizeLimit)
        self.assertEqual(middleware[0].kwargs["max_bytes"], 4096)

    def test_content_length_over_limit_is_rejected_before_body_read_or_app(self) -> None:
        called = False
        responses: list[dict[str, Any]] = []

        async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            nonlocal called
            called = True

        async def receive() -> dict[str, Any]:
            raise AssertionError("oversized request body was read")

        async def send(message: dict[str, Any]) -> None:
            responses.append(message)

        middleware = RequestSizeLimit(app, max_bytes=4)
        asyncio.run(
            middleware(
                {"type": "http", "headers": [(b"content-length", b"5")]},
                receive,
                send,
            )
        )
        self.assertFalse(called)
        self.assertEqual(responses[0]["status"], 413)
        self.assertEqual(responses[1]["body"], b"too_large")

    def test_extremely_long_content_length_is_rejected_without_integer_parsing(self) -> None:
        responses: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            raise AssertionError("oversized request body was read")

        async def send(message: dict[str, Any]) -> None:
            responses.append(message)

        middleware = RequestSizeLimit(lambda scope, receive, send: None, max_bytes=4)
        asyncio.run(
            middleware(
                {"type": "http", "headers": [(b"content-length", b"9" * 5000)]},
                receive,
                send,
            )
        )
        self.assertEqual(responses[0]["status"], 413)
        self.assertEqual(responses[1]["body"], b"too_large")

    def test_chunked_request_is_bounded_and_replayed_to_application(self) -> None:
        delivered = b""
        responses: list[dict[str, Any]] = []
        messages = iter(
            (
                {"type": "http.request", "body": b"ab", "more_body": True},
                {"type": "http.request", "body": b"cd", "more_body": False},
            )
        )

        async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            nonlocal delivered
            message = await receive()
            delivered = message["body"]

        async def receive() -> dict[str, Any]:
            return next(messages)

        async def send(message: dict[str, Any]) -> None:
            responses.append(message)

        middleware = RequestSizeLimit(app, max_bytes=4)
        asyncio.run(
            middleware(
                {"type": "http", "headers": []},
                receive,
                send,
            )
        )
        self.assertEqual(delivered, b"abcd")
        self.assertEqual(responses, [])

    def test_chunked_request_over_limit_never_reaches_application(self) -> None:
        called = False
        responses: list[dict[str, Any]] = []
        messages = iter(
            (
                {"type": "http.request", "body": b"abc", "more_body": True},
                {"type": "http.request", "body": b"de", "more_body": False},
            )
        )

        async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            nonlocal called
            called = True

        async def receive() -> dict[str, Any]:
            return next(messages)

        async def send(message: dict[str, Any]) -> None:
            responses.append(message)

        middleware = RequestSizeLimit(app, max_bytes=4)
        asyncio.run(
            middleware(
                {"type": "http", "headers": []},
                receive,
                send,
            )
        )
        self.assertFalse(called)
        self.assertEqual(responses[0]["status"], 413)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from fastmcp import FastMCP
from matlock_mcp.auth import MCPGoogleProvider
from matlock_mcp.config import MCPServerConfig, MCPTransportConfig
from matlock_mcp.controls import AccessEvents
from matlock_mcp.transport import RegistrationFailureEvents, RequestSizeLimit, run_server
from starlette.middleware import Middleware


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
        self.assertEqual(len(middleware), 2)
        self.assertIs(middleware[0].cls, RegistrationFailureEvents)
        self.assertIs(middleware[1].cls, RequestSizeLimit)
        self.assertEqual(middleware[1].kwargs["max_bytes"], 4096)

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


class RegistrationFailureEventsTests(unittest.TestCase):
    def test_registration_failure_records_only_safe_error_category(self) -> None:
        events = io.StringIO()

        async def exercise() -> None:
            with tempfile.TemporaryDirectory() as temporary:
                config = MCPServerConfig(
                    base_url="https://mcp.example.test",
                    google_client_id="fictional-client",
                    google_client_secret="fictional-secret",
                    signing_key="s" * 40,
                    allowed_emails=frozenset({"reader@example.test"}),
                    allowed_redirect_uris=("https://allowed.example.test/callback",),
                    state_dir=Path(temporary) / "state",
                )
                server = FastMCP("registration-test", auth=MCPGoogleProvider(config), tasks=False)
                app = server.http_app(
                    middleware=[Middleware(RegistrationFailureEvents, events=AccessEvents(events))]
                )
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="https://mcp.example.test",
                    ) as client:
                        response = await client.post(
                            "/register",
                            json={
                                "redirect_uris": ["https://private.example.test/secret"],
                                "client_name": "private-client-name",
                                "token_endpoint_auth_method": "none",
                            },
                        )
                        self.assertEqual(response.status_code, 400)
                        self.assertEqual(response.json()["error"], "invalid_redirect_uri")
                        await client.get("/.well-known/oauth-authorization-server")
                        response = await client.post(
                            "/register",
                            json={
                                "redirect_uris": ["https://allowed.example.test/callback"],
                                "client_name": "private-client-name",
                                "token_endpoint_auth_method": "none",
                            },
                        )
                        self.assertEqual(response.status_code, 201)

        asyncio.run(exercise())
        self.assertEqual(
            [json.loads(line) for line in events.getvalue().splitlines()],
            [
                {
                    "event": "oauth_registration_failure",
                    "status": 400,
                    "error": "invalid_redirect_uri",
                }
            ],
        )

    def test_unknown_or_oversized_errors_never_log_response_contents(self) -> None:
        async def exercise(body: bytes) -> dict[str, Any]:
            events = io.StringIO()

            async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
                await send({"type": "http.response.start", "status": 400, "headers": []})
                await send({"type": "http.response.body", "body": body[:5], "more_body": True})
                await send({"type": "http.response.body", "body": body[5:]})

            async def receive() -> dict[str, Any]:
                return {"type": "http.request", "body": b""}

            messages: list[dict[str, Any]] = []

            async def send(message: dict[str, Any]) -> None:
                messages.append(message)

            await RegistrationFailureEvents(app, AccessEvents(events))(
                {"type": "http", "method": "POST", "path": "/register"},
                receive,
                send,
            )
            self.assertEqual(messages[1]["body"] + messages[2]["body"], body)
            return json.loads(events.getvalue())

        unknown = asyncio.run(exercise(b'{"error":"private-secret"}'))
        self.assertEqual(unknown["error"], "other")
        oversized = asyncio.run(exercise(b"x" * 4097))
        self.assertEqual(oversized["error"], "unavailable")
        deeply_nested = asyncio.run(exercise(b"[" * 1500 + b"]" * 1500))
        self.assertIn(deeply_nested["error"], {"other", "unavailable"})


if __name__ == "__main__":
    unittest.main()

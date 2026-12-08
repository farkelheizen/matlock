from __future__ import annotations

import asyncio
import io
import json
import socket
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import httpx
from fastmcp import FastMCP
from matlock_mcp.auth import MCPGoogleProvider
from matlock_mcp.config import MCPLocalOAuthConfig, MCPServerConfig, MCPTransportConfig
from matlock_mcp.controls import AccessEvents
from matlock_mcp.transport import (
    LocalOriginGuard,
    RegistrationFailureEvents,
    RequestSizeLimit,
    _run_listener_servers,
    run_server,
)
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import PlainTextResponse


class LocalOriginGuardTests(unittest.TestCase):
    def test_all_paths_require_exact_host_and_at_most_one_matching_origin(self) -> None:
        async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            await PlainTextResponse("ok")(scope, receive, send)

        async def exercise() -> None:
            guarded = LocalOriginGuard(app, "http://127.0.0.1:8082")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=guarded), base_url="http://127.0.0.1:8082"
            ) as client:
                for path in ("/mcp", "/register", "/local-login", "/.well-known/test"):
                    self.assertEqual((await client.get(path)).status_code, 200)
                    for headers in (
                        [("Host", "evil.example")],
                        [("Host", "127.0.0.1:8082"), ("Host", "evil.example")],
                        [("Origin", "http://evil.example")],
                        [("Origin", "http://127.0.0.1:8082"), ("Origin", "http://evil.example")],
                    ):
                        self.assertEqual((await client.get(path, headers=headers)).status_code, 403)
                    self.assertEqual(
                        (await client.get(path, headers={"Origin": "http://127.0.0.1:8082"}))
                        .status_code,
                        200,
                    )

        asyncio.run(exercise())

    def test_listener_sockets_are_all_bound_before_server_runs_and_closed_after(self) -> None:
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        local = MCPLocalOAuthConfig(
            base_url=f"http://127.0.0.1:{port}",
            credential_file=Path("/tmp/accounts.json"),
            state_dir=Path("/tmp/local-state"),
            allowed_redirect_uris=("http://127.0.0.1:*/callback",),
            transport=MCPTransportConfig(port=port),
        )
        config = MCPServerConfig(
            base_url="",
            google_client_id="",
            google_client_secret="",
            signing_key="",
            allowed_emails=frozenset(),
            allowed_redirect_uris=(),
            state_dir=Path("/tmp/unused"),
            google_enabled=False,
            local_oauth=local,
        )
        server = FastMCP("local-only", tasks=False)
        with patch("matlock_mcp.transport.uvicorn.Server") as server_type:
            server_type.return_value.started = True
            _run_listener_servers(None, server, config)
            sockets = server_type.return_value.run.call_args.kwargs["sockets"]
            self.assertEqual(len(sockets), 1)
            self.assertEqual(sockets[0].fileno(), -1)
        with socket.socket() as check:
            check.bind(("127.0.0.1", port))

    def test_second_listener_bind_failure_closes_first_before_startup(self) -> None:
        with socket.socket() as occupied, socket.socket() as reserve:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            reserve.bind(("127.0.0.1", 0))
            local_port = reserve.getsockname()[1]
            google_port = occupied.getsockname()[1]
            reserve.close()
            local = MCPLocalOAuthConfig(
                base_url=f"http://127.0.0.1:{local_port}",
                credential_file=Path("/tmp/accounts.json"),
                state_dir=Path("/tmp/local-state"),
                allowed_redirect_uris=("http://127.0.0.1:*/callback",),
                transport=MCPTransportConfig(port=local_port),
            )
            config = MCPServerConfig(
                base_url="https://mcp.example.test",
                google_client_id="client",
                google_client_secret="secret",
                signing_key="s" * 40,
                allowed_emails=frozenset({"alice@example.test"}),
                allowed_redirect_uris=("http://127.0.0.1:*/callback",),
                state_dir=Path("/tmp/google-state"),
                transport=MCPTransportConfig(port=google_port),
                local_oauth=local,
            )
            with patch("matlock_mcp.transport.uvicorn.Server") as server_type:
                with self.assertRaises(OSError):
                    _run_listener_servers(
                        FastMCP("google", tasks=False), FastMCP("local", tasks=False), config
                    )
                server_type.assert_not_called()
            with socket.socket() as check:
                check.bind(("127.0.0.1", local_port))

    def test_second_application_startup_failure_closes_first_lifespan(self) -> None:
        from matlock_mcp.transport import _listener_app

        events: list[str] = []

        @asynccontextmanager
        async def local_lifespan(app: Starlette) -> Any:
            events.append("local-start")
            try:
                yield
            finally:
                events.append("local-stop")

        @asynccontextmanager
        async def failing_lifespan(app: Starlette) -> Any:
            events.append("google-start")
            raise RuntimeError("startup failed")
            yield

        local = MCPLocalOAuthConfig(
            base_url="http://127.0.0.1:8082",
            credential_file=Path("/tmp/accounts.json"),
            state_dir=Path("/tmp/local-state"),
            allowed_redirect_uris=("http://127.0.0.1:*/callback",),
        )
        config = MCPServerConfig(
            base_url="https://mcp.example.test",
            google_client_id="client",
            google_client_secret="secret",
            signing_key="s" * 40,
            allowed_emails=frozenset({"alice@example.test"}),
            allowed_redirect_uris=("http://127.0.0.1:*/callback",),
            state_dir=Path("/tmp/google-state"),
            local_oauth=local,
        )
        local_server = Mock()
        local_server.http_app.return_value = Starlette(lifespan=local_lifespan)
        google_server = Mock()
        google_server.http_app.return_value = Starlette(lifespan=failing_lifespan)
        app = _listener_app(google_server, local_server, config)

        async def exercise() -> None:
            messages = iter([{"type": "lifespan.startup"}])
            sent: list[dict[str, Any]] = []

            async def receive() -> dict[str, Any]:
                return next(messages)

            async def send(message: dict[str, Any]) -> None:
                sent.append(message)

            with self.assertRaisesRegex(RuntimeError, "startup failed"):
                await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
            self.assertEqual(sent[0]["type"], "lifespan.startup.failed")
            self.assertEqual(events, ["local-start", "google-start", "local-stop"])

        asyncio.run(exercise())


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

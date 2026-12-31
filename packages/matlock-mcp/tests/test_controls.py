from __future__ import annotations

import asyncio
import io
import json
import logging
import tempfile
import unittest
from contextlib import redirect_stderr
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from time import time
from typing import Any
from unittest.mock import patch

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools.tool import ToolResult
from matlock_auth import AuthService, OIDCConfig, OIDCVerifier, PrincipalResolver
from matlock_mcp import AccessEvents, AccessLog, MCPServerConfig
from matlock_mcp.controls import CallControls, RollingLimiter, current_principal
from matlock_mcp.errors import MCPCallRejected
from matlock_models import Principal
from matlock_vault import AccessDenied, ResourceExhausted
from mcp.types import CallToolRequestParams


def config() -> MCPServerConfig:
    return MCPServerConfig(
        base_url="https://mcp.example.test",
        google_client_id="client.apps.googleusercontent.com",
        google_client_secret="oauth-client-secret",
        signing_key="s" * 40,
        allowed_emails=frozenset({"alice@example.test", "bob@example.test"}),
        allowed_redirect_uris=("http://localhost:*/callback",),
        state_dir=Path("/tmp/matlock-mcp-control-state"),
    )


def auth_service() -> AuthService:
    return AuthService(
        OIDCVerifier(
            OIDCConfig(
                issuer="https://accounts.google.com",
                audience="client.apps.googleusercontent.com",
                jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
            )
        ),
        PrincipalResolver(
            {
                "alice@example.test": {"reader"},
                "bob@example.test": {"writer"},
            }
        ),
    )


def access_token(email: str, *, verified: bool = True) -> AccessToken:
    return AccessToken(
        token="opaque",
        client_id="client.apps.googleusercontent.com",
        scopes=["openid"],
        expires_at=int(time()) + 60,
        claims={
            "google_user_data": {
                "email": email,
                "verified_email": verified,
            }
        },
    )


def server_with_echo() -> FastMCP:
    server = FastMCP("controls-test", tasks=False)

    def echo(
        limit: int = 10,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {"limit": limit, "options": options}

    server.tool(echo, task=False)
    return server


def context(arguments: dict[str, Any] | None = None) -> MiddlewareContext[CallToolRequestParams]:
    return MiddlewareContext(
        message=CallToolRequestParams(name="echo", arguments=arguments or {}),
        method="tools/call",
    )


class MCPControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_stream_uses_current_stderr(self) -> None:
        stream = io.StringIO()
        with redirect_stderr(stream):
            AccessEvents().emit({"event": "mcp_tool_call"})

        self.assertEqual(json.loads(stream.getvalue()), {"event": "mcp_tool_call"})

    async def test_file_failure_still_attempts_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log = AccessLog(Path(temporary))
            try:
                stream = io.StringIO()
                with patch.object(log, "emit", side_effect=OSError("private failure")):
                    with self.assertRaises(OSError):
                        AccessEvents(stream, log).emit({"event": "mcp_tool_call"})
                self.assertEqual(json.loads(stream.getvalue()), {"event": "mcp_tool_call"})
            finally:
                log.close()

    async def test_write_tools_run_hooks_and_survive_event_failure_after_success(self) -> None:
        for name in ("put_document_metadata", "put_document_body"):
            server = FastMCP("write-control-test", tasks=False)

            def write(path: str) -> dict[str, str]:
                return {"path": path}

            server.tool(write, name=name, task=False)
            observations: list[tuple[str, str, str]] = []

            def hook(
                tool: str, arguments: dict[str, Any], email: str, principal: Principal,
                *, seen: list[tuple[str, str, str]] = observations,
            ) -> dict[str, Any]:
                seen.append((tool, email, principal.user_name))
                return {**arguments, "path": "rewritten.md"}

            events = AccessEvents(io.StringIO())
            controls = CallControls(
                server, auth_service(), config(), RollingLimiter(10), (hook,), events
            )
            request = MiddlewareContext(
                message=CallToolRequestParams(name=name, arguments={"path": "original.md"}),
                method="tools/call",
            )

            async def call_next(received: MiddlewareContext[CallToolRequestParams]) -> ToolResult:
                self.assertEqual(received.message.arguments, {"path": "rewritten.md"})
                self.assertEqual(current_principal.get().user_name, "alice@example.test")
                return ToolResult(content=[])

            with (
                patch("matlock_mcp.controls.get_access_token",
                      return_value=access_token("alice@example.test")),
                patch.object(AccessEvents, "emit", side_effect=OSError("event unavailable")),
                self.assertLogs("matlock_mcp.controls", level=logging.CRITICAL),
            ):
                result = await controls.on_call_tool(request, call_next)
            self.assertIsInstance(result, ToolResult)
            self.assertEqual(observations, [(name, "alice@example.test", "alice@example.test")])

    async def test_hooks_run_in_order_revalidate_and_use_request_principal(self) -> None:
        selected = config()
        auth = auth_service()
        events = io.StringIO()
        server = server_with_echo()
        observations: list[tuple[str, int, str]] = []

        def first_hook(
            name: str,
            arguments: dict[str, Any],
            email: str,
            principal: Principal,
        ) -> dict[str, Any]:
            self.assertEqual(name, "echo")
            self.assertEqual(email, principal.user_name)
            observations.append(("first", arguments["limit"], email))
            arguments["options"]["nested"] = "rewritten"
            return arguments

        def second_hook(
            name: str,
            arguments: dict[str, Any],
            email: str,
            principal: Principal,
        ) -> dict[str, Any]:
            observations.append(("second", arguments["limit"], email))
            arguments["limit"] = 3
            return arguments

        controls = CallControls(
            server,
            auth,
            selected,
            RollingLimiter(10),
            (first_hook, second_hook),
            AccessEvents(events),
        )
        seen_principals: list[Principal | None] = []
        seen_arguments: list[dict[str, Any] | None] = []

        async def call_next(
            received: MiddlewareContext[CallToolRequestParams],
        ) -> ToolResult:
            seen_principals.append(current_principal.get())
            seen_arguments.append(received.message.arguments)
            return ToolResult(content=[])

        request = context({"options": {"nested": "original"}})
        with patch(
            "matlock_mcp.controls.get_access_token",
            return_value=access_token("alice@example.test"),
        ):
            result = await controls.on_call_tool(request, call_next)

        self.assertIsInstance(result, ToolResult)
        self.assertEqual(
            observations,
            [
                ("first", 10, "alice@example.test"),
                ("second", 10, "alice@example.test"),
            ],
        )
        self.assertEqual(request.message.arguments, {"options": {"nested": "original"}})
        assert seen_arguments[0] is not None
        assert seen_principals[0] is not None
        self.assertEqual(seen_arguments[0]["limit"], 3)
        self.assertEqual(seen_arguments[0]["options"]["nested"], "rewritten")
        self.assertEqual(seen_principals[0].user_name, "alice@example.test")
        self.assertIsNone(current_principal.get())
        event = json.loads(events.getvalue())
        self.assertEqual(event["outcome"], "success")
        self.assertEqual(event["auth_method"], "google")
        self.assertNotIn("opaque", events.getvalue())
        self.assertNotIn("rewritten", events.getvalue())

    async def test_invalid_identity_is_rejected_before_hooks_and_service(self) -> None:
        server = server_with_echo()
        events = io.StringIO()
        hook_calls = 0

        def hook(
            name: str,
            arguments: dict[str, Any],
            email: str,
            principal: Principal,
        ) -> dict[str, Any]:
            nonlocal hook_calls
            hook_calls += 1
            return arguments

        controls = CallControls(
            server,
            auth_service(),
            config(),
            RollingLimiter(10),
            (hook,),
            AccessEvents(events),
        )

        async def call_next(
            received: MiddlewareContext[CallToolRequestParams],
        ) -> ToolResult:
            raise AssertionError("invalid identity reached a tool")

        with (
            patch(
                "matlock_mcp.controls.get_access_token",
                return_value=access_token("alice@example.test", verified=False),
            ),
            self.assertRaises(ToolError),
        ):
            await controls.on_call_tool(context(), call_next)
        self.assertEqual(hook_calls, 0)
        event = json.loads(events.getvalue())
        self.assertEqual(event["outcome"], "unauthenticated")
        self.assertNotIn("user_name", event)

    async def test_hook_output_is_revalidated_before_tool_execution(self) -> None:
        server = server_with_echo()
        events = io.StringIO()

        def hook(
            name: str,
            arguments: dict[str, Any],
            email: str,
            principal: Principal,
        ) -> dict[str, Any]:
            return {**arguments, "not_a_tool_argument": "bad"}

        controls = CallControls(
            server,
            auth_service(),
            config(),
            RollingLimiter(10),
            (hook,),
            AccessEvents(events),
        )

        async def call_next(
            received: MiddlewareContext[CallToolRequestParams],
        ) -> ToolResult:
            raise AssertionError("invalid hook output reached a tool")

        with (
            patch(
                "matlock_mcp.controls.get_access_token",
                return_value=access_token("alice@example.test"),
            ),
            self.assertRaises(ToolError),
        ):
            await controls.on_call_tool(context(), call_next)
        self.assertEqual(json.loads(events.getvalue())["outcome"], "invalid_argument")

    async def test_internal_error_details_are_not_disclosed(self) -> None:
        event_stream = io.StringIO()
        controls = CallControls(
            server_with_echo(),
            auth_service(),
            config(),
            RollingLimiter(10),
            events=AccessEvents(event_stream),
        )

        async def call_next(
            received: MiddlewareContext[CallToolRequestParams],
        ) -> ToolResult:
            raise RuntimeError("sensitive backend detail")

        with (
            patch(
                "matlock_mcp.controls.get_access_token",
                return_value=access_token("alice@example.test"),
            ),
            self.assertLogs("matlock_mcp.controls", level=logging.ERROR) as captured_logs,
            self.assertRaisesRegex(ToolError, "^internal_error$"),
        ):
            await controls.on_call_tool(context(), call_next)

        self.assertNotIn("sensitive backend detail", "\n".join(captured_logs.output))
        event = json.loads(event_stream.getvalue())
        self.assertEqual(event["outcome"], "internal_error")
        self.assertEqual(event["stage"], "vault")
        self.assertEqual(event["error_type"], "RuntimeError")
        self.assertIn(event["operation_id"], "\n".join(captured_logs.output))
        self.assertNotIn("sensitive backend detail", event_stream.getvalue())

    async def test_paths_require_opt_in_and_are_written_to_both_sinks(self) -> None:
        server = FastMCP("path-control-test", tasks=False)

        def get_document(path: str) -> dict[str, str]:
            return {"path": path}

        def metadata_search(path_pattern: str | None = None) -> dict[str, str | None]:
            return {"path_pattern": path_pattern}

        server.tool(get_document, task=False)
        server.tool(metadata_search, task=False)
        with tempfile.TemporaryDirectory() as temporary:
            access_log = AccessLog(Path(temporary))
            try:
                stream = io.StringIO()
                for enabled in (False, True):
                    controls = CallControls(
                        server,
                        auth_service(),
                        replace(config(), log_paths=enabled),
                        RollingLimiter(10),
                        events=AccessEvents(stream, access_log),
                    )

                    async def call_next(
                        received: MiddlewareContext[CallToolRequestParams],
                    ) -> ToolResult:
                        return ToolResult(content=[])

                    request = MiddlewareContext(
                        message=CallToolRequestParams(
                            name="get_document", arguments={"path": "private/note.md"}
                        ),
                        method="tools/call",
                    )
                    with patch(
                        "matlock_mcp.controls.get_access_token",
                        return_value=access_token("alice@example.test"),
                    ):
                        await controls.on_call_tool(request, call_next)
                        if enabled:
                            for name, arguments in (
                                ("get_document", {"path": "../invalid-secret.md"}),
                                ("metadata_search", {"path_pattern": "projects/**/*.md"}),
                            ):
                                await controls.on_call_tool(
                                    MiddlewareContext(
                                        message=CallToolRequestParams(
                                            name=name, arguments=arguments
                                        ),
                                        method="tools/call",
                                    ),
                                    call_next,
                                )
                stderr_events = [json.loads(line) for line in stream.getvalue().splitlines()]
                file_events = [
                    json.loads(line)
                    for line in (
                        Path(temporary) / "logs" / "mcp-access.jsonl"
                    ).read_text().splitlines()
                ]
                self.assertEqual(stderr_events, file_events)
                self.assertNotIn("path", file_events[0])
                self.assertEqual(file_events[1]["path"], "private/note.md")
                self.assertNotIn("path", file_events[2])
                self.assertEqual(file_events[3]["path_pattern"], "projects/**/*.md")
                self.assertNotIn("invalid-secret", stream.getvalue())
            finally:
                access_log.close()

    async def test_untyped_value_error_is_internal(self) -> None:
        event_stream = io.StringIO()
        controls = CallControls(
            server_with_echo(),
            auth_service(),
            config(),
            RollingLimiter(10),
            events=AccessEvents(event_stream),
        )

        async def call_next(
            context: MiddlewareContext[CallToolRequestParams],
        ) -> ToolResult:
            raise ValueError("private backend corruption")

        with (
            patch(
                "matlock_mcp.controls.get_access_token",
                return_value=access_token("alice@example.test"),
            ),
            self.assertRaisesRegex(ToolError, "^internal_error$"),
        ):
            await controls.on_call_tool(context(), call_next)
        self.assertEqual(json.loads(event_stream.getvalue())["outcome"], "internal_error")
        self.assertNotIn("private backend corruption", event_stream.getvalue())

    async def test_wrapped_error_logs_the_cause_class_without_its_message(self) -> None:
        event_stream = io.StringIO()
        controls = CallControls(
            server_with_echo(),
            auth_service(),
            config(),
            RollingLimiter(10),
            events=AccessEvents(event_stream),
        )

        async def call_next(
            context: MiddlewareContext[CallToolRequestParams],
        ) -> ToolResult:
            try:
                raise ValueError("private backend corruption")
            except ValueError as exc:
                raise ToolError("masked") from exc

        with (
            patch(
                "matlock_mcp.controls.get_access_token",
                return_value=access_token("alice@example.test"),
            ),
            self.assertLogs("matlock_mcp.controls", level=logging.ERROR) as captured,
            self.assertRaisesRegex(ToolError, "^internal_error$"),
        ):
            await controls.on_call_tool(context(), call_next)
        event = json.loads(event_stream.getvalue())
        self.assertEqual(event["error_type"], "ValueError")
        self.assertIn(event["operation_id"], "\n".join(captured.output))
        self.assertNotIn("private backend corruption", event_stream.getvalue())
        self.assertNotIn("private backend corruption", "\n".join(captured.output))

    async def test_existing_rejections_keep_their_categories(self) -> None:
        for error, category in (
            (AccessDenied("private"), "unavailable"),
            (ResourceExhausted("private"), "resource_exhausted"),
        ):
            with self.subTest(category=category):
                event_stream = io.StringIO()
                controls = CallControls(
                    server_with_echo(),
                    auth_service(),
                    config(),
                    RollingLimiter(10),
                    events=AccessEvents(event_stream),
                )

                async def call_next(
                    context: MiddlewareContext[CallToolRequestParams],
                    *,
                    error: Exception = error,
                ) -> ToolResult:
                    raise error

                with (
                    patch(
                        "matlock_mcp.controls.get_access_token",
                        return_value=access_token("alice@example.test"),
                    ),
                    self.assertRaisesRegex(ToolError, f"^{category}$"),
                ):
                    await controls.on_call_tool(context(), call_next)
                self.assertEqual(json.loads(event_stream.getvalue())["outcome"], category)
                self.assertNotIn("private", event_stream.getvalue())

    async def test_rate_limit_still_rejects_before_tool_execution(self) -> None:
        event_stream = io.StringIO()
        controls = CallControls(
            server_with_echo(),
            auth_service(),
            config(),
            RollingLimiter(1),
            events=AccessEvents(event_stream),
        )
        calls = 0

        async def call_next(
            context: MiddlewareContext[CallToolRequestParams],
        ) -> ToolResult:
            nonlocal calls
            calls += 1
            return ToolResult(content=[])

        with patch(
            "matlock_mcp.controls.get_access_token",
            return_value=access_token("alice@example.test"),
        ):
            await controls.on_call_tool(context(), call_next)
            with self.assertRaisesRegex(ToolError, "^rate_limited$"):
                await controls.on_call_tool(context(), call_next)
        self.assertEqual(calls, 1)
        self.assertEqual(
            json.loads(event_stream.getvalue().splitlines()[-1])["outcome"], "rate_limited"
        )

    async def test_concurrent_requests_keep_distinct_principals(self) -> None:
        server = server_with_echo()
        auth = auth_service()
        controls = CallControls(server, auth, config(), RollingLimiter(10))
        token_context: ContextVar[AccessToken] = ContextVar("test_access_token")
        seen: list[tuple[str | None, int]] = []

        async def call_next(
            received: MiddlewareContext[CallToolRequestParams],
        ) -> ToolResult:
            principal = current_principal.get()
            seen.append(
                (
                    None if principal is None else principal.user_name,
                    received.message.arguments["limit"],
                )
            )
            await asyncio.sleep(0.01)
            return ToolResult(content=[])

        async def invoke(email: str, limit: int) -> None:
            token = token_context.set(access_token(email))
            try:
                await controls.on_call_tool(
                    context({"limit": limit}),
                    call_next,
                )
            finally:
                token_context.reset(token)

        with patch(
            "matlock_mcp.controls.get_access_token",
            side_effect=token_context.get,
        ):
            await asyncio.gather(
                invoke("alice@example.test", 1),
                invoke("bob@example.test", 2),
            )
        self.assertCountEqual(
            seen,
            [
                ("alice@example.test", 1),
                ("bob@example.test", 2),
            ],
        )
        self.assertIsNone(current_principal.get())


class RollingLimiterTests(unittest.TestCase):
    def test_limit_is_shared_by_canonical_user_across_issuers(self) -> None:
        now = [100.0]
        limiter = RollingLimiter(1, clock=lambda: now[0])
        first = Principal("alice@example.test", "https://accounts.google.com")
        other_issuer = Principal("alice@example.test", "https://issuer.example")
        limiter.check(first)
        with self.assertRaisesRegex(MCPCallRejected, "rate_limited"):
            limiter.check(first)
        with self.assertRaisesRegex(MCPCallRejected, "rate_limited"):
            limiter.check(other_issuer)
        now[0] += 61
        limiter.check(first)

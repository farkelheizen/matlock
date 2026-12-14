from __future__ import annotations

import asyncio
import hashlib
import io
import json
import tempfile
import unittest
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from time import time
from typing import Any
from unittest.mock import Mock, patch

import httpx
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.auth import AccessToken
from matlock_auth import (
    ACLRule,
    AuthService,
    OIDCConfig,
    OIDCVerifier,
    PrincipalResolver,
    RuleEffect,
)
from matlock_db import DatabaseConfig, initialize_repository
from matlock_fs import VaultFS
from matlock_mcp.access_log import AccessLog
from matlock_mcp.auth import MCPBearerProvider, MCPGoogleProvider
from matlock_mcp.config import MCPServerConfig, ToolSelection
from matlock_mcp.controls import AccessEvents, CallControls, RollingLimiter
from matlock_mcp.registration import register_tools
from matlock_mcp.transport import RequestSizeLimit
from matlock_models import Action, Principal
from matlock_vault import VaultService
from mcp.types import TextContent
from starlette.middleware import Middleware


class MCPHTTPIntegrationTests(unittest.TestCase):
    def test_invalid_input_is_classified_through_mcp_and_http(self) -> None:
        for use_http in (False, True):
            with self.subTest(use_http=use_http):
                self._check_invalid_input(use_http)

    def _check_invalid_input(self, use_http: bool) -> None:
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            vault_root = root / "vault"
            vault_root.mkdir()
            repository = initialize_repository(DatabaseConfig(root / "index.sqlite3", "test"))
            filesystem = VaultFS(vault_root)
            stack.callback(filesystem.close)
            stack.callback(repository.close)
            auth = AuthService(
                OIDCVerifier(
                    OIDCConfig(
                        issuer="https://accounts.google.com",
                        audience="client",
                        jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
                    )
                ),
                PrincipalResolver({"alice@example.test": {"reader"}}),
            )
            vault = VaultService(
                repository,
                filesystem,
                "a" * 64,
                auth,
                attribute_filter_allowlist={"document": ("allowed",)},
            )
            config = MCPServerConfig(
                base_url="https://mcp.example.test",
                google_client_id="client",
                google_client_secret="oauth-client-secret",
                signing_key="s" * 40,
                allowed_emails=frozenset({"alice@example.test"}),
                allowed_redirect_uris=("http://localhost:*/callback",),
                state_dir=root / "state",
                enabled_tools=frozenset(
                    {
                        "metadata_search",
                        "vector_search",
                        "get_distinct_metadata",
                        "get_distinct_metadata_strings",
                        "get_chunk",
                        "get_document",
                        "put_document",
                        "delete_document",
                    }
                ),
            )
            events = io.StringIO()
            server = FastMCP("input-integration-test", tasks=False)

            def rewrite(
                tool_name: str,
                arguments: dict[str, Any],
                user_email: str,
                principal: Principal,
            ) -> dict[str, Any]:
                if arguments.get("metadata_filters") == {"hook": True}:
                    arguments["attribute_filters"] = {"project": "private"}
                return arguments

            server.add_middleware(
                CallControls(
                    server,
                    auth,
                    config,
                    RollingLimiter(100),
                    (rewrite,),
                    AccessEvents(events),
                )
            )
            register_tools(server, vault, ToolSelection(config.enabled_tools), auth)
            token = AccessToken(
                token="opaque",
                client_id="client",
                scopes=["openid"],
                expires_at=int(time()) + 60,
                claims={
                    "google_user_data": {
                        "email": "alice@example.test",
                        "verified_email": True,
                    }
                },
            )
            app = server.http_app()
            tool_http_statuses: list[int] = []

            async def record_response(response: httpx.Response) -> None:
                if response.request.method == "POST":
                    request = json.loads(response.request.content)
                    if request.get("method") == "tools/call":
                        tool_http_statuses.append(response.status_code)

            def client_factory(
                headers: Mapping[str, str] | None = None,
                timeout: httpx.Timeout | None = None,
                auth: httpx.Auth | None = None,
                **kwargs: Any,
            ) -> httpx.AsyncClient:
                return httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://matlock.test",
                    headers=headers,
                    timeout=timeout,
                    auth=auth,
                    event_hooks={"response": [record_response]},
                    **kwargs,
                )

            async def exercise(client: Client[Any]) -> None:
                async with client:
                    for name, arguments in (
                        ("metadata_search", {"attribute_filters": {"project": "matlock3"}}),
                        (
                            "metadata_search",
                            {"attribute_filters": {"document.secret": "private"}},
                        ),
                        ("metadata_search", {"metadata_filters": {"hook": True}}),
                        ("metadata_search", {"limit": 0}),
                        ("metadata_search", {"limit": 101}),
                        ("metadata_search", {"path_pattern": ""}),
                        ("metadata_search", {"path_pattern": "../private/*.md"}),
                        ("metadata_search", {"cursor": "invalid"}),
                        ("vector_search", {"vector": [0.0, 0.0], "embedding_space": "test"}),
                        ("get_distinct_metadata", {"field": ".."}),
                        ("get_distinct_metadata_strings", {"field": ".."}),
                        ("get_chunk", {"chunk_id": "bad"}),
                        ("get_document", {"path": "../bad.md"}),
                        ("put_document", {"path": "../secret.md", "body": "body-canary"}),
                        ("put_document", {"path": "test.md"}),
                        ("delete_document", {"path": "test.md", "expected_version": "bad"}),
                    ):
                        result = await client.call_tool_mcp(name, arguments)
                        self.assertTrue(result.isError)
                        assert isinstance(result.content[0], TextContent)
                        expected = (
                            "invalid_argument: path must be a canonical relative POSIX path"
                            if name in {"get_document", "put_document"}
                            and str(arguments.get("path", "")).startswith("../")
                            else "invalid_argument"
                        )
                        self.assertEqual(result.content[0].text, expected)
                        self.assertEqual(
                            json.loads(events.getvalue().splitlines()[-1])["outcome"],
                            "invalid_argument",
                        )
                    result = await client.call_tool_mcp(
                        "metadata_search", {"metadata_filters": {"project": "matlock3"}}
                    )
                    self.assertFalse(result.isError)
                    self.assertEqual(
                        json.loads(events.getvalue().splitlines()[-1])["outcome"], "success"
                    )
                    result = await client.call_tool_mcp(
                        "metadata_search",
                        {"attribute_filters": {"document.allowed": "test"}},
                    )
                    self.assertFalse(result.isError)
                    with patch.object(vault, "search", side_effect=ValueError("private detail")):
                        result = await client.call_tool_mcp("metadata_search", {})
                    self.assertTrue(result.isError)
                    assert isinstance(result.content[0], TextContent)
                    self.assertEqual(result.content[0].text, "internal_error")
                    self.assertEqual(
                        json.loads(events.getvalue().splitlines()[-1])["outcome"],
                        "internal_error",
                    )
                    result = await client.call_tool_mcp("get_document", {"path": "denied.md"})
                    self.assertTrue(result.isError)
                    assert isinstance(result.content[0], TextContent)
                    self.assertNotIn("denied.md", result.content[0].text)
                    self.assertNotIn("private", events.getvalue())
                    self.assertNotIn("body-canary", events.getvalue())
                    self.assertNotIn("../secret.md", events.getvalue())

            async def run() -> None:
                if use_http:
                    async with app.router.lifespan_context(app):
                        transport = StreamableHttpTransport(
                            "http://matlock.test/mcp",
                            httpx_client_factory=client_factory,
                        )
                        await exercise(Client(transport))
                        self.assertTrue(tool_http_statuses)
                        self.assertTrue(all(status == 200 for status in tool_http_statuses))
                else:
                    await exercise(Client(server))

            with patch("matlock_mcp.controls.get_access_token", return_value=token):
                asyncio.run(run())

    def test_http_mcp_authenticates_before_calling_vault(self) -> None:
        auth = AuthService(
            OIDCVerifier(
                OIDCConfig(
                    issuer="https://accounts.google.com",
                    audience="client",
                    jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
                )
            ),
            PrincipalResolver({"alice@example.test": {"reader"}}),
        )
        vault = Mock()
        vault.auth_service = auth
        vault.trusted_local = False
        config = MCPServerConfig(
            base_url="https://mcp.example.test",
            google_client_id="client",
            google_client_secret="oauth-client-secret",
            signing_key="s" * 40,
            allowed_emails=frozenset({"alice@example.test"}),
            allowed_redirect_uris=("http://localhost:*/callback",),
            state_dir=Path("/tmp/matlock-mcp-http-test"),
            enabled_tools=frozenset({"metadata_search"}),
        )
        server = FastMCP("http-integration-test", tasks=False)
        server.add_middleware(
            CallControls(
                server,
                auth,
                config,
                RollingLimiter(10),
                events=AccessEvents(io.StringIO()),
            )
        )
        register_tools(server, vault, ToolSelection(config.enabled_tools), auth)
        app = server.http_app(
            middleware=[Middleware(RequestSizeLimit, max_bytes=config.transport.max_request_bytes)]
        )

        def client_factory(
            headers: Mapping[str, str] | None = None,
            timeout: httpx.Timeout | None = None,
            auth: httpx.Auth | None = None,
            **kwargs: Any,
        ) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://matlock.test",
                headers=headers,
                timeout=timeout,
                auth=auth,
                **kwargs,
            )

        async def call_without_identity() -> None:
            async with app.router.lifespan_context(app):
                transport = StreamableHttpTransport(
                    "http://matlock.test/mcp",
                    httpx_client_factory=client_factory,
                )
                async with Client(transport) as client:
                    with self.assertRaises(ToolError):
                        await client.call_tool("metadata_search", {})

        asyncio.run(call_without_identity())
        vault.search.assert_not_called()

    def test_bearer_http_authenticates_and_authorizes_at_the_http_boundary(self) -> None:
        token_value = "test_token-0.123456789012345678901234567890"
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            vault_root = root / "vault"
            vault_root.mkdir()
            repository = initialize_repository(DatabaseConfig(root / "index.sqlite3", "test"))
            filesystem = VaultFS(vault_root)
            stack.callback(filesystem.close)
            stack.callback(repository.close)
            allow = ACLRule(
                "role:reader",
                frozenset({Action.SEARCH, Action.READ}),
                RuleEffect.ALLOW,
            )
            auth = AuthService(
                None,
                PrincipalResolver({"alice@example.test": {"reader"}}),
                (allow,),
            )
            vault = VaultService(
                repository,
                filesystem,
                "a" * 64,
                auth,
            )
            config = MCPServerConfig(
                base_url="http://127.0.0.1:8081",
                google_enabled=False,
                bearer_enabled=True,
                bearer_username="alice@example.test",
                bearer_token_digest=hashlib.sha256(token_value.encode("ascii")).digest(),
                allow_bearer_http=True,
                enabled_tools=frozenset({"metadata_search", "get_document"}),
            )
            events = io.StringIO()
            access_log = AccessLog(root)
            stack.callback(access_log.close)
            server = FastMCP(
                "bearer-http-test",
                auth=MCPBearerProvider(config, access_log),
                tasks=False,
            )
            server.add_middleware(
                CallControls(
                    server,
                    auth,
                    config,
                    RollingLimiter(10),
                    events=AccessEvents(events, access_log),
                )
            )
            register_tools(server, vault, ToolSelection(config.enabled_tools), auth)
            app = server.http_app(
                middleware=[
                    Middleware(RequestSizeLimit, max_bytes=config.transport.max_request_bytes)
                ]
            )

            def client_factory(
                headers: Mapping[str, str] | None = None,
                timeout: httpx.Timeout | None = None,
                auth: httpx.Auth | None = None,
                **kwargs: Any,
            ) -> httpx.AsyncClient:
                return httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://matlock.test",
                    headers=headers,
                    timeout=timeout,
                    auth=auth,
                    **kwargs,
                )

            async def exercise() -> None:
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="http://matlock.test",
                    ) as raw_client:
                        self.assertEqual((await raw_client.get("/mcp")).status_code, 401)
                        self.assertEqual(
                            (await raw_client.get("/mcp?private_query=secret-canary")).status_code,
                            401,
                        )
                        self.assertEqual(
                            (
                                await raw_client.get(
                                    "/mcp",
                                    headers={"Authorization": "Bearer invalid"},
                                )
                            ).status_code,
                            401,
                        )
                        self.assertEqual(
                            (
                                await raw_client.get(
                                    "/mcp",
                                    headers={"Authorization": "Bearer malformed token"},
                                )
                            ).status_code,
                            401,
                        )
                        self.assertEqual(
                            (
                                await raw_client.get(
                                    "/mcp",
                                    headers=[("Authorization", f"Bearer {token_value}")] * 2,
                                )
                            ).status_code,
                            400,
                        )
                        self.assertEqual(
                            (
                                await raw_client.get(
                                    "/mcp",
                                    headers={"Authorization": f"Bearer {'x' * 4097}"},
                                )
                            ).status_code,
                            401,
                        )
                        self.assertEqual(
                            (
                                await raw_client.get(
                                    "/mcp",
                                    headers={"Authorization": "x" * 8193},
                                )
                            ).status_code,
                            431,
                        )
                        self.assertEqual(
                            (
                                await raw_client.post(
                                    "/mcp",
                                    headers={
                                        "Authorization": f"Bearer {token_value}",
                                        "Content-Length": str(
                                            config.transport.max_request_bytes + 1
                                        ),
                                    },
                                )
                            ).status_code,
                            413,
                        )
                        self.assertEqual(
                            (
                                await raw_client.get(
                                    "/.well-known/oauth-protected-resource/mcp"
                                )
                            ).status_code,
                            404,
                        )
                        self.assertEqual(
                            (await raw_client.get("/.well-known/oauth-authorization-server"))
                            .status_code,
                            404,
                        )

                    transport = StreamableHttpTransport(
                        "http://matlock.test/mcp",
                        headers={"Authorization": f"Bearer {token_value}"},
                        httpx_client_factory=client_factory,
                    )
                    async with Client(transport) as client:
                        tools = await client.list_tools()
                        self.assertIn("metadata_search", {tool.name for tool in tools})
                        self.assertIn("get_document", {tool.name for tool in tools})
                        result = await client.call_tool("metadata_search", {})
                        self.assertFalse(result.is_error)
                        success_event = json.loads(events.getvalue().splitlines()[-1])
                        self.assertEqual(success_event["auth_method"], "bearer")
                        self.assertEqual(success_event["user_name"], "alice@example.test")
                        self.assertNotIn(token_value, events.getvalue())

                        auth.replace_policy(())
                        with self.assertRaisesRegex(ToolError, "internal_error"):
                            await client.call_tool("get_document", {"path": "private.md"})
                        self.assertEqual(
                            json.loads(events.getvalue().splitlines()[-1])["outcome"],
                            "internal_error",
                        )

                        auth.replace_policy((allow,))
                        auth.replace_principal_mappings({})
                        with self.assertRaisesRegex(ToolError, "unauthenticated"):
                            await client.call_tool("metadata_search", {})
                        self.assertEqual(
                            json.loads(events.getvalue().splitlines()[-1])["outcome"],
                            "unauthenticated",
                        )

            asyncio.run(exercise())
            output = (root / "logs" / "mcp-access.jsonl").read_text()
            records = [json.loads(line) for line in output.splitlines()]
            http_events = [record for record in records if record["event"] == "http_request"]
            tool_events = [record for record in records if record["event"] == "mcp_tool_call"]
            self.assertTrue(
                {400, 401, 413, 431}.issubset({event["status"] for event in http_events})
            )
            self.assertTrue(tool_events)
            self.assertTrue(all(
                any(http["request_id"] == tool["request_id"] for http in http_events)
                for tool in tool_events
            ))
            self.assertNotIn(token_value, output)
            self.assertNotIn("secret-canary", output)
            self.assertNotIn("private.md", output)

    def test_combined_google_provider_accepts_bearer_http_calls(self) -> None:
        token_value = "combined_token-0123456789abcdefg"
        with tempfile.TemporaryDirectory() as temporary:
            config = MCPServerConfig(
                base_url="https://mcp.example.test",
                google_client_id="fictional-client",
                google_client_secret="fictional-secret",
                signing_key="s" * 40,
                allowed_emails=frozenset({"alice@example.test"}),
                allowed_redirect_uris=("http://localhost:*/callback",),
                state_dir=Path(temporary) / "oauth-state",
                bearer_enabled=True,
                bearer_username="alice@example.test",
                bearer_token_digest=hashlib.sha256(token_value.encode("ascii")).digest(),
                allow_bearer_http=True,
            )
            server = FastMCP(
                "combined-bearer-http-test",
                auth=MCPGoogleProvider(config),
                tasks=False,
            )

            @server.tool()
            def ping() -> str:
                return "pong"

            app = server.http_app()

            def client_factory(
                headers: Mapping[str, str] | None = None,
                timeout: httpx.Timeout | None = None,
                auth: httpx.Auth | None = None,
                **kwargs: Any,
            ) -> httpx.AsyncClient:
                return httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://matlock.test",
                    headers=headers,
                    timeout=timeout,
                    auth=auth,
                    **kwargs,
                )

            async def exercise() -> None:
                async with app.router.lifespan_context(app):
                    transport = StreamableHttpTransport(
                        "http://matlock.test/mcp",
                        headers={"Authorization": f"Bearer {token_value}"},
                        httpx_client_factory=client_factory,
                    )
                    async with Client(transport) as client:
                        result = await client.call_tool("ping", {})
                        self.assertFalse(result.is_error)
                        self.assertEqual(result.content[0].text, "pong")

            asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()

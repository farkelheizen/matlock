from __future__ import annotations

import asyncio
import io
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from matlock_auth import AuthService, OIDCConfig, OIDCVerifier, PrincipalResolver
from matlock_mcp.config import MCPServerConfig, ToolSelection
from matlock_mcp.controls import AccessEvents, CallControls, RollingLimiter
from matlock_mcp.registration import register_tools
from matlock_mcp.transport import RequestSizeLimit
from starlette.middleware import Middleware


class MCPHTTPIntegrationTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()

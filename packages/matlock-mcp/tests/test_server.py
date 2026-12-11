from __future__ import annotations

import asyncio
import tempfile
import unittest
from importlib.metadata import version as package_version
from pathlib import Path
from unittest.mock import Mock

from fastmcp import Client
from matlock_auth import AuthService, OIDCConfig, OIDCVerifier, PrincipalResolver
from matlock_mcp import MCPServerConfig, create_server


def server_config(state_dir: Path, **overrides: object) -> MCPServerConfig:
    values: dict[str, object] = {
        "base_url": "https://mcp.example.test",
        "google_client_id": "client.apps.googleusercontent.com",
        "google_client_secret": "oauth-client-secret",
        "signing_key": "s" * 40,
        "allowed_emails": frozenset({"alice@example.test"}),
        "allowed_redirect_uris": ("http://localhost:*/callback",),
        "state_dir": state_dir,
        "enabled_tools": frozenset({"metadata_search"}),
    }
    values.update(overrides)
    return MCPServerConfig(**values)  # type: ignore[arg-type]


def auth_service() -> AuthService:
    return AuthService(
        OIDCVerifier(
            OIDCConfig(
                issuer="https://accounts.google.com",
                audience="client.apps.googleusercontent.com",
                jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
            )
        ),
        PrincipalResolver({"alice@example.test": {"reader"}}),
    )


class MCPServerTests(unittest.TestCase):
    def test_create_server_composes_provider_and_only_enabled_tools(self) -> None:
        auth = auth_service()
        vault = Mock()
        vault.auth_service = auth
        vault.trusted_local = False
        vault.embedding_space = None
        vault.query_embedder = None
        vault.embedding_enabled = False
        with tempfile.TemporaryDirectory() as temporary:
            server = create_server(
                vault,
                auth,
                server_config(Path(temporary) / "oauth-state"),
            )

        async def list_names_and_version() -> tuple[set[str], str]:
            async with Client(server) as client:
                names = {tool.name for tool in await client.list_tools()}
                server_version = client.initialize_result.serverInfo.version
                return names, server_version

        names, server_version = asyncio.run(list_names_and_version())
        self.assertEqual(names, {"metadata_search"})
        self.assertEqual(server_version, package_version("matlock-mcp"))

    def test_create_server_composes_bearer_only_provider(self) -> None:
        auth = AuthService(None, PrincipalResolver({"alice@example.test": {"reader"}}))
        vault = Mock()
        vault.auth_service = auth
        vault.trusted_local = False
        vault.embedding_space = None
        vault.query_embedder = None
        vault.embedding_enabled = False
        with tempfile.TemporaryDirectory() as temporary:
            server = create_server(
                vault,
                auth,
                server_config(
                    Path(temporary) / "oauth-state",
                    google_enabled=False,
                    bearer_enabled=True,
                    bearer_username="alice@example.test",
                    bearer_token_digest=b"x" * 32,
                    allow_bearer_http=True,
                ),
            )

        async def list_names() -> set[str]:
            async with Client(server) as client:
                return {tool.name for tool in await client.list_tools()}

        self.assertEqual(asyncio.run(list_names()), {"metadata_search"})

    def test_neural_server_rejects_missing_query_embedding(self) -> None:
        auth = auth_service()
        vault = Mock()
        vault.auth_service = auth
        vault.trusted_local = False
        vault.embedding_space = "demo-space"
        vault.query_embedder = None
        vault.embedding_enabled = True
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "query embedder"):
                create_server(
                    vault,
                    auth,
                    server_config(
                        Path(temporary) / "oauth-state",
                        embedding_space="demo-space",
                        query_embedding_available=True,
                        enabled_tools=frozenset({"semantic_search"}),
                    ),
                )

    def test_lexical_server_registers_selected_neural_tools(self) -> None:
        auth = auth_service()
        vault = Mock()
        vault.auth_service = auth
        vault.trusted_local = False
        vault.embedding_space = None
        vault.query_embedder = None
        vault.embedding_enabled = False
        with tempfile.TemporaryDirectory() as temporary:
            server = create_server(
                vault,
                auth,
                server_config(
                    Path(temporary) / "oauth-state",
                    enabled_tools=frozenset(
                        {"semantic_search", "vector_search", "hybrid_knowledge_search"}
                    ),
                ),
            )

        async def list_names() -> set[str]:
            async with Client(server) as client:
                return {tool.name for tool in await client.list_tools()}

        self.assertEqual(
            asyncio.run(list_names()),
            {"semantic_search", "vector_search", "hybrid_knowledge_search"},
        )


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import asyncio
import json
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from matlock_auth import AuthService, OIDCConfig, OIDCVerifier, PrincipalResolver
from matlock_mcp.config import MCPServerConfig, ToolSelection
from matlock_mcp.controls import CallControls, RollingLimiter, current_principal
from matlock_mcp.registration import register_tools
from matlock_models import Chunk, Principal, SearchResult
from matlock_vault import DistinctMetadataResult, DocumentResult, WriteResult


def make_auth() -> AuthService:
    return AuthService(
        OIDCVerifier(
            OIDCConfig(
                issuer="https://accounts.google.com",
                audience="client",
                jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
            )
        ),
        PrincipalResolver({"alice@example.test": {"reader"}}),
    )


class MCPRegistrationTests(unittest.TestCase):
    def test_write_tools_are_independently_enabled_and_propagate_principal(self) -> None:
        auth = make_auth()
        vault = Mock()
        vault.auth_service = auth
        vault.trusted_local = False
        version = sha256(b"version").hexdigest()
        vault.put_document_metadata.return_value = WriteResult("note.md", version, False)
        vault.put_document_body.return_value = WriteResult("note.md", version, False)
        principal = Principal("alice@example.test", "https://accounts.google.com", frozenset())

        async def exercise(name: str, arguments: dict[str, object]) -> None:
            server = FastMCP("write-test", tasks=False)
            register_tools(server, vault, ToolSelection(frozenset({name})), auth)
            async with Client(server) as client:
                self.assertEqual({tool.name for tool in await client.list_tools()}, {name})
                result = await client.call_tool(name, arguments)
                self.assertEqual(result.structured_content, {
                    "path": "note.md", "version": version, "created": False,
                })

        token = current_principal.set(principal)
        try:
            asyncio.run(exercise("put_document_metadata", {
                "path": "note.md", "expected_version": version, "metadata_yaml": "a: 1",
            }))
            asyncio.run(exercise("put_document_body", {
                "path": "note.md", "body": "---\ntext", "literal": True,
            }))
        finally:
            current_principal.reset(token)
        vault.put_document_metadata.assert_called_once_with(
            "note.md", version, None, "a: 1", principal
        )
        vault.put_document_body.assert_called_once_with(
            "note.md", "---\ntext", None, True, principal
        )

    def test_mcp_call_authenticates_before_vault_invocation(self) -> None:
        auth = make_auth()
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
            state_dir=Path("/tmp/matlock-mcp-registration-test"),
            enabled_tools=frozenset({"get_distinct_metadata_strings"}),
        )
        server = FastMCP("registration-test", tasks=False)
        server.add_middleware(CallControls(server, auth, config, RollingLimiter(10)))
        register_tools(server, vault, ToolSelection(config.enabled_tools), auth)

        async def call_without_identity() -> None:
            async with Client(server) as client:
                await client.call_tool(
                    "get_distinct_metadata_strings",
                    {"field": "projects"},
                )

        with self.assertRaises(ToolError):
            asyncio.run(call_without_identity())
        vault.get_distinct_metadata_strings.assert_not_called()

    def test_registered_tools_map_arguments_and_results_and_hide_disabled_tools(self) -> None:
        auth = make_auth()
        vault = Mock()
        vault.auth_service = auth
        vault.trusted_local = False
        vault.search.return_value = SearchResult((), 0)
        selected = frozenset(
            {
                "metadata_search",
                "full_text_search",
                "semantic_search",
                "vector_search",
                "hybrid_knowledge_search",
                "get_distinct_metadata",
                "get_distinct_metadata_strings",
                "get_chunk",
                "get_document",
                "put_document",
                "delete_document",
            }
        )
        server = FastMCP("registration-test", tasks=False)
        register_tools(server, vault, ToolSelection(selected), auth)
        principal = Principal(
            "alice@example.test",
            "https://accounts.google.com",
            frozenset({"reader"}),
        )
        token = current_principal.set(principal)
        try:
            asyncio.run(self._exercise_tools(server, vault))
        finally:
            current_principal.reset(token)

    async def _exercise_tools(self, server: FastMCP, vault: Mock) -> None:
        async with Client(server) as client:
            names = {tool.name for tool in await client.list_tools()}
            self.assertEqual(
                names,
                {
                    "metadata_search",
                    "full_text_search",
                    "semantic_search",
                    "vector_search",
                    "hybrid_knowledge_search",
                    "get_distinct_metadata",
                    "get_distinct_metadata_strings",
                    "get_chunk",
                    "get_document",
                    "put_document",
                    "delete_document",
                },
            )
            result = await client.call_tool(
                "metadata_search",
                {
                    "metadata_filters": {"project": "demo"},
                    "attribute_filters": {"document.review": True},
                    "limit": 4,
                    "path_pattern": "notes/**/*.md",
                },
            )
            self.assertIsNotNone(result.structured_content)

            await client.call_tool(
                "full_text_search", {"keyword_query": "needle", "path_pattern": "notes/**/*.md"}
            )
            await client.call_tool(
                "semantic_search", {"semantic_query": "meaning", "path_pattern": "notes/**/*.md"}
            )
            await client.call_tool(
                "vector_search",
                {
                    "vector": [1.0, 0.0],
                    "embedding_space": "demo-space",
                    "path_pattern": "notes/**/*.md",
                },
            )
            await client.call_tool(
                "hybrid_knowledge_search", {"query": "combined", "path_pattern": "notes/**/*.md"}
            )

        calls = vault.search.call_args_list
        self.assertEqual(len(calls), 5)
        self.assertTrue(all(call.args[0].path_pattern == "notes/**/*.md" for call in calls))
        self.assertEqual(calls[0].args[0].mode, "metadata")
        self.assertEqual(calls[0].args[0].metadata_filters, {"project": "demo"})
        self.assertEqual(calls[0].args[0].attribute_filters, {"document.review": True})
        self.assertEqual(calls[0].args[0].limit, 4)
        self.assertEqual(calls[1].args[0].mode, "fts")
        self.assertEqual(calls[1].args[0].query, "needle")
        self.assertEqual(calls[2].args[0].mode, "semantic")
        self.assertEqual(calls[2].args[0].query, "meaning")
        self.assertEqual(calls[3].args[0].mode, "vector")
        self.assertEqual(calls[3].args[0].query_vector, (1.0, 0.0))
        self.assertEqual(calls[3].args[0].embedding_space, "demo-space")
        self.assertEqual(calls[4].args[0].mode, "hybrid")
        self.assertEqual(calls[4].args[0].query, "combined")

    def test_register_tools_rejects_mismatched_auth_service(self) -> None:
        auth = make_auth()
        vault = Mock()
        vault.auth_service = make_auth()
        vault.trusted_local = False
        with self.assertRaisesRegex(ValueError, "same remote AuthService"):
            register_tools(
                FastMCP("registration-test", tasks=False),
                vault,
                ToolSelection(frozenset({"metadata_search"})),
                auth,
            )

    def test_tool_selection_can_register_only_explicitly_enabled_tools(self) -> None:
        auth = make_auth()
        vault = Mock()
        vault.auth_service = auth
        vault.trusted_local = False
        server = FastMCP("registration-test", tasks=False)
        register_tools(
            server,
            vault,
            ToolSelection(frozenset({"metadata_search"})),
            auth,
        )

        async def check_discovery_and_call() -> None:
            async with Client(server) as client:
                self.assertEqual(
                    {tool.name for tool in await client.list_tools()},
                    {"metadata_search"},
                )
                with self.assertRaises(ToolError):
                    await client.call_tool("full_text_search", {"keyword_query": "hidden"})
                with self.assertRaises(ToolError):
                    await client.call_tool(
                        "get_distinct_metadata_strings",
                        {"field": "projects"},
                    )

        asyncio.run(check_discovery_and_call())

    def test_distinct_metadata_strings_returns_bare_json_array(self) -> None:
        auth = make_auth()
        vault = Mock()
        vault.auth_service = auth
        vault.trusted_local = False
        vault.get_distinct_metadata_strings.side_effect = [("alpha", "beta"), ()]
        server = FastMCP("registration-test", tasks=False)
        register_tools(
            server,
            vault,
            ToolSelection(frozenset({"get_distinct_metadata_strings"})),
            auth,
        )
        principal = Principal(
            "alice@example.test",
            "https://accounts.google.com",
            frozenset({"reader"}),
        )
        token = current_principal.set(principal)
        try:
            asyncio.run(self._exercise_distinct_metadata_strings(server))
        finally:
            current_principal.reset(token)

        self.assertEqual(
            vault.get_distinct_metadata_strings.call_args_list,
            [
                (("projects", principal), {}),
                (("tags", principal), {}),
            ],
        )

    async def _exercise_distinct_metadata_strings(self, server: FastMCP) -> None:
        async with Client(server) as client:
            tools = await client.list_tools()
            tool = next(tool for tool in tools if tool.name == "get_distinct_metadata_strings")
            self.assertEqual(set(tool.inputSchema["properties"]), {"field"})
            self.assertEqual(tool.inputSchema["required"], ["field"])

            for field, expected in (
                ("projects", ["alpha", "beta"]),
                ("tags", []),
            ):
                result = await client.call_tool(
                    "get_distinct_metadata_strings",
                    {"field": field},
                )
                self.assertIsNone(result.structured_content)
                self.assertEqual(len(result.content), 1)
                self.assertEqual(json.loads(result.content[0].text), expected)
                self.assertEqual(
                    result.content[0].text,
                    json.dumps(expected, ensure_ascii=False, separators=(",", ":")),
                )

    def test_document_and_chunk_tool_names_map_to_vault_operations(self) -> None:
        auth = make_auth()
        vault = Mock()
        vault.auth_service = auth
        vault.trusted_local = False
        vault.get_distinct_metadata.return_value = DistinctMetadataResult(
            "category",
            ("demo",),
            1,
        )
        body = "document body"
        vault.get_chunk.return_value = Chunk(
            "chunk-1",
            "docs/readme.md",
            0,
            body,
            sha256(body.encode("utf-8")).hexdigest(),
        )
        vault.get_document.return_value = DocumentResult(
            "docs/readme.md",
            {"category": "demo"},
            body,
            "a" * 64,
        )
        vault.put_document.return_value = WriteResult("docs/new.md", "b" * 64, True)
        server = FastMCP("registration-test", tasks=False)
        register_tools(
            server,
            vault,
            ToolSelection(
                frozenset(
                    {
                        "get_distinct_metadata",
                        "get_chunk",
                        "get_document",
                        "put_document",
                        "delete_document",
                    }
                )
            ),
            auth,
        )
        principal = Principal(
            "alice@example.test",
            "https://accounts.google.com",
            frozenset({"reader", "writer"}),
        )
        token = current_principal.set(principal)
        try:
            asyncio.run(self._exercise_document_tools(server))
        finally:
            current_principal.reset(token)

        vault.get_distinct_metadata.assert_called_once_with(
            "category",
            principal,
            limit=3,
            cursor=None,
        )
        vault.get_chunk.assert_called_once_with("chunk-1", principal)
        vault.get_document.assert_called_once_with("docs/readme.md", principal)
        vault.put_document.assert_called_once_with(
            "docs/new.md",
            {"category": "new"},
            "new body",
            None,
            principal,
        )
        vault.delete_document.assert_called_once_with(
            "docs/readme.md",
            "c" * 64,
            principal,
        )

    async def _exercise_document_tools(self, server: FastMCP) -> None:
        async with Client(server) as client:
            await client.call_tool(
                "get_distinct_metadata",
                {"field": "category", "limit": 3},
            )
            await client.call_tool("get_chunk", {"chunk_id": "chunk-1"})
            await client.call_tool("get_document", {"path": "docs/readme.md"})
            await client.call_tool(
                "put_document",
                {
                    "path": "docs/new.md",
                    "metadata": {"category": "new"},
                    "body": "new body",
                },
            )
            await client.call_tool(
                "delete_document",
                {"path": "docs/readme.md", "expected_version": "c" * 64},
            )


if __name__ == "__main__":
    unittest.main()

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
from matlock_mcp.config import ALL_TOOLS, MCPServerConfig, ToolSelection
from matlock_mcp.controls import CallControls, RollingLimiter, current_principal
from matlock_mcp.registration import register_tools
from matlock_models import Chunk, Principal, SearchMeta, SearchRequest, SearchResult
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
        vault.embedding_enabled = False
        config = MCPServerConfig(
            base_url="https://mcp.example.test",
            google_client_id="client",
            google_client_secret="oauth-client-secret",
            signing_key="s" * 40,
            allowed_emails=frozenset({"alice@example.test"}),
            allowed_redirect_uris=("http://localhost:*/callback",),
            state_dir=Path("/tmp/matlock-mcp-registration-test"),
            enabled_tools=frozenset({"get_search_capabilities"}),
        )
        server = FastMCP("registration-test", tasks=False)
        server.add_middleware(CallControls(server, auth, config, RollingLimiter(10)))
        register_tools(server, vault, ToolSelection(config.enabled_tools), auth)

        async def call_without_identity() -> None:
            async with Client(server) as client:
                await client.call_tool(
                    "get_search_capabilities",
                    {},
                )

        with self.assertRaises(ToolError):
            asyncio.run(call_without_identity())
        vault.search.assert_not_called()

    def test_registered_tools_expose_hints_without_changing_schemas(self) -> None:
        auth = make_auth()
        vault = Mock()
        vault.auth_service = auth
        vault.trusted_local = False
        server = FastMCP("metadata-test", tasks=False)
        register_tools(server, vault, ToolSelection(ALL_TOOLS), auth)

        async def inspect_tools() -> None:
            async with Client(server) as client:
                tools = {tool.name: tool for tool in await client.list_tools()}
            self.assertEqual(set(tools), ALL_TOOLS)

            expected_descriptions = {
                "metadata_search": (
                    "Find authorized, current documents by metadata, attributes "
                    "and/or path. Filters are optional. Returns a page with "
                    "`results`, `total_count`, `next_cursor` and `truncated`; "
                    "document hits have null `chunk_id` and `content`."
                ),
                "full_text_search": (
                    "Find authorized, current chunks matching a literal full-text "
                    "phrase. Returns a page with `results`, `total_count`, "
                    "`next_cursor` and `truncated`."
                ),
                "get_search_capabilities": (
                    "Return the selected server search channels without exposing index details."
                ),
                "vector_search": (
                    "Find authorized, current chunks using a vector in the "
                    "configured embedding space. Returns a page with `results`, "
                    "`total_count`, `next_cursor` and `truncated`; vector hits "
                    "include `distance`."
                ),
                "semantic_search": (
                    "Find authorized, current chunks by embedding query text "
                    "with the configured server-side embedder. Returns a page "
                    "with `results`, `total_count`, `next_cursor` and `truncated`."
                ),
                "hybrid_knowledge_search": (
                    "Find authorized, current chunks by combining literal "
                    "full-text and semantic search with reciprocal-rank fusion "
                    "in neural mode; in FTS-only mode, searches the literal "
                    "full-text channel. Returns a page with "
                    "`results`, `total_count`, `next_cursor` and `truncated`."
                ),
                "get_distinct_metadata": (
                    "List distinct authorized scalar values at an effective "
                    "metadata path; arrays and objects are excluded. Returns "
                    "`field`, `values`, `total_count`, `next_cursor` and `truncated`."
                ),
                "get_distinct_metadata_strings": (
                    "List sorted distinct direct string elements from arrays at "
                    "an authorized effective metadata path. Ignores non-string "
                    "elements and non-array values. Returns a JSON array encoded "
                    "in one text content item; there is no pagination."
                ),
                "get_chunk": (
                    "Read an authorized, current indexed chunk. Returns "
                    "`chunk_id`, `source_path`, `ordinal`, `text` and "
                    "`content_sha256`."
                ),
                "get_document": (
                    "Read an authorized, current Markdown document. Returns "
                    "`path`, separate `metadata` and `body`, and the raw-file "
                    "`version`. Metadata and body may be sanitized by server "
                    "policy. Review this result before using its version to "
                    "update or delete."
                ),
                "put_document": (
                    "Create or update a Markdown document with separate metadata "
                    "and body. Metadata is written as YAML frontmatter; "
                    "frontmatter in `body` is not extracted. Supply metadata or "
                    "body; creation requires body and updates require a reviewed "
                    "version. Returns `path`, `version` and `created`. Indexing "
                    "and scans may delay subsequent visibility."
                ),
                "put_document_metadata": (
                    "Patch metadata of an existing document, using exactly one "
                    "of an object or YAML text and a reviewed version. Returns "
                    "`path`, `version` and `created`; indexing and scans may "
                    "delay visibility."
                ),
                "put_document_body": (
                    "Create or update a Markdown body. By default, initial YAML "
                    "frontmatter is extracted and patched into metadata, so this "
                    "may also change metadata. Invalid apparent frontmatter is "
                    "rejected. Returns `path`, `version` and `created`; indexing "
                    "and scans may delay visibility."
                ),
                "delete_document": (
                    "Delete an authorized current Markdown document using a "
                    "reviewed version. Returns `deleted: true` on success. A "
                    "reported index cleanup error can occur after file deletion "
                    "has committed."
                ),
            }
            read_only = {
                "metadata_search",
                "full_text_search",
                "get_search_capabilities",
                "vector_search",
                "semantic_search",
                "hybrid_knowledge_search",
                "get_distinct_metadata",
                "get_distinct_metadata_strings",
                "get_chunk",
                "get_document",
            }
            expected_fields = {
                "metadata_search": {
                    "metadata_filters", "attribute_filters", "limit", "cursor",
                    "path_pattern", "sort",
                },
                "get_search_capabilities": set(),
                "full_text_search": {
                    "keyword_query", "metadata_filters", "attribute_filters",
                    "limit", "cursor", "path_pattern",
                },
                "vector_search": {
                    "vector", "embedding_space", "metadata_filters",
                    "attribute_filters", "limit", "cursor", "path_pattern",
                },
                "semantic_search": {
                    "semantic_query", "metadata_filters", "attribute_filters",
                    "limit", "cursor", "path_pattern",
                },
                "hybrid_knowledge_search": {
                    "query", "metadata_filters", "attribute_filters", "limit",
                    "cursor", "path_pattern",
                },
                "get_distinct_metadata": {"field", "limit", "cursor"},
                "get_distinct_metadata_strings": {"field"},
                "get_chunk": {"chunk_id"},
                "get_document": {"path"},
                "put_document": {"path", "metadata", "body", "expected_version"},
                "put_document_metadata": {
                    "path", "expected_version", "metadata", "metadata_yaml",
                },
                "put_document_body": {
                    "path", "body", "expected_version", "literal",
                },
                "delete_document": {"path", "expected_version"},
            }
            expected_types = {
                "metadata_search": {
                    "metadata_filters": "object", "attribute_filters": "object",
                    "limit": "integer", "cursor": "string", "path_pattern": "string",
                    "sort": "string",
                },
                "get_search_capabilities": {},
                "full_text_search": {
                    "keyword_query": "string", "metadata_filters": "object",
                    "attribute_filters": "object", "limit": "integer",
                    "cursor": "string", "path_pattern": "string",
                },
                "vector_search": {
                    "vector": "array", "embedding_space": "string",
                    "metadata_filters": "object", "attribute_filters": "object",
                    "limit": "integer", "cursor": "string", "path_pattern": "string",
                },
                "semantic_search": {
                    "semantic_query": "string", "metadata_filters": "object",
                    "attribute_filters": "object", "limit": "integer",
                    "cursor": "string", "path_pattern": "string",
                },
                "hybrid_knowledge_search": {
                    "query": "string", "metadata_filters": "object",
                    "attribute_filters": "object", "limit": "integer",
                    "cursor": "string", "path_pattern": "string",
                },
                "get_distinct_metadata": {
                    "field": "string", "limit": "integer", "cursor": "string",
                },
                "get_distinct_metadata_strings": {"field": "string"},
                "get_chunk": {"chunk_id": "string"},
                "get_document": {"path": "string"},
                "put_document": {
                    "path": "string", "metadata": "object", "body": "string",
                    "expected_version": "string",
                },
                "put_document_metadata": {
                    "path": "string", "expected_version": "string",
                    "metadata": "object", "metadata_yaml": "string",
                },
                "put_document_body": {
                    "path": "string", "body": "string",
                    "expected_version": "string", "literal": "boolean",
                },
                "delete_document": {
                    "path": "string", "expected_version": "string",
                },
            }
            expected_required = {
                "metadata_search": [],
                "get_search_capabilities": [],
                "full_text_search": ["keyword_query"],
                "vector_search": ["vector", "embedding_space"],
                "semantic_search": ["semantic_query"],
                "hybrid_knowledge_search": ["query"],
                "get_distinct_metadata": ["field"],
                "get_distinct_metadata_strings": ["field"],
                "get_chunk": ["chunk_id"],
                "get_document": ["path"],
                "put_document": ["path"],
                "put_document_metadata": ["path", "expected_version"],
                "put_document_body": ["path", "body"],
                "delete_document": ["path", "expected_version"],
            }
            expected_defaults = {
                "metadata_search": {
                    "metadata_filters": None, "attribute_filters": None,
                    "limit": 20, "cursor": None, "path_pattern": None,
                    "sort": "default",
                },
                "full_text_search": {
                    "metadata_filters": None, "attribute_filters": None,
                    "limit": 20, "cursor": None, "path_pattern": None,
                },
                "vector_search": {
                    "metadata_filters": None, "attribute_filters": None,
                    "limit": 20, "cursor": None, "path_pattern": None,
                },
                "semantic_search": {
                    "metadata_filters": None, "attribute_filters": None,
                    "limit": 20, "cursor": None, "path_pattern": None,
                },
                "hybrid_knowledge_search": {
                    "metadata_filters": None, "attribute_filters": None,
                    "limit": 20, "cursor": None, "path_pattern": None,
                },
                "get_distinct_metadata": {"limit": 10, "cursor": None},
                "put_document": {
                    "metadata": None, "body": None, "expected_version": None,
                },
                "put_document_metadata": {"metadata": None, "metadata_yaml": None},
                "put_document_body": {"expected_version": None, "literal": False},
            }
            search_descriptions = {
                "metadata_filters": (
                    "Optional equality filters on effective document metadata, "
                    "including virtual metadata. Keys are dotted paths; all "
                    "entries must match. Arrays match as whole values, not by "
                    'membership. Example: {"project.name":"alpha"}.'
                ),
                "attribute_filters": (
                    "Optional equality filters on server-allowlisted attributes. "
                    "Keys start with `document.` or `chunk.`, for example "
                    "`document.reviewed`; all entries must match. Chunk filters "
                    "cannot match document-only metadata results."
                ),
                "limit": "Page size from 1 to 100; default 20.",
                "cursor": (
                    "Opaque `next_cursor` from a previous page. Reuse the same "
                    "tool, query, filters, path pattern, limit, sort (when "
                    "applicable) and caller; otherwise start a new search."
                ),
                "path_pattern": (
                    "Optional case-sensitive canonical vault-relative path "
                    "pattern, at most 4096 characters, using `/`. `*` matches "
                    "within a segment; a whole `**` segment matches zero or "
                    "more segments; `[*]` is a literal `*`. Example: "
                    "`projects/**/*.md`. Omit or use null for no path filter."
                ),
            }
            field_description = (
                "Dotted metadata path of identifiers, at most 128 characters, "
                "for example `project.name`."
            )
            path_description = (
                "Canonical vault-relative Markdown path using `/`, for example "
                "`projects/notes.md`."
            )
            version_description = (
                "Raw-file SHA-256 version from the `get_document` response "
                "whose contents were reviewed. On conflict, read and review again."
            )
            create_version_description = (
                version_description
                + " Required for updates; omit for exclusive creation."
            )
            expected_argument_descriptions = {
                name: dict(search_descriptions)
                for name in (
                    "metadata_search",
                    "full_text_search",
                    "vector_search",
                    "semantic_search",
                    "hybrid_knowledge_search",
                )
            }
            expected_argument_descriptions["get_search_capabilities"] = {}
            expected_argument_descriptions["metadata_search"]["sort"] = (
                "Result order for document hits. `default` preserves path ascending; "
                "`last_indexed_desc` orders by the latest successful index timestamp "
                "descending, then path ascending."
            )
            expected_argument_descriptions["full_text_search"]["keyword_query"] = (
                "Nonempty phrase to match as literal full text, not an FTS query expression."
            )
            expected_argument_descriptions["vector_search"].update({
                "vector": (
                    "Nonempty, finite, nonzero numeric vector matching the index dimensions."
                ),
                "embedding_space": "Embedding-space identifier matching the index.",
            })
            expected_argument_descriptions["semantic_search"]["semantic_query"] = (
                "Text to embed for semantic search."
            )
            expected_argument_descriptions["hybrid_knowledge_search"]["query"] = (
                "Nonempty text used as a literal full-text phrase and as the semantic query."
            )
            expected_argument_descriptions["get_distinct_metadata"] = {
                "field": field_description,
                "limit": "Page size from 1 to 100; default 10.",
                "cursor": (
                    "Opaque `next_cursor` from a previous page; reuse the same "
                    "field, limit and caller."
                ),
            }
            expected_argument_descriptions["get_distinct_metadata_strings"] = {
                "field": field_description,
            }
            expected_argument_descriptions["get_chunk"] = {
                "chunk_id": "Chunk identifier: 24 or 64 lowercase hexadecimal characters.",
            }
            expected_argument_descriptions["get_document"] = {
                "path": path_description,
            }
            expected_argument_descriptions["put_document"] = {
                "path": path_description,
                "metadata": (
                    "JSON object to merge into frontmatter metadata; not YAML or "
                    "JSON text. Omission preserves metadata on update. Default "
                    "merge is top-level shallow replacement; a trusted server "
                    "hook may change it."
                ),
                "body": (
                    "Markdown body. An empty body is valid; creation requires "
                    "body. Omission preserves body on update. Initial "
                    "frontmatter-looking text remains body and is not extracted "
                    "into metadata."
                ),
                "expected_version": create_version_description,
            }
            expected_argument_descriptions["put_document_metadata"] = {
                "path": path_description,
                "expected_version": version_description,
                "metadata": (
                    "JSON object patch, mutually exclusive with `metadata_yaml`. "
                    "By default, top-level keys replace existing values; nested "
                    "values replace and null is stored. A trusted server hook "
                    "may change the merge."
                ),
                "metadata_yaml": (
                    "YAML mapping text for the same metadata patch, mutually "
                    "exclusive with `metadata`; strict parsing applies."
                ),
            }
            expected_argument_descriptions["put_document_body"] = {
                "path": path_description,
                "body": (
                    "Body to write; initial YAML frontmatter is extracted unless "
                    "`literal` is true. An empty body is valid."
                ),
                "expected_version": create_version_description,
                "literal": (
                    "If true, preserve initial frontmatter-looking text as body "
                    "rather than extracting metadata; default false."
                ),
            }
            expected_argument_descriptions["delete_document"] = {
                "path": path_description,
                "expected_version": version_description,
            }

            for name, tool in tools.items():
                with self.subTest(tool=name):
                    self.assertEqual(tool.description, expected_descriptions[name])
                    self.assertEqual(
                        tool.annotations.model_dump(exclude_none=True),
                        (
                            {"readOnlyHint": True}
                            if name in read_only
                            else {
                                "readOnlyHint": False,
                                "destructiveHint": True,
                                "idempotentHint": False,
                            }
                        ),
                    )
                    schema = tool.inputSchema
                    properties = schema["properties"]
                    self.assertEqual(set(properties), expected_fields[name])
                    self.assertEqual(schema.get("required", []), expected_required[name])
                    for field, expected_type in expected_types[name].items():
                        property_schema = properties[field]
                        property_types = {property_schema.get("type")}
                        property_types.update(
                            branch.get("type")
                            for branch in property_schema.get("anyOf", [])
                        )
                        self.assertIn(expected_type, property_types)
                    if name == "vector_search":
                        self.assertEqual(
                            properties["vector"]["items"]["type"],
                            "number",
                        )
                    self.assertEqual(
                        set(expected_argument_descriptions[name]),
                        expected_fields[name],
                    )
                    for field, description in expected_argument_descriptions[name].items():
                        self.assertEqual(properties[field].get("description"), description)
                    for field, default in expected_defaults.get(name, {}).items():
                        self.assertEqual(properties[field]["default"], default)
                    expected_output_schema = (
                        None
                        if name == "get_distinct_metadata_strings"
                        else (
                            {
                                "additionalProperties": {"type": "boolean"},
                                "type": "object",
                            }
                            if name == "delete_document"
                            else {"additionalProperties": True, "type": "object"}
                        )
                    )
                    self.assertEqual(tool.outputSchema, expected_output_schema)

        asyncio.run(inspect_tools())

    def test_registered_tools_map_arguments_and_results_and_hide_disabled_tools(self) -> None:
        auth = make_auth()
        vault = Mock()
        vault.auth_service = auth
        vault.trusted_local = False
        vault.embedding_enabled = True

        def search(request: SearchRequest, principal: Principal) -> SearchResult:
            mode = request.mode
            return SearchResult(
                (),
                0,
                search_meta=SearchMeta(
                    mode=mode,
                    semantic_matching=(
                        None if mode == "vector" else mode in ("semantic", "hybrid")
                    ),
                    vector_search=mode in ("vector", "semantic", "hybrid"),
                ),
            )

        vault.search.side_effect = search
        selected = frozenset(
            {
                "metadata_search",
                "full_text_search",
                "get_search_capabilities",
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
                    "get_search_capabilities",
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
                    "sort": "last_indexed_desc",
                },
            )
            self.assertIsNotNone(result.structured_content)
            self.assertEqual(
                result.structured_content["search_meta"],
                {
                    "mode": "metadata",
                    "semantic_matching": False,
                    "vector_search": False,
                },
            )

            result = await client.call_tool(
                "full_text_search", {"keyword_query": "needle", "path_pattern": "notes/**/*.md"}
            )
            self.assertEqual(
                result.structured_content["search_meta"],
                {
                    "mode": "fts",
                    "semantic_matching": False,
                    "vector_search": False,
                },
            )
            result = await client.call_tool("get_search_capabilities", {})
            self.assertEqual(
                result.structured_content,
                {
                    "mode": "neural",
                    "semantic_matching": True,
                    "vector_search": True,
                    "hybrid_search": True,
                },
            )
            vault.embedding_enabled = False
            result = await client.call_tool("get_search_capabilities", {})
            self.assertEqual(
                result.structured_content,
                {
                    "mode": "fts_only",
                    "semantic_matching": False,
                    "vector_search": False,
                    "hybrid_search": True,
                },
            )
            vault.embedding_enabled = True
            result = await client.call_tool(
                "semantic_search", {"semantic_query": "meaning", "path_pattern": "notes/**/*.md"}
            )
            self.assertEqual(
                result.structured_content["search_meta"],
                {
                    "mode": "semantic",
                    "semantic_matching": True,
                    "vector_search": True,
                },
            )
            result = await client.call_tool(
                "vector_search",
                {
                    "vector": [1.0, 0.0],
                    "embedding_space": "demo-space",
                    "path_pattern": "notes/**/*.md",
                },
            )
            self.assertEqual(
                result.structured_content["search_meta"],
                {
                    "mode": "vector",
                    "semantic_matching": None,
                    "vector_search": True,
                },
            )
            result = await client.call_tool(
                "hybrid_knowledge_search", {"query": "combined", "path_pattern": "notes/**/*.md"}
            )
            self.assertEqual(
                result.structured_content["search_meta"],
                {
                    "mode": "hybrid",
                    "semantic_matching": True,
                    "vector_search": True,
                },
            )

        calls = vault.search.call_args_list
        self.assertEqual(len(calls), 5)
        self.assertTrue(all(call.args[0].path_pattern == "notes/**/*.md" for call in calls))
        self.assertEqual(calls[0].args[0].mode, "metadata")
        self.assertEqual(calls[0].args[0].metadata_filters, {"project": "demo"})
        self.assertEqual(calls[0].args[0].attribute_filters, {"document.review": True})
        self.assertEqual(calls[0].args[0].limit, 4)
        self.assertEqual(calls[0].args[0].sort, "last_indexed_desc")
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

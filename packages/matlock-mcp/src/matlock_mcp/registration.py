from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import asdict
from typing import Any

from fastmcp import FastMCP
from fastmcp.tools.tool import ToolResult
from matlock_auth import AuthService
from matlock_models import (
    Chunk,
    SearchCandidate,
    SearchRequest,
    SearchResult,
)
from matlock_vault import (
    DistinctMetadataResult,
    DocumentResult,
    InvalidInput,
    VaultService,
    WriteResult,
)
from mcp.types import TextContent

from .config import ALL_TOOLS, ToolSelection
from .controls import require_principal


def _candidate_result(candidate: SearchCandidate) -> dict[str, Any]:
    chunk = candidate.chunk
    result: dict[str, Any] = {
        "source_file": candidate.document.path,
        "metadata": candidate.document.effective_metadata,
        "document_attributes": None,
        "chunk_id": None if chunk is None else chunk.chunk_id,
        "chunk_attributes": None,
        "content": None if chunk is None else chunk.text,
        "content_truncated": False,
        "score": candidate.score,
        "channel": candidate.channel.value,
        "rank": candidate.rank,
    }
    if candidate.channel.value == "vector":
        result["distance"] = candidate.score
    return result


def _search_result(result: SearchResult) -> dict[str, object]:
    return {
        "results": [_candidate_result(candidate) for candidate in result.candidates],
        "total_count": result.total_count,
        "next_cursor": result.next_cursor,
        "truncated": result.truncated,
    }


def _distinct_result(result: DistinctMetadataResult) -> dict[str, object]:
    return {
        "field": result.field,
        "values": list(result.values),
        "total_count": result.total_count,
        "next_cursor": result.next_cursor,
        "truncated": result.truncated,
    }


def _chunk_result(chunk: Chunk) -> dict[str, object]:
    return asdict(chunk)


def _document_result(document: DocumentResult) -> dict[str, object]:
    return asdict(document)


def _write_result(result: WriteResult) -> dict[str, object]:
    return asdict(result)


def _filters(value: dict[str, Any] | None) -> dict[str, Any]:
    return {} if value is None else value


def _search_request(build: Callable[[], SearchRequest]) -> SearchRequest:
    try:
        return build()
    except (TypeError, ValueError) as exc:
        raise InvalidInput(str(exc)) from exc


def register_tools(
    server: FastMCP,
    vault: VaultService,
    enabled_tools: ToolSelection | Iterable[str],
    auth_service: AuthService,
) -> None:
    if vault.auth_service is not auth_service or vault.trusted_local:
        raise ValueError("MCP and vault must use the same remote AuthService")
    selected = (
        enabled_tools.enabled_tools
        if isinstance(enabled_tools, ToolSelection)
        else frozenset(enabled_tools)
    )
    if not selected <= ALL_TOOLS:
        raise ValueError(f"unknown tools: {', '.join(sorted(selected - ALL_TOOLS))}")

    def metadata_search(
        metadata_filters: dict[str, Any] | None = None,
        attribute_filters: dict[str, Any] | None = None,
        limit: int = 20,
        cursor: str | None = None,
        path_pattern: str | None = None,
    ) -> dict[str, object]:
        """Find documents using metadata filters or allowlisted document./chunk. attributes."""
        request = _search_request(
            lambda: SearchRequest(
                mode="metadata",
                metadata_filters=_filters(metadata_filters),
                attribute_filters=_filters(attribute_filters),
                limit=limit,
                cursor=cursor,
                path_pattern=path_pattern,
            )
        )
        return _search_result(vault.search(request, require_principal()))

    def full_text_search(
        keyword_query: str,
        metadata_filters: dict[str, Any] | None = None,
        attribute_filters: dict[str, Any] | None = None,
        limit: int = 20,
        cursor: str | None = None,
        path_pattern: str | None = None,
    ) -> dict[str, object]:
        """Find authorized chunks matching a full-text phrase."""
        request = _search_request(
            lambda: SearchRequest(
                query=keyword_query,
                mode="fts",
                metadata_filters=_filters(metadata_filters),
                attribute_filters=_filters(attribute_filters),
                limit=limit,
                cursor=cursor,
                path_pattern=path_pattern,
            )
        )
        return _search_result(vault.search(request, require_principal()))

    def vector_search(
        vector: list[float],
        embedding_space: str,
        metadata_filters: dict[str, Any] | None = None,
        attribute_filters: dict[str, Any] | None = None,
        limit: int = 20,
        cursor: str | None = None,
        path_pattern: str | None = None,
    ) -> dict[str, object]:
        """Find authorized chunks by a vector in the configured embedding space."""
        request = _search_request(
            lambda: SearchRequest(
                mode="vector",
                query_vector=tuple(vector),
                embedding_space=embedding_space,
                metadata_filters=_filters(metadata_filters),
                attribute_filters=_filters(attribute_filters),
                limit=limit,
                cursor=cursor,
                path_pattern=path_pattern,
            )
        )
        return _search_result(vault.search(request, require_principal()))

    def semantic_search(
        semantic_query: str,
        metadata_filters: dict[str, Any] | None = None,
        attribute_filters: dict[str, Any] | None = None,
        limit: int = 20,
        cursor: str | None = None,
        path_pattern: str | None = None,
    ) -> dict[str, object]:
        """Find authorized chunks using the vault's configured query embedder."""
        request = _search_request(
            lambda: SearchRequest(
                query=semantic_query,
                mode="semantic",
                metadata_filters=_filters(metadata_filters),
                attribute_filters=_filters(attribute_filters),
                limit=limit,
                cursor=cursor,
                path_pattern=path_pattern,
            )
        )
        return _search_result(vault.search(request, require_principal()))

    def hybrid_knowledge_search(
        query: str,
        metadata_filters: dict[str, Any] | None = None,
        attribute_filters: dict[str, Any] | None = None,
        limit: int = 20,
        cursor: str | None = None,
        path_pattern: str | None = None,
    ) -> dict[str, object]:
        """Combine authorized full-text and semantic results with reciprocal-rank fusion."""
        request = _search_request(
            lambda: SearchRequest(
                query=query,
                mode="hybrid",
                metadata_filters=_filters(metadata_filters),
                attribute_filters=_filters(attribute_filters),
                limit=limit,
                cursor=cursor,
                path_pattern=path_pattern,
            )
        )
        return _search_result(vault.search(request, require_principal()))

    def get_distinct_metadata(
        field: str,
        limit: int = 10,
        cursor: str | None = None,
    ) -> dict[str, object]:
        """List distinct authorized scalar metadata values."""
        return _distinct_result(
            vault.get_distinct_metadata(
                field,
                require_principal(),
                limit=limit,
                cursor=cursor,
            )
        )

    def get_distinct_metadata_strings(field: str) -> ToolResult:
        """List distinct string elements in an array-valued metadata path."""
        values = vault.get_distinct_metadata_strings(field, require_principal())
        content = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
        return ToolResult(content=[TextContent(type="text", text=content)])

    def get_chunk(chunk_id: str) -> dict[str, object]:
        """Retrieve an authorized, current indexed chunk."""
        return _chunk_result(vault.get_chunk(chunk_id, require_principal()))

    def get_document(path: str) -> dict[str, object]:
        """Read an authorized, current Markdown document."""
        return _document_result(vault.get_document(path, require_principal()))

    def put_document(
        path: str,
        metadata: dict[str, Any] | None = None,
        body: str | None = None,
        expected_version: str | None = None,
    ) -> dict[str, object]:
        """Create or update an authorized Markdown document."""
        return _write_result(
            vault.put_document(
                path,
                metadata,
                body,
                expected_version,
                require_principal(),
            )
        )

    def put_document_metadata(
        path: str,
        expected_version: str,
        metadata: dict[str, Any] | None = None,
        metadata_yaml: str | None = None,
    ) -> dict[str, object]:
        """Patch metadata using an object or YAML; updates require a reviewed version."""
        return _write_result(
            vault.put_document_metadata(
                path, expected_version, metadata, metadata_yaml, require_principal()
            )
        )

    def put_document_body(
        path: str,
        body: str,
        expected_version: str | None = None,
        literal: bool = False,
    ) -> dict[str, object]:
        """Write a body, extracting initial frontmatter unless literal is true."""
        return _write_result(
            vault.put_document_body(path, body, expected_version, literal, require_principal())
        )

    def delete_document(path: str, expected_version: str) -> dict[str, bool]:
        """Delete an authorized current Markdown document."""
        vault.delete_document(path, expected_version, require_principal())
        return {"deleted": True}

    functions: dict[str, Any] = {
        function.__name__: function
        for function in (
            metadata_search,
            full_text_search,
            vector_search,
            semantic_search,
            hybrid_knowledge_search,
            get_distinct_metadata,
            get_distinct_metadata_strings,
            get_chunk,
            get_document,
            put_document,
            put_document_metadata,
            put_document_body,
            delete_document,
        )
    }
    for name in sorted(selected):
        server.tool(functions[name], task=False)

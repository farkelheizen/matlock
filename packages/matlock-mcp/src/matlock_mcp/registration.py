from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import asdict
from typing import Annotated, Any, Literal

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
from mcp.types import TextContent, ToolAnnotations
from pydantic import Field

from .config import ALL_TOOLS, VECTOR_TOOLS, ToolSelection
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
        "last_indexed_at": candidate.document.indexed_at,
    }
    if candidate.channel.value == "vector":
        result["distance"] = candidate.score
    return result


def _search_result(result: SearchResult) -> dict[str, object]:
    if result.search_meta is None:
        raise ValueError("search result is missing execution metadata")
    return {
        "results": [_candidate_result(candidate) for candidate in result.candidates],
        "total_count": result.total_count,
        "next_cursor": result.next_cursor,
        "truncated": result.truncated,
        "search_meta": asdict(result.search_meta),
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


_SearchMetadataFilters = Annotated[
    dict[str, Any] | None,
    Field(
        description=(
            "Optional equality filters on effective document metadata, "
            "including virtual metadata. Keys are dotted paths; all entries "
            "must match. Arrays match as whole values, not by membership. "
            'Example: {"project.name":"alpha"}.'
        )
    ),
]
_SearchAttributeFilters = Annotated[
    dict[str, Any] | None,
    Field(
        description=(
            "Optional equality filters on server-allowlisted attributes. Keys "
            "start with `document.` or `chunk.`, for example `document.reviewed`; "
            "all entries must match. Chunk filters cannot match document-only "
            "metadata results."
        )
    ),
]
_SearchLimit = Annotated[int, Field(description="Page size from 1 to 100; default 20.")]
_SearchCursor = Annotated[
    str | None,
    Field(
        description=(
            "Opaque `next_cursor` from a previous page. Reuse the same tool, "
            "query, filters, path pattern, limit, sort (when applicable) and "
            "caller; otherwise start a new search."
        )
    ),
]
_MetadataSearchSort = Annotated[
    Literal["default", "last_indexed_desc"],
    Field(
        description=(
            "Result order for document hits. `default` preserves path ascending; "
            "`last_indexed_desc` orders by the latest successful index timestamp "
            "descending, then path ascending."
        )
    ),
]
_PathPattern = Annotated[
    str | None,
    Field(
        description=(
            "Optional case-sensitive canonical vault-relative path pattern, at "
            "most 4096 characters, using `/`. `*` matches within a segment; a "
            "whole `**` segment matches zero or more segments; `[*]` is a "
            "literal `*`. Example: `projects/**/*.md`. Omit or use null for no "
            "path filter."
        )
    ),
]
_MetadataField = Annotated[
    str,
    Field(
        description=(
            "Dotted metadata path of identifiers, at most 128 characters, for "
            "example `project.name`."
        )
    ),
]
_DocumentPath = Annotated[
    str,
    Field(
        description=(
            "Canonical vault-relative Markdown path using `/`, for example "
            "`projects/notes.md`."
        )
    ),
]
_ReviewedVersion = Annotated[
    str,
    Field(
        description=(
            "Raw-file SHA-256 version from the `get_document` response whose "
            "contents were reviewed. On conflict, read and review again."
        )
    ),
]
_CreateOrUpdateVersion = Annotated[
    str | None,
    Field(
        description=(
            "Raw-file SHA-256 version from the `get_document` response whose "
            "contents were reviewed. On conflict, read and review again. "
            "Required for updates; omit for exclusive creation."
        )
    ),
]
_KeywordQuery = Annotated[
    str,
    Field(
        description="Nonempty phrase to match as literal full text, not an FTS query expression."
    ),
]
_QueryVector = Annotated[
    list[float],
    Field(
        description="Nonempty, finite, nonzero numeric vector matching the index dimensions."
    ),
]
_EmbeddingSpace = Annotated[
    str,
    Field(description="Embedding-space identifier matching the index."),
]
_SemanticQuery = Annotated[str, Field(description="Text to embed for semantic search.")]
_HybridQuery = Annotated[
    str,
    Field(
        description=(
            "Nonempty text used as a literal full-text phrase and as the semantic query."
        )
    ),
]
_DistinctLimit = Annotated[int, Field(description="Page size from 1 to 100; default 10.")]
_DistinctCursor = Annotated[
    str | None,
    Field(
        description=(
            "Opaque `next_cursor` from a previous page; reuse the same field, "
            "limit and caller."
        )
    ),
]
_ChunkId = Annotated[
    str,
    Field(description="Chunk identifier: 24 or 64 lowercase hexadecimal characters."),
]
_PutDocumentMetadata = Annotated[
    dict[str, Any] | None,
    Field(
        description=(
            "JSON object to merge into frontmatter metadata; not YAML or JSON "
            "text. Omission preserves metadata on update. Default merge is "
            "top-level shallow replacement; a trusted server hook may change it."
        )
    ),
]
_PutDocumentBody = Annotated[
    str | None,
    Field(
        description=(
            "Markdown body. An empty body is valid; creation requires body. "
            "Omission preserves body on update. Initial frontmatter-looking "
            "text remains body and is not extracted into metadata."
        )
    ),
]
_MetadataPatch = Annotated[
    dict[str, Any] | None,
    Field(
        description=(
            "JSON object patch, mutually exclusive with `metadata_yaml`. By "
            "default, top-level keys replace existing values; nested values "
            "replace and null is stored. A trusted server hook may change the merge."
        )
    ),
]
_MetadataYamlPatch = Annotated[
    str | None,
    Field(
        description=(
            "YAML mapping text for the same metadata patch, mutually exclusive "
            "with `metadata`; strict parsing applies."
        )
    ),
]
_BodyInput = Annotated[
    str,
    Field(
        description=(
            "Body to write; initial YAML frontmatter is extracted unless "
            "`literal` is true. An empty body is valid."
        )
    ),
]
_LiteralBody = Annotated[
    bool,
    Field(
        description=(
            "If true, preserve initial frontmatter-looking text as body rather "
            "than extracting metadata; default false."
        )
    ),
]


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
        metadata_filters: _SearchMetadataFilters = None,
        attribute_filters: _SearchAttributeFilters = None,
        limit: _SearchLimit = 20,
        cursor: _SearchCursor = None,
        path_pattern: _PathPattern = None,
        sort: _MetadataSearchSort = "default",
    ) -> dict[str, object]:
        (
            "Find authorized, current documents by metadata, attributes and/or path."
            " Filters are optional. "
            "Returns a page with `results`, `total_count`, `next_cursor` and `truncated`; "
            "document hits have null `chunk_id` and `content`."
        )
        request = _search_request(
            lambda: SearchRequest(
                mode="metadata",
                metadata_filters=_filters(metadata_filters),
                attribute_filters=_filters(attribute_filters),
                limit=limit,
                cursor=cursor,
                path_pattern=path_pattern,
                sort=sort,
            )
        )
        return _search_result(vault.search(request, require_principal()))

    def full_text_search(
        keyword_query: _KeywordQuery,
        metadata_filters: _SearchMetadataFilters = None,
        attribute_filters: _SearchAttributeFilters = None,
        limit: _SearchLimit = 20,
        cursor: _SearchCursor = None,
        path_pattern: _PathPattern = None,
    ) -> dict[str, object]:
        (
            "Find authorized, current chunks matching a literal full-text phrase."
            " Returns a page with `results`, `total_count`, `next_cursor` and `truncated`."
        )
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
        vector: _QueryVector,
        embedding_space: _EmbeddingSpace,
        metadata_filters: _SearchMetadataFilters = None,
        attribute_filters: _SearchAttributeFilters = None,
        limit: _SearchLimit = 20,
        cursor: _SearchCursor = None,
        path_pattern: _PathPattern = None,
    ) -> dict[str, object]:
        (
            "Find authorized, current chunks using a vector in the configured embedding space."
            " Returns a page with `results`, `total_count`, `next_cursor` and `truncated`; "
            "vector hits include `distance`."
        )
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
        semantic_query: _SemanticQuery,
        metadata_filters: _SearchMetadataFilters = None,
        attribute_filters: _SearchAttributeFilters = None,
        limit: _SearchLimit = 20,
        cursor: _SearchCursor = None,
        path_pattern: _PathPattern = None,
    ) -> dict[str, object]:
        (
            "Find authorized, current chunks by embedding query text "
            "with the configured server-side embedder. "
            "Returns a page with `results`, `total_count`, `next_cursor` and `truncated`."
        )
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
        query: _HybridQuery,
        metadata_filters: _SearchMetadataFilters = None,
        attribute_filters: _SearchAttributeFilters = None,
        limit: _SearchLimit = 20,
        cursor: _SearchCursor = None,
        path_pattern: _PathPattern = None,
    ) -> dict[str, object]:
        (
            "Find authorized, current chunks by combining literal full-text "
            "and semantic search with reciprocal-rank fusion in neural mode; "
            "in FTS-only mode, searches the literal full-text channel. "
            "Returns a page with `results`, `total_count`, `next_cursor` and `truncated`."
        )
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

    def get_search_capabilities() -> dict[str, object]:
        """Return the selected server search channels without exposing index details."""
        require_principal()
        neural = vault.embedding_enabled
        return {
            "mode": "neural" if neural else "fts_only",
            "semantic_matching": neural
            and bool(selected & {"semantic_search", "hybrid_knowledge_search"}),
            "vector_search": neural and bool(selected & VECTOR_TOOLS),
            "hybrid_search": "hybrid_knowledge_search" in selected,
        }

    def get_distinct_metadata(
        field: _MetadataField,
        limit: _DistinctLimit = 10,
        cursor: _DistinctCursor = None,
    ) -> dict[str, object]:
        (
            "List distinct authorized scalar values at an effective metadata path; "
            "arrays and objects are excluded. "
            "Returns `field`, `values`, `total_count`, `next_cursor` and `truncated`."
        )
        return _distinct_result(
            vault.get_distinct_metadata(
                field,
                require_principal(),
                limit=limit,
                cursor=cursor,
            )
        )

    def get_distinct_metadata_strings(field: _MetadataField) -> ToolResult:
        (
            "List sorted distinct direct string elements from arrays at an "
            "authorized effective metadata path. Ignores non-string elements "
            "and non-array values. Returns a JSON array encoded in one text "
            "content item; there is no pagination."
        )
        values = vault.get_distinct_metadata_strings(field, require_principal())
        content = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
        return ToolResult(content=[TextContent(type="text", text=content)])

    def get_chunk(chunk_id: _ChunkId) -> dict[str, object]:
        (
            "Read an authorized, current indexed chunk. "
            "Returns `chunk_id`, `source_path`, `ordinal`, `text` and `content_sha256`."
        )
        return _chunk_result(vault.get_chunk(chunk_id, require_principal()))

    def get_document(path: _DocumentPath) -> dict[str, object]:
        (
            "Read an authorized, current Markdown document. "
            "Returns `path`, separate `metadata` and `body`, and the raw-file `version`. "
            "Metadata and body may be sanitized by server policy. Review this result "
            "before using its version to update or delete."
        )
        return _document_result(vault.get_document(path, require_principal()))

    def put_document(
        path: _DocumentPath,
        metadata: _PutDocumentMetadata = None,
        body: _PutDocumentBody = None,
        expected_version: _CreateOrUpdateVersion = None,
    ) -> dict[str, object]:
        (
            "Create or update a Markdown document with separate metadata and body. "
            "Metadata is written as YAML frontmatter; frontmatter in `body` is not "
            "extracted. Supply metadata or body; creation requires body and updates "
            "require a reviewed version. Returns `path`, `version` and `created`. "
            "Indexing and scans may delay subsequent visibility."
        )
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
        path: _DocumentPath,
        expected_version: _ReviewedVersion,
        metadata: _MetadataPatch = None,
        metadata_yaml: _MetadataYamlPatch = None,
    ) -> dict[str, object]:
        (
            "Patch metadata of an existing document, using exactly one of an "
            "object or YAML text and a reviewed version. "
            "Returns `path`, `version` and `created`; indexing and scans may delay visibility."
        )
        return _write_result(
            vault.put_document_metadata(
                path, expected_version, metadata, metadata_yaml, require_principal()
            )
        )

    def put_document_body(
        path: _DocumentPath,
        body: _BodyInput,
        expected_version: _CreateOrUpdateVersion = None,
        literal: _LiteralBody = False,
    ) -> dict[str, object]:
        (
            "Create or update a Markdown body. By default, initial YAML "
            "frontmatter is extracted and patched into metadata, so this may "
            "also change metadata. Invalid apparent frontmatter is rejected. "
            "Returns `path`, `version` and `created`; indexing and scans may delay visibility."
        )
        return _write_result(
            vault.put_document_body(path, body, expected_version, literal, require_principal())
        )

    def delete_document(path: _DocumentPath, expected_version: _ReviewedVersion) -> dict[str, bool]:
        (
            "Delete an authorized current Markdown document using a reviewed version. "
            "Returns `deleted: true` on success. A reported index cleanup error can "
            "occur after file deletion has committed."
        )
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
            get_search_capabilities,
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
    read_only_tools = {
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
    for name in sorted(selected):
        annotations = (
            ToolAnnotations(readOnlyHint=True)
            if name in read_only_tools
            else ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=False,
            )
        )
        server.tool(functions[name], task=False, annotations=annotations)

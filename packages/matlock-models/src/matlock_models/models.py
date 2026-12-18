from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Literal

from .json_value import JSONObject, json_object_copy
from .validation import canonical_relative_path, canonical_sha256, non_empty_string


class Action(StrEnum):
    SEARCH = "search"
    READ = "read"
    WRITE = "write"
    DELETE = "delete"


class SearchChannel(StrEnum):
    METADATA = "metadata"
    FTS = "fts"
    VECTOR = "vector"


class ScanStatus(StrEnum):
    CLEAN = "clean"
    BLOCKED = "blocked"
    PENDING = "pending"
    SKIPPED = "skipped"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class Principal:
    user_name: str
    issuer: str
    roles: frozenset[str] = field(default_factory=frozenset)
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        non_empty_string(self.user_name, "user_name")
        non_empty_string(self.issuer, "issuer")
        if isinstance(self.roles, (str, bytes)):
            raise ValueError("roles must be a collection of role names")
        try:
            roles = frozenset(self.roles)
        except TypeError as exc:
            raise ValueError("roles must be a collection of role names") from exc
        if any(not isinstance(role, str) or not role.strip() for role in roles):
            raise ValueError("roles must contain non-empty strings")
        object.__setattr__(self, "roles", roles)
        _validate_aware_datetime(self.expires_at, "expires_at")


@dataclass(frozen=True, slots=True)
class ResourceScope:
    path: str
    content_type: str | None = None
    project: str | None = None

    def __post_init__(self) -> None:
        canonical_relative_path(self.path)
        _optional_string(self.content_type, "content_type")
        _optional_string(self.project, "project")


@dataclass(frozen=True, slots=True)
class PermissionDecision:
    allowed: bool
    action: Action
    policy_version: int | str
    reason_code: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool):
            raise ValueError("allowed must be a bool")
        if not isinstance(self.action, Action):
            object.__setattr__(self, "action", Action(self.action))
        if isinstance(self.policy_version, bool) or not isinstance(
            self.policy_version, (int, str)
        ):
            raise ValueError("policy_version must be an integer or string")
        _optional_string(self.reason_code, "reason_code")


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    path: str
    frontmatter: JSONObject
    body: str

    def __post_init__(self) -> None:
        canonical_relative_path(self.path)
        if not isinstance(self.body, str):
            raise ValueError("body must be a string")
        object.__setattr__(self, "frontmatter", json_object_copy(self.frontmatter))


@dataclass(frozen=True, slots=True)
class IndexedDocument:
    path: str
    raw_sha256: str
    body: str
    body_sha256: str
    effective_metadata: JSONObject
    processing_fingerprint: str
    embedding_model: str | None = None
    embedding_version: str | None = None
    indexed_at: str | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        canonical_relative_path(self.path)
        canonical_sha256(self.raw_sha256)
        canonical_sha256(self.body_sha256)
        canonical_sha256(self.processing_fingerprint)
        if not isinstance(self.body, str):
            raise ValueError("body must be a string")
        if _text_sha256(self.body) != self.body_sha256:
            raise ValueError("body_sha256 does not match body")
        object.__setattr__(
            self, "effective_metadata", json_object_copy(self.effective_metadata)
        )
        _optional_string(self.embedding_model, "embedding_model")
        _optional_string(self.embedding_version, "embedding_version")
        _optional_string(self.indexed_at, "indexed_at")


@dataclass(frozen=True, slots=True)
class Chunk:
    chunk_id: str
    source_path: str
    ordinal: int
    text: str
    content_sha256: str

    def __post_init__(self) -> None:
        non_empty_string(self.chunk_id, "chunk_id")
        canonical_relative_path(self.source_path)
        if isinstance(self.ordinal, bool) or self.ordinal < 0:
            raise ValueError("ordinal must be a non-negative integer")
        if not isinstance(self.text, str):
            raise ValueError("text must be a string")
        canonical_sha256(self.content_sha256)
        if _text_sha256(self.text) != self.content_sha256:
            raise ValueError("content_sha256 does not match text")


@dataclass(frozen=True, slots=True)
class SearchRequest:
    query: str = ""
    mode: Literal["metadata", "fts", "vector", "semantic", "hybrid"] = "fts"
    metadata_filters: JSONObject = field(default_factory=dict)
    attribute_filters: JSONObject = field(default_factory=dict)
    limit: int = 20
    offset: int = 0
    cursor: str | None = None
    query_vector: tuple[float, ...] | None = None
    embedding_space: str | None = None
    path_pattern: str | None = None
    sort: Literal["default", "last_indexed_desc"] = "default"

    def __post_init__(self) -> None:
        if not isinstance(self.query, str):
            raise ValueError("query must be a string")
        if self.mode not in ("metadata", "fts", "vector", "semantic", "hybrid"):
            raise ValueError("unsupported search mode")
        if isinstance(self.limit, bool) or not isinstance(self.limit, int) or self.limit < 1:
            raise ValueError("limit must be a positive integer")
        if isinstance(self.offset, bool) or not isinstance(self.offset, int) or self.offset < 0:
            raise ValueError("offset must be a non-negative integer")
        _optional_string(self.cursor, "cursor")
        _optional_string(self.embedding_space, "embedding_space")
        if self.path_pattern is not None:
            canonical_relative_path(self.path_pattern)
            if len(self.path_pattern) > 4096:
                raise ValueError("path_pattern must not exceed 4096 characters")
            try:
                self.path_pattern.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("path_pattern must contain valid Unicode") from exc
        if self.sort not in ("default", "last_indexed_desc"):
            raise ValueError("unsupported search sort")
        if self.sort != "default" and self.mode != "metadata":
            raise ValueError("last_indexed_desc sort is only available for metadata search")
        if self.query_vector is not None:
            vector = tuple(self.query_vector)
            if not vector or any(
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                for value in vector
            ):
                raise ValueError("query_vector must contain finite numeric values")
            if not any(vector):
                raise ValueError("query_vector must be non-zero")
            object.__setattr__(self, "query_vector", vector)
        object.__setattr__(self, "metadata_filters", json_object_copy(self.metadata_filters))
        object.__setattr__(self, "attribute_filters", json_object_copy(self.attribute_filters))


@dataclass(frozen=True, slots=True)
class SearchCandidate:
    document: IndexedDocument
    score: float
    channel: SearchChannel
    chunk: Chunk | None = None
    rank: int | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.score, bool)
            or not isinstance(self.score, (int, float))
            or not math.isfinite(self.score)
        ):
            raise ValueError("score must be a finite number")
        if not isinstance(self.channel, SearchChannel):
            object.__setattr__(self, "channel", SearchChannel(self.channel))
        if self.rank is not None and (
            isinstance(self.rank, bool) or not isinstance(self.rank, int) or self.rank < 1
        ):
            raise ValueError("rank must be a positive integer")
        if self.chunk is not None and self.chunk.source_path != self.document.path:
            raise ValueError("candidate chunk must belong to its document")


@dataclass(frozen=True, slots=True)
class CandidatePage:
    candidates: tuple[SearchCandidate, ...]
    next_cursor: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidates", tuple(self.candidates))
        _optional_string(self.next_cursor, "next_cursor")


@dataclass(frozen=True, slots=True)
class SearchMeta:
    mode: Literal["metadata", "fts", "vector", "semantic", "hybrid"]
    semantic_matching: bool | None
    vector_search: bool

    def __post_init__(self) -> None:
        if self.mode not in ("metadata", "fts", "vector", "semantic", "hybrid"):
            raise ValueError("unsupported search metadata mode")
        if self.semantic_matching is not None and not isinstance(self.semantic_matching, bool):
            raise ValueError("semantic_matching must be a bool or None")
        if not isinstance(self.vector_search, bool):
            raise ValueError("vector_search must be a bool")


@dataclass(frozen=True, slots=True)
class SearchResult:
    candidates: tuple[SearchCandidate, ...]
    total_count: int
    next_cursor: str | None = None
    truncated: bool = False
    search_meta: SearchMeta | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidates", tuple(self.candidates))
        if (
            isinstance(self.total_count, bool)
            or not isinstance(self.total_count, int)
            or self.total_count < 0
        ):
            raise ValueError("total_count must be a non-negative integer")
        if not isinstance(self.truncated, bool):
            raise ValueError("truncated must be a bool")
        _optional_string(self.next_cursor, "next_cursor")
        if self.search_meta is not None and not isinstance(self.search_meta, SearchMeta):
            raise ValueError("search_meta must be SearchMeta or None")


@dataclass(frozen=True, slots=True)
class FileIdentity:
    device: int
    inode: int
    mode: int
    size: int
    mtime_ns: int
    link_count: int

    def __post_init__(self) -> None:
        for field_name in ("device", "inode", "mode", "size", "mtime_ns", "link_count"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class FileSnapshot:
    path: str
    raw_bytes: bytes
    raw_sha256: str
    identity: FileIdentity

    def __post_init__(self) -> None:
        canonical_relative_path(self.path)
        if not isinstance(self.raw_bytes, bytes):
            raise ValueError("raw_bytes must be bytes")
        canonical_sha256(self.raw_sha256)
        if not isinstance(self.identity, FileIdentity):
            raise ValueError("identity must be a FileIdentity")
        if hashlib.sha256(self.raw_bytes).hexdigest() != self.raw_sha256:
            raise ValueError("raw_sha256 does not match raw_bytes")

    @property
    def version(self) -> str:
        return self.raw_sha256


@dataclass(frozen=True, slots=True)
class LegacyDocumentBackfill:
    path: str
    expected_raw_sha256: str
    body: str
    body_sha256: str
    chunk_sha256s: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        canonical_relative_path(self.path)
        canonical_sha256(self.expected_raw_sha256)
        canonical_sha256(self.body_sha256)
        if not isinstance(self.body, str):
            raise ValueError("body must be a string")
        if _text_sha256(self.body) != self.body_sha256:
            raise ValueError("body_sha256 does not match body")
        object.__setattr__(self, "chunk_sha256s", tuple(self.chunk_sha256s))
        for digest in self.chunk_sha256s:
            canonical_sha256(digest)


@dataclass(frozen=True, slots=True)
class LegacyBackfillTarget:
    path: str
    expected_raw_sha256: str
    chunk_sha256s: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        canonical_relative_path(self.path)
        canonical_sha256(self.expected_raw_sha256)
        object.__setattr__(self, "chunk_sha256s", tuple(self.chunk_sha256s))
        for digest in self.chunk_sha256s:
            canonical_sha256(digest)


@dataclass(frozen=True, slots=True)
class ContentAttribute:
    domain: Literal["document", "chunk"]
    sha256: str
    values: JSONObject
    fingerprint: str

    def __post_init__(self) -> None:
        if self.domain not in ("document", "chunk"):
            raise ValueError("domain must be 'document' or 'chunk'")
        canonical_sha256(self.sha256)
        canonical_sha256(self.fingerprint)
        object.__setattr__(self, "values", json_object_copy(self.values))


@dataclass(frozen=True, slots=True)
class IngestFailure:
    path: str | None
    stage: str
    error_code: str

    def __post_init__(self) -> None:
        _optional_string(self.path, "path")
        if self.path is not None:
            canonical_relative_path(self.path)
        non_empty_string(self.stage, "stage")
        non_empty_string(self.error_code, "error_code")


@dataclass(frozen=True, slots=True)
class IngestReport:
    discovered: int = 0
    processed: int = 0
    skipped: int = 0
    removed: int = 0
    failures: tuple[IngestFailure, ...] = ()
    inventory_complete: bool = True

    def __post_init__(self) -> None:
        for field_name in ("discovered", "processed", "skipped", "removed"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        object.__setattr__(self, "failures", tuple(self.failures))


@dataclass(frozen=True, slots=True)
class ScanItem:
    domain: Literal["document", "chunk"]
    sha256: str
    content: str

    def __post_init__(self) -> None:
        if self.domain not in ("document", "chunk"):
            raise ValueError("domain must be 'document' or 'chunk'")
        canonical_sha256(self.sha256)
        if not isinstance(self.content, str):
            raise ValueError("content must be a string")


@dataclass(frozen=True, slots=True)
class ScanResult:
    status: ScanStatus
    risk: int | None
    fingerprint: str
    attributes: JSONObject = field(default_factory=dict)
    error_code: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, ScanStatus):
            object.__setattr__(self, "status", ScanStatus(self.status))
        if self.risk is not None and (
            isinstance(self.risk, bool) or not isinstance(self.risk, int) or self.risk < 0
        ):
            raise ValueError("risk must be a non-negative integer or None")
        canonical_sha256(self.fingerprint)
        object.__setattr__(self, "attributes", json_object_copy(self.attributes))
        _optional_string(self.error_code, "error_code")


@dataclass(frozen=True, slots=True)
class ScanReport:
    requested: int = 0
    evaluated: int = 0
    clean: int = 0
    blocked: int = 0
    failed: int = 0
    dry_run: bool = False

    def __post_init__(self) -> None:
        for field_name in ("requested", "evaluated", "clean", "blocked", "failed"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        if not isinstance(self.dry_run, bool):
            raise ValueError("dry_run must be a bool")


def _optional_string(value: str | None, field_name: str) -> None:
    if value is not None:
        non_empty_string(value, field_name)


def _validate_aware_datetime(value: datetime | None, field_name: str) -> None:
    if value is not None:
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{field_name} must be a timezone-aware datetime")


def _text_sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

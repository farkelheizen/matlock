from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import secrets
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import Literal

from matlock_auth import AuthService
from matlock_db import IndexReadSnapshot, IndexRepository
from matlock_fs import (
    ConcurrentModification,
    FileTooLarge,
    FileUnavailable,
    UnsafePath,
    VaultFS,
)
from matlock_history import HistoryError, HistoryEvent, HistoryStore
from matlock_models import (
    Action,
    Chunk,
    FileSnapshot,
    IndexedDocument,
    JSONObject,
    JSONValue,
    Principal,
    ResourceScope,
    SearchCandidate,
    SearchChannel,
    SearchMeta,
    SearchRequest,
    SearchResult,
    canonical_relative_path,
    canonical_sha256,
    json_object_copy,
)
from matlock_text import (
    Embedder,
    EmbeddingError,
    TextConfig,
    TextError,
    embed_query,
    parse_body,
    parse_markdown,
    parse_metadata_text,
    serialize_markdown,
)

from .errors import (
    AccessDenied,
    DocumentNotFound,
    HookError,
    InvalidCursor,
    InvalidInput,
    PartialCommitError,
    ResourceExhausted,
    RestoreIndexError,
    VaultConfigurationError,
    VaultError,
    VersionConflict,
)
from .models import (
    DistinctMetadataResult,
    DocumentResult,
    FreshnessBudget,
    MetadataMergeHook,
    ReadSanitizeHook,
    ScanDisclosurePolicy,
    WriteResult,
)

_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
_CHUNK_ID = re.compile(r"(?:[a-f0-9]{24}|[a-f0-9]{64})\Z")
_CURSOR_SIGNATURE_SIZE = hashlib.sha256().digest_size
_LOG = logging.getLogger("matlock_vault")


class _MissingValue:
    pass


_MISSING = _MissingValue()
_RRF_CONSTANT = 60
_CANDIDATE_PAGE_SIZE = 100
_MAX_LIMIT = 100


def _validate_input_path(path: str) -> None:
    try:
        canonical_relative_path(path)
    except (TypeError, ValueError) as exc:
        raise InvalidInput(str(exc)) from exc


def _validate_input_version(version: str) -> None:
    try:
        canonical_sha256(version)
    except (TypeError, ValueError) as exc:
        raise InvalidInput(str(exc)) from exc


class VaultService:
    def __init__(
        self,
        repository: IndexRepository,
        filesystem: VaultFS,
        expected_processing_fingerprint: str,
        auth_service: AuthService | None = None,
        *,
        trusted_local: bool = False,
        text_config: TextConfig | None = None,
        query_embedder: Embedder | None = None,
        embedding_enabled: bool | None = None,
        embedding_space: str | None = None,
        freshness_budget: FreshnessBudget | None = None,
        disclosure_policy: ScanDisclosurePolicy | None = None,
        attribute_filter_allowlist: Mapping[str, Iterable[str]] | None = None,
        metadata_merge_hook: MetadataMergeHook | None = None,
        read_sanitize_hook: ReadSanitizeHook | None = None,
        history_store: HistoryStore | None = None,
        snapshot_failure_policy: str = "best_effort",
        restore_indexer: Callable[[str], None] | None = None,
    ) -> None:
        canonical_sha256(expected_processing_fingerprint)
        if not isinstance(trusted_local, bool):
            raise TypeError("trusted_local must be a bool")
        if snapshot_failure_policy not in ("best_effort", "fail_closed"):
            raise VaultConfigurationError(
                "snapshot_failure_policy must be best_effort or fail_closed"
            )
        if (auth_service is None) == (not trusted_local):
            raise VaultConfigurationError(
                "configure AuthService for remote use or explicitly enable trusted_local"
            )
        self.repository = repository
        self.filesystem = filesystem
        self.expected_processing_fingerprint = expected_processing_fingerprint
        self.auth_service = auth_service
        self.history_store = history_store
        self.snapshot_failure_policy = snapshot_failure_policy
        self.restore_indexer = restore_indexer
        self.trusted_local = trusted_local
        self.text_config = text_config
        if query_embedder is not None and (
            not isinstance(embedding_space, str) or not embedding_space.strip()
        ):
            raise VaultConfigurationError("query embedding requires a configured embedding_space")
        if embedding_enabled is None:
            embedding_enabled = query_embedder is not None or embedding_space is not None
        if not isinstance(embedding_enabled, bool):
            raise TypeError("embedding_enabled must be a bool or None")
        if embedding_space is not None and (
            not isinstance(embedding_space, str) or not embedding_space.strip()
        ):
            raise VaultConfigurationError("embedding_space must be a non-empty string")
        self.query_embedder = query_embedder
        self.embedding_enabled = embedding_enabled
        self.embedding_space = embedding_space
        configured_budget = FreshnessBudget() if freshness_budget is None else freshness_budget
        self._freshness_limits = (
            configured_budget.max_bytes,
            configured_budget.max_files,
        )
        self.disclosure_policy = disclosure_policy
        self.metadata_merge_hook = metadata_merge_hook
        self.read_sanitize_hook = read_sanitize_hook
        self._cursor_key = secrets.token_bytes(32)
        self._attribute_filter_allowlist = self._validate_attribute_allowlist(
            attribute_filter_allowlist
        )
        self._require_merge_hook_for_metadata_scopes()

    @staticmethod
    def _validate_attribute_allowlist(
        allowlist: Mapping[str, Iterable[str]] | None,
    ) -> dict[str, frozenset[str]]:
        result: dict[str, frozenset[str]] = {"document": frozenset(), "chunk": frozenset()}
        if allowlist is None:
            return result
        if not isinstance(allowlist, Mapping):
            raise TypeError("attribute_filter_allowlist must be a mapping")
        if set(allowlist) - {"document", "chunk"}:
            raise ValueError("attribute filter domains must be document or chunk")
        for domain, keys in allowlist.items():
            if isinstance(keys, (str, bytes)):
                raise ValueError("attribute filter keys must be a collection")
            try:
                values = tuple(keys)
            except TypeError as exc:
                raise ValueError("attribute filter keys must be iterable") from exc
            if any(not isinstance(key, str) or _FIELD.fullmatch(key) is None for key in values):
                raise ValueError("attribute filter keys must be dot-separated identifiers")
            result[domain] = frozenset(values)
        return result

    def _require_merge_hook_for_metadata_scopes(self) -> None:
        if self.auth_service is not None and any(
            rule.content_type is not None or rule.project is not None
            for rule in self.auth_service.policy_snapshot.rules
        ):
            if self.metadata_merge_hook is None:
                raise VaultConfigurationError(
                    "metadata-scoped ACL rules require a metadata merge hook"
                )

    def _validate_principal(self, principal: Principal | None) -> None:
        if self.auth_service is None:
            if principal is not None:
                raise AccessDenied("trusted local services do not accept remote principals")
        elif principal is None:
            raise AccessDenied("an authenticated principal is required")
        elif not isinstance(principal, Principal):
            raise TypeError("principal must be a Principal")

    @staticmethod
    def _history_principal(principal: Principal | None) -> str:
        if principal is None:
            return "trusted_local"
        value = f"{principal.issuer}|{principal.user_name}"
        normalized = "".join(character for character in value if character.isprintable())[:256]
        return normalized or "authenticated"

    def _capture_preimage(self, snapshot: FileSnapshot) -> tuple[str | None, bool]:
        if self.history_store is None:
            return None, False
        try:
            return self.history_store.put_snapshot(snapshot.raw_bytes), False
        except (HistoryError, OSError) as exc:
            if self.snapshot_failure_policy == "fail_closed":
                raise VaultError(
                    "required pre-image snapshot could not be persisted; mutation was not applied"
                ) from exc
            _LOG.warning("pre-image snapshot persistence failed for %s", snapshot.path)
            return None, True

    def _append_history_event(self, event: HistoryEvent) -> None:
        if self.history_store is None:
            return
        try:
            self.history_store.record_event(event)
        except (HistoryError, OSError):
            _LOG.warning("history event append failed for %s", event.path)

    def _record_mutation(
        self,
        *,
        op: Literal["create", "update", "delete"],
        path: str,
        principal: Principal | None,
        before_sha256: str | None,
        after_sha256: str | None,
        snapshot_sha256: str | None,
        source: Literal["mcp", "cli"] = "mcp",
        snapshot_failed: bool = False,
        status: Literal["ok", "partial_commit", "error", "skipped"] = "ok",
        error_code: str | None = None,
    ) -> None:
        if self.history_store is None:
            return
        self._append_history_event(
            HistoryEvent(
                ts=datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),
                source=source,
                op=op,
                path=path,
                principal=self._history_principal(principal),
                before_sha256=before_sha256,
                after_sha256=after_sha256,
                status=status,
                snapshot_sha256=snapshot_sha256,
                reason="pre-image snapshot persistence failed" if snapshot_failed else None,
                error_code=error_code or ("snapshot_failed" if snapshot_failed else None),
            )
        )

    def _preauthorize_path(self, principal: Principal | None, action: Action, path: str) -> bool:
        if self.auth_service is None:
            return True
        if principal is None:
            raise AccessDenied("an authenticated principal is required")
        decision = self.auth_service.preauthorize_path(principal, action, path)
        return decision is None or decision.allowed

    def _authorize(self, principal: Principal | None, action: Action, scope: ResourceScope) -> bool:
        if self.auth_service is None:
            return True
        if principal is None:
            raise AccessDenied("an authenticated principal is required")
        return self.auth_service.authorize(principal, action, scope).allowed

    @staticmethod
    def _scope(document: IndexedDocument) -> ResourceScope:
        content_type = document.effective_metadata.get("content_type")
        project = document.effective_metadata.get("project")
        return ResourceScope(
            document.path,
            content_type if isinstance(content_type, str) and content_type else None,
            project if isinstance(project, str) and project else None,
        )

    def _new_budget(self) -> FreshnessBudget:
        return FreshnessBudget(*self._freshness_limits)

    def check_document_freshness(
        self, path: str, indexed_sha256: str, budget: FreshnessBudget
    ) -> bool:
        canonical_relative_path(path)
        canonical_sha256(indexed_sha256)
        if not isinstance(budget, FreshnessBudget):
            raise TypeError("budget must be a FreshnessBudget")
        if path not in budget.snapshots:
            if budget.files_checked >= budget.max_files:
                raise ResourceExhausted("freshness file budget exceeded")
            budget.files_checked += 1
            remaining_bytes = budget.max_bytes - budget.bytes_read
            try:
                snapshot = self.filesystem.read_file(path, max_bytes=remaining_bytes)
            except FileTooLarge as exc:
                raise ResourceExhausted("freshness byte budget exceeded") from exc
            except (FileUnavailable, UnsafePath, ConcurrentModification):
                snapshot = None
            else:
                assert snapshot is not None
                budget.bytes_read += len(snapshot.raw_bytes)
            budget.snapshots[path] = snapshot
        snapshot = budget.snapshots[path]
        return snapshot is not None and hmac.compare_digest(snapshot.raw_sha256, indexed_sha256)

    def _is_document_visible(
        self,
        snapshot: IndexReadSnapshot,
        document: IndexedDocument,
        principal: Principal | None,
        action: Action,
        budget: FreshnessBudget,
        *,
        require_all_chunks: bool,
        path_prechecked: bool = False,
    ) -> bool:
        if not path_prechecked and not self._preauthorize_path(principal, action, document.path):
            return False
        if document.processing_fingerprint != self.expected_processing_fingerprint:
            return False
        if not self.check_document_freshness(document.path, document.raw_sha256, budget):
            return False
        if not self._authorize(principal, action, self._scope(document)):
            return False
        if self.disclosure_policy is None:
            return True
        if not self._scan_is_clean(snapshot.get_attributes("document", document.body_sha256)):
            return False
        if require_all_chunks:
            for chunk in snapshot.get_chunks_for_document(document.path):
                if not self._scan_is_clean(snapshot.get_attributes("chunk", chunk.content_sha256)):
                    return False
        return True

    def _scan_is_clean(self, attributes: JSONObject) -> bool:
        policy = self.disclosure_policy
        if policy is None:
            return True
        result = attributes.get(policy.namespace)
        if not isinstance(result, dict):
            return False
        risk = result.get("risk")
        return (
            result.get("status") == "clean"
            and result.get("fingerprint") == policy.fingerprint
            and isinstance(risk, int)
            and not isinstance(risk, bool)
            and 0 <= risk <= 4
        )

    @staticmethod
    def _field_value(value: JSONObject, field: str) -> JSONValue | _MissingValue:
        current: JSONValue = value
        for part in field.split("."):
            if not isinstance(current, dict) or part not in current:
                return _MISSING
            current = current[part]
        return current

    @staticmethod
    def _json_equal(left: object, right: object) -> bool:
        return json.dumps(
            left,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ) == json.dumps(
            right,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def _attribute_filters_match(
        self, snapshot: IndexReadSnapshot, candidate: SearchCandidate, filters: JSONObject
    ) -> bool:
        for field, expected in filters.items():
            domain, separator, key = field.partition(".")
            if not separator or domain not in ("document", "chunk"):
                raise InvalidInput("attribute filter keys must start with document. or chunk.")
            if key not in self._attribute_filter_allowlist[domain]:
                raise InvalidInput(f"attribute filter is not allowlisted: {field}")
            if domain == "chunk":
                if candidate.chunk is None:
                    return False
                digest = candidate.chunk.content_sha256
            else:
                digest = candidate.document.body_sha256
            attributes = snapshot.get_attributes(domain, digest)
            actual = self._field_value(attributes, key)
            if isinstance(actual, _MissingValue) or not self._json_equal(actual, expected):
                return False
        return True

    def _validate_attribute_filters(self, filters: JSONObject) -> None:
        for field in filters:
            domain, separator, key = field.partition(".")
            if not separator or domain not in ("document", "chunk"):
                raise InvalidInput("attribute filter keys must start with document. or chunk.")
            if key not in self._attribute_filter_allowlist[domain]:
                raise InvalidInput(f"attribute filter is not allowlisted: {field}")

    def _cursor_fingerprint(
        self, operation: str, request: object, principal: Principal | None
    ) -> str:
        auth_version: int | None = None
        if self.auth_service is not None:
            auth_version = self.auth_service.policy_snapshot.policy_version
        payload = {
            "operation": operation,
            "request": request,
            "processing_fingerprint": self.expected_processing_fingerprint,
            "scan_fingerprint": (
                None if self.disclosure_policy is None else self.disclosure_policy.fingerprint
            ),
            "policy_version": auth_version,
            "principal": (
                None
                if principal is None
                else {
                    "issuer": principal.issuer,
                    "user_name": principal.user_name,
                    "roles": sorted(principal.roles),
                }
            ),
        }
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _encode_cursor(self, fingerprint: str, offset: int) -> str:
        payload = json.dumps(
            {"fingerprint": fingerprint, "offset": offset, "version": 1},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        signature = hmac.new(self._cursor_key, payload, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(payload + signature).rstrip(b"=").decode("ascii")

    def _decode_cursor(self, cursor: str, fingerprint: str) -> int:
        if not isinstance(cursor, str) or len(cursor) > 2048:
            raise InvalidCursor("cursor is invalid")
        try:
            encoded = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        except (ValueError, binascii.Error) as exc:
            raise InvalidCursor("cursor is invalid") from exc
        if len(encoded) <= _CURSOR_SIGNATURE_SIZE:
            raise InvalidCursor("cursor is invalid")
        payload = encoded[:-_CURSOR_SIGNATURE_SIZE]
        signature = encoded[-_CURSOR_SIGNATURE_SIZE:]
        expected_signature = hmac.new(self._cursor_key, payload, hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected_signature):
            raise InvalidCursor("cursor is invalid")
        try:
            state = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvalidCursor("cursor is invalid") from exc
        if not isinstance(state, dict):
            raise InvalidCursor("cursor does not match this request")
        offset = state.get("offset")
        if (
            state.get("version") != 1
            or state.get("fingerprint") != fingerprint
            or isinstance(offset, bool)
            or not isinstance(offset, int)
            or offset < 0
        ):
            raise InvalidCursor("cursor does not match this request")
        return offset

    def _request_offset(self, offset: int, cursor: str | None, fingerprint: str) -> int:
        if cursor is None:
            return offset
        if offset != 0:
            raise InvalidCursor("cursor and offset cannot be combined")
        return self._decode_cursor(cursor, fingerprint)

    def _channels(self, mode: str) -> tuple[SearchChannel, ...]:
        if mode == "metadata":
            return (SearchChannel.METADATA,)
        if mode == "fts":
            return (SearchChannel.FTS,)
        if mode in ("vector", "semantic"):
            return (SearchChannel.VECTOR,)
        if mode == "hybrid":
            return (SearchChannel.FTS, SearchChannel.VECTOR)
        raise ValueError("unsupported search mode")

    def _eligible_channel(
        self,
        snapshot: IndexReadSnapshot,
        request: SearchRequest,
        channel: SearchChannel,
        principal: Principal | None,
        budget: FreshnessBudget,
    ) -> list[SearchCandidate]:
        page_request = replace(request, offset=0, cursor=None)
        page_cursor: str | None = None
        seen_cursors: set[str] = set()
        visible: list[SearchCandidate] = []
        path_visibility: dict[str, bool] = {}
        document_visibility: dict[str, bool] = {}
        while True:
            page = snapshot.search_candidates(
                page_request, channel, page_cursor, _CANDIDATE_PAGE_SIZE
            )
            for candidate in page.candidates:
                path = candidate.document.path
                path_allowed = path_visibility.get(path)
                if path_allowed is None:
                    path_allowed = self._preauthorize_path(principal, Action.SEARCH, path)
                    path_visibility[path] = path_allowed
                    if not path_allowed:
                        document_visibility[path] = False
                if not path_allowed:
                    continue
                if not self._attribute_filters_match(
                    snapshot, candidate, request.attribute_filters
                ):
                    continue
                is_visible = document_visibility.get(path)
                if is_visible is None:
                    is_visible = self._is_document_visible(
                        snapshot,
                        candidate.document,
                        principal,
                        Action.SEARCH,
                        budget,
                        require_all_chunks=True,
                        path_prechecked=True,
                    )
                    document_visibility[path] = is_visible
                if is_visible:
                    visible.append(candidate)
            next_cursor = page.next_cursor
            if next_cursor is None:
                break
            if next_cursor in seen_cursors or next_cursor == page_cursor:
                raise VaultError("index returned a non-advancing candidate cursor")
            seen_cursors.add(next_cursor)
            page_cursor = next_cursor
        return [replace(candidate, rank=index) for index, candidate in enumerate(visible, 1)]

    @staticmethod
    def _candidate_key(candidate: SearchCandidate) -> str:
        return candidate.chunk.chunk_id if candidate.chunk is not None else candidate.document.path

    @staticmethod
    def _candidate_tie_key(candidate: SearchCandidate) -> tuple[str, int, str]:
        chunk = candidate.chunk
        return (
            candidate.document.path,
            0 if chunk is None else chunk.ordinal,
            "" if chunk is None else chunk.chunk_id,
        )

    def _fuse(
        self,
        channels: tuple[list[SearchCandidate], ...],
    ) -> list[SearchCandidate]:
        fused: dict[str, tuple[SearchCandidate, float]] = {}
        for candidates in channels:
            for rank, candidate in enumerate(candidates, 1):
                key = self._candidate_key(candidate)
                previous = fused.get(key)
                score = 1.0 / (_RRF_CONSTANT + rank)
                if previous is None:
                    fused[key] = (candidate, score)
                else:
                    fused[key] = (previous[0], previous[1] + score)
        ordered = sorted(
            fused.values(),
            key=lambda item: (-item[1], self._candidate_tie_key(item[0])),
        )
        return [
            replace(candidate, score=score, rank=rank)
            for rank, (candidate, score) in enumerate(ordered, 1)
        ]

    def search(self, request: SearchRequest, principal: Principal | None = None) -> SearchResult:
        self._validate_principal(principal)
        if not isinstance(request, SearchRequest):
            raise TypeError("request must be a SearchRequest")
        if request.limit > _MAX_LIMIT:
            raise InvalidInput(f"limit must not exceed {_MAX_LIMIT}")
        self._validate_attribute_filters(request.attribute_filters)
        if request.mode in ("vector", "semantic") and not self.embedding_enabled:
            raise VaultConfigurationError(
                f"{request.mode} search is unavailable in FTS-only mode; "
                "select a separately initialized neural index"
            )
        effective_mode = request.mode
        if request.mode == "hybrid" and not self.embedding_enabled:
            effective_mode = "fts"
        search_request = request
        if effective_mode in ("semantic", "hybrid") and request.query_vector is None:
            if self.query_embedder is None or self.embedding_space is None:
                raise VaultConfigurationError(
                    "semantic search requires a query embedder and embedding_space"
                )
            try:
                vector = embed_query(self.query_embedder, request.query)
            except EmbeddingError as exc:
                raise VaultError("query embedding failed") from exc
            search_request = replace(
                request,
                query_vector=vector,
                embedding_space=self.embedding_space,
            )
        normalized_request = replace(search_request, offset=0, cursor=None)
        fingerprint_request = asdict(normalized_request)
        if normalized_request.path_pattern is None:
            fingerprint_request.pop("path_pattern")
        if normalized_request.sort == "default":
            fingerprint_request.pop("sort")
        if request.mode == "hybrid":
            fingerprint_request["effective_mode"] = effective_mode
        fingerprint = self._cursor_fingerprint("search", fingerprint_request, principal)
        offset = self._request_offset(request.offset, request.cursor, fingerprint)
        budget = self._new_budget()
        with self.repository.read_snapshot() as snapshot:
            channels = (
                (SearchChannel.FTS,)
                if effective_mode == "fts"
                else self._channels(request.mode)
            )
            candidates_by_channel = tuple(
                self._eligible_channel(snapshot, normalized_request, channel, principal, budget)
                for channel in channels
            )
            if effective_mode == "hybrid":
                candidates = self._fuse(candidates_by_channel)
            else:
                candidates = candidates_by_channel[0]
            if request.sort == "last_indexed_desc":
                if any(candidate.document.indexed_at is None for candidate in candidates):
                    raise VaultError("index result is missing its indexing timestamp")
                candidates = sorted(candidates, key=self._candidate_tie_key)
                candidates.sort(
                    key=lambda candidate: candidate.document.indexed_at or "",
                    reverse=True,
                )
                candidates = [
                    replace(candidate, rank=rank)
                    for rank, candidate in enumerate(candidates, 1)
                ]
            page = candidates[offset : offset + request.limit]
            next_cursor = (
                self._encode_cursor(fingerprint, offset + request.limit)
                if offset + request.limit < len(candidates)
                else None
            )
        if effective_mode in ("metadata", "fts"):
            semantic_matching: bool | None = False
        elif request.query_vector is not None or request.mode == "vector":
            semantic_matching = None
        else:
            semantic_matching = True
        return SearchResult(
            tuple(page),
            len(candidates),
            next_cursor,
            False,
            SearchMeta(
                mode=effective_mode,
                semantic_matching=semantic_matching,
                vector_search=effective_mode in ("vector", "semantic", "hybrid"),
            ),
        )

    @staticmethod
    def _metadata_value(metadata: JSONObject, field: str) -> JSONValue | _MissingValue:
        value = VaultService._field_value(metadata, field)
        if value is _MISSING or isinstance(value, (dict, list)):
            return _MISSING
        return value

    @staticmethod
    def _distinct_sort_key(value: JSONValue) -> tuple[int, object]:
        if value is None:
            return (0, 0)
        if isinstance(value, bool):
            return (1, int(value))
        if isinstance(value, (int, float)):
            return (2, value)
        return (3, value)

    def get_distinct_metadata(
        self,
        field: str,
        principal: Principal | None = None,
        *,
        limit: int = 10,
        cursor: str | None = None,
    ) -> DistinctMetadataResult:
        self._validate_principal(principal)
        if not isinstance(field, str) or len(field) > 128 or _FIELD.fullmatch(field) is None:
            raise InvalidInput("field must contain dot-separated identifiers")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_LIMIT:
            raise InvalidInput(f"limit must be between 1 and {_MAX_LIMIT}")
        fingerprint = self._cursor_fingerprint(
            "distinct", {"field": field, "limit": limit}, principal
        )
        offset = self._request_offset(0, cursor, fingerprint)
        values: dict[str, JSONValue] = {}
        budget = self._new_budget()
        with self.repository.read_snapshot() as snapshot:
            page_cursor: str | None = None
            seen_cursors: set[str] = set()
            visibility: dict[str, bool] = {}
            while True:
                page = snapshot.distinct_metadata_candidates(
                    field, page_cursor, _CANDIDATE_PAGE_SIZE
                )
                for candidate in page.candidates:
                    path = candidate.document.path
                    is_visible = visibility.get(path)
                    if is_visible is None:
                        try:
                            is_visible = self._is_document_visible(
                                snapshot,
                                candidate.document,
                                principal,
                                Action.SEARCH,
                                budget,
                                require_all_chunks=True,
                            )
                        except AccessDenied:
                            is_visible = False
                        visibility[path] = is_visible
                    if not is_visible:
                        continue
                    value = self._metadata_value(candidate.document.effective_metadata, field)
                    if isinstance(value, _MissingValue):
                        continue
                    key = json.dumps(
                        value,
                        ensure_ascii=False,
                        allow_nan=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    values[key] = value
                next_cursor = page.next_cursor
                if next_cursor is None:
                    break
                if next_cursor in seen_cursors or next_cursor == page_cursor:
                    raise VaultError("index returned a non-advancing distinct cursor")
                seen_cursors.add(next_cursor)
                page_cursor = next_cursor
        ordered_values = sorted(values.values(), key=self._distinct_sort_key)
        result_page = ordered_values[offset : offset + limit]
        next_cursor = (
            self._encode_cursor(fingerprint, offset + limit)
            if offset + limit < len(ordered_values)
            else None
        )
        return DistinctMetadataResult(
            field, tuple(result_page), len(ordered_values), next_cursor, False
        )

    def get_distinct_metadata_strings(
        self,
        field: str,
        principal: Principal | None = None,
    ) -> tuple[str, ...]:
        self._validate_principal(principal)
        if not isinstance(field, str) or len(field) > 128 or _FIELD.fullmatch(field) is None:
            raise InvalidInput("field must contain dot-separated identifiers")
        values: set[str] = set()
        budget = self._new_budget()
        with self.repository.read_snapshot() as snapshot:
            page_cursor: str | None = None
            seen_cursors: set[str] = set()
            visibility: dict[str, bool] = {}
            while True:
                page = snapshot.distinct_metadata_candidates(
                    field, page_cursor, _CANDIDATE_PAGE_SIZE
                )
                for candidate in page.candidates:
                    path = candidate.document.path
                    is_visible = visibility.get(path)
                    if is_visible is None:
                        try:
                            is_visible = self._is_document_visible(
                                snapshot,
                                candidate.document,
                                principal,
                                Action.SEARCH,
                                budget,
                                require_all_chunks=True,
                            )
                        except AccessDenied:
                            is_visible = False
                        visibility[path] = is_visible
                    if not is_visible:
                        continue
                    value = self._field_value(candidate.document.effective_metadata, field)
                    if isinstance(value, list):
                        values.update(element for element in value if isinstance(element, str))
                next_cursor = page.next_cursor
                if next_cursor is None:
                    break
                if next_cursor in seen_cursors or next_cursor == page_cursor:
                    raise VaultError("index returned a non-advancing distinct cursor")
                seen_cursors.add(next_cursor)
                page_cursor = next_cursor
        return tuple(sorted(values))

    def get_chunk(self, chunk_id: str, principal: Principal | None = None) -> Chunk:
        self._validate_principal(principal)
        if not isinstance(chunk_id, str) or _CHUNK_ID.fullmatch(chunk_id) is None:
            raise InvalidInput("chunk_id must be a 24- or 64-character hexadecimal identifier")
        budget = self._new_budget()
        with self.repository.read_snapshot() as snapshot:
            chunk = snapshot.get_chunk(chunk_id)
            if chunk is None:
                raise DocumentNotFound("chunk not found")
            document = snapshot.get_document(chunk.source_path)
            if document is None:
                raise DocumentNotFound("chunk not found")
            try:
                visible = self._is_document_visible(
                    snapshot,
                    document,
                    principal,
                    Action.READ,
                    budget,
                    require_all_chunks=False,
                )
            except AccessDenied:
                visible = False
            if not visible:
                raise DocumentNotFound("chunk not found")
            if self.disclosure_policy is not None and not self._scan_is_clean(
                snapshot.get_attributes("chunk", chunk.content_sha256)
            ):
                raise DocumentNotFound("chunk not found")
            return chunk

    def _parse_snapshot(
        self, path: str, snapshot: FileSnapshot, document: IndexedDocument
    ) -> tuple[JSONObject, str]:
        try:
            parsed = parse_markdown(path, snapshot.raw_bytes, self.text_config)
        except TextError as exc:
            raise DocumentNotFound("document is unavailable") from exc
        if hashlib.sha256(parsed.body.encode("utf-8")).hexdigest() != document.body_sha256:
            raise DocumentNotFound("document is unavailable")
        return parsed.frontmatter, parsed.body

    def get_document(self, path: str, principal: Principal | None = None) -> DocumentResult:
        self._validate_principal(principal)
        _validate_input_path(path)
        if not self._preauthorize_path(principal, Action.READ, path):
            raise AccessDenied("not authorized")
        budget = self._new_budget()
        with self.repository.read_snapshot() as snapshot:
            document = snapshot.get_document(path)
            if document is None:
                raise DocumentNotFound("document not found")
            if document.processing_fingerprint != self.expected_processing_fingerprint:
                raise DocumentNotFound("document not found")
            if not self.check_document_freshness(path, document.raw_sha256, budget):
                raise DocumentNotFound("document not found")
            if not self._authorize(principal, Action.READ, self._scope(document)):
                raise AccessDenied("not authorized")
            if self.disclosure_policy is not None:
                if not self._scan_is_clean(
                    snapshot.get_attributes("document", document.body_sha256)
                ) or any(
                    not self._scan_is_clean(snapshot.get_attributes("chunk", chunk.content_sha256))
                    for chunk in snapshot.get_chunks_for_document(path)
                ):
                    raise DocumentNotFound("document not found")
            file_snapshot = budget.snapshots[path]
            if file_snapshot is None:
                raise DocumentNotFound("document not found")
            metadata, body = self._parse_snapshot(path, file_snapshot, document)

        if self.read_sanitize_hook is not None:
            try:
                sanitized_metadata, sanitized_body = self.read_sanitize_hook(
                    principal, path, metadata, body
                )
                metadata = json_object_copy(sanitized_metadata)
                if not isinstance(sanitized_body, str):
                    raise TypeError("sanitized body must be text")
                serialized = serialize_markdown(metadata, sanitized_body, self.text_config)
                parsed_sanitized = parse_markdown(path, serialized, self.text_config)
                metadata, body = parsed_sanitized.frontmatter, parsed_sanitized.body
            except Exception as exc:
                raise HookError("read sanitization hook failed") from exc
        return DocumentResult(path, metadata, body, file_snapshot.raw_sha256)

    def _merge_metadata(
        self,
        principal: Principal | None,
        path: str,
        operation: Literal["create", "update"],
        current_scope: ResourceScope | None,
        existing_metadata: JSONObject,
        submitted_patch: JSONObject,
    ) -> JSONObject:
        if self.metadata_merge_hook is None:
            merged = dict(existing_metadata)
            merged.update(submitted_patch)
            return json_object_copy(merged)
        self._require_merge_hook_for_metadata_scopes()
        try:
            result = self.metadata_merge_hook(
                principal,
                path,
                operation,
                current_scope,
                existing_metadata,
                submitted_patch,
            )
        except Exception as exc:
            raise HookError("metadata merge hook failed") from exc
        if result is None:
            raise AccessDenied("metadata merge hook denied the write")
        try:
            return json_object_copy(result)
        except (TypeError, ValueError) as exc:
            raise HookError("metadata merge hook returned invalid metadata") from exc

    def put_document(
        self,
        path: str,
        metadata: Mapping[str, object] | None = None,
        body: str | None = None,
        expected_version: str | None = None,
        principal: Principal | None = None,
        *,
        source: Literal["mcp", "cli"] = "mcp",
    ) -> WriteResult:
        if source not in ("mcp", "cli"):
            raise InvalidInput("unsupported mutation source")
        self._validate_principal(principal)
        _validate_input_path(path)
        if metadata is None and body is None:
            raise InvalidInput("metadata or body is required")
        if body is not None and not isinstance(body, str):
            raise TypeError("body must be text or None")
        try:
            submitted_patch = {} if metadata is None else json_object_copy(metadata)
        except (TypeError, ValueError) as exc:
            raise InvalidInput(str(exc)) from exc
        if expected_version is not None:
            _validate_input_version(expected_version)
        self._require_merge_hook_for_metadata_scopes()
        budget = self._new_budget()
        preimage_snapshot: FileSnapshot | None = None
        with self.repository.read_snapshot() as snapshot:
            document = snapshot.get_document(path)
            if document is None:
                if expected_version is not None:
                    raise VersionConflict("document version is no longer current")
                if not self._preauthorize_path(principal, Action.WRITE, path):
                    raise AccessDenied("not authorized")
                if body is None:
                    raise InvalidInput("creating a document requires a body")
                final_metadata = self._merge_metadata(
                    principal,
                    path,
                    "create",
                    None,
                    {},
                    submitted_patch,
                )
                serialized = serialize_markdown(final_metadata, body, self.text_config)
                created = True
            else:
                if expected_version is None:
                    raise VersionConflict("updates require an expected version")
                if not hmac.compare_digest(expected_version, document.raw_sha256):
                    raise VersionConflict("document version is no longer current")
                for action in (Action.READ, Action.WRITE):
                    if not self._preauthorize_path(principal, action, path):
                        raise AccessDenied("not authorized")
                if document.processing_fingerprint != self.expected_processing_fingerprint:
                    raise VersionConflict("document version is no longer current")
                if not self.check_document_freshness(path, document.raw_sha256, budget):
                    raise VersionConflict("document version is no longer current")
                file_snapshot = budget.snapshots[path]
                if file_snapshot is None:
                    raise VersionConflict("document version is no longer current")
                preimage_snapshot = file_snapshot
                current_scope = self._scope(document)
                read_allowed = self._authorize(principal, Action.READ, current_scope)
                write_allowed = self._authorize(principal, Action.WRITE, current_scope)
                if not read_allowed or not write_allowed:
                    raise AccessDenied("not authorized")
                existing_metadata, existing_body = self._parse_snapshot(
                    path, file_snapshot, document
                )
                final_metadata = self._merge_metadata(
                    principal,
                    path,
                    "update",
                    current_scope,
                    existing_metadata,
                    submitted_patch,
                )
                next_body = existing_body if body is None else body
                serialized = serialize_markdown(final_metadata, next_body, self.text_config)
                created = False

        snapshot_sha256, snapshot_failed = (
            self._capture_preimage(preimage_snapshot)
            if preimage_snapshot is not None
            else (None, False)
        )
        if created:
            if self.filesystem.file_exists(path):
                raise VersionConflict("a file already exists at this path")
            try:
                committed = self.filesystem.write_file_atomic(
                    path,
                    serialized,
                    create_only=True,
                    create_parents=True,
                )
            except ConcurrentModification as exc:
                raise VersionConflict("a file already exists at this path") from exc
        else:
            if expected_version is None:
                raise VersionConflict("updates require an expected version")
            try:
                committed = self.filesystem.write_file_atomic(
                    path,
                    serialized,
                    expected_sha256=expected_version,
                )
            except ConcurrentModification as exc:
                raise VersionConflict("document version is no longer current") from exc
        self._record_mutation(
            op="create" if created else "update",
            path=path,
            principal=principal,
            before_sha256=None if created else expected_version,
            after_sha256=committed.raw_sha256,
            snapshot_sha256=snapshot_sha256,
            snapshot_failed=snapshot_failed,
            source=source,
        )
        return WriteResult(path, committed.raw_sha256, created)

    def put_document_metadata(
        self,
        path: str,
        expected_version: str,
        metadata: Mapping[str, object] | None = None,
        metadata_yaml: str | None = None,
        principal: Principal | None = None,
        *,
        source: Literal["mcp", "cli"] = "mcp",
    ) -> WriteResult:
        if (metadata is None) == (metadata_yaml is None):
            raise InvalidInput("provide exactly one of metadata or metadata_yaml")
        if expected_version is None:
            raise InvalidInput("metadata updates require an expected version")
        if metadata_yaml is not None:
            try:
                metadata = parse_metadata_text(metadata_yaml, "yaml", self.text_config)
            except TextError as exc:
                raise InvalidInput(str(exc)) from exc
        return self.put_document(path, metadata, None, expected_version, principal, source=source)

    def put_document_body(
        self,
        path: str,
        body: str,
        expected_version: str | None = None,
        literal: bool = False,
        principal: Principal | None = None,
        *,
        source: Literal["mcp", "cli"] = "mcp",
    ) -> WriteResult:
        if not isinstance(literal, bool):
            raise InvalidInput("literal must be a bool")
        if not isinstance(body, str):
            raise InvalidInput("document body must be text")
        try:
            metadata, next_body = (None, body) if literal else parse_body(
                path, body, self.text_config
            )
        except TextError as exc:
            raise InvalidInput(str(exc)) from exc
        return self.put_document(
            path, metadata, next_body, expected_version, principal, source=source
        )

    def delete_document(
        self,
        path: str,
        expected_version: str,
        principal: Principal | None = None,
    ) -> None:
        self._validate_principal(principal)
        _validate_input_path(path)
        _validate_input_version(expected_version)
        if not self._preauthorize_path(principal, Action.DELETE, path):
            raise AccessDenied("not authorized")
        budget = self._new_budget()
        preimage_snapshot: FileSnapshot | None = None
        with self.repository.read_snapshot() as snapshot:
            document = snapshot.get_document(path)
            if document is None or document.raw_sha256 != expected_version:
                raise VersionConflict("document version is no longer current")
            if document.processing_fingerprint != self.expected_processing_fingerprint:
                raise VersionConflict("document version is no longer current")
            if not self.check_document_freshness(path, document.raw_sha256, budget):
                raise VersionConflict("document version is no longer current")
            if not self._authorize(principal, Action.DELETE, self._scope(document)):
                raise AccessDenied("not authorized")
            preimage_snapshot = budget.snapshots[path]
            if preimage_snapshot is None:
                raise VersionConflict("document version is no longer current")
        snapshot_sha256, snapshot_failed = self._capture_preimage(preimage_snapshot)
        try:
            self.filesystem.delete_file(path, expected_version)
        except (ConcurrentModification, FileUnavailable, UnsafePath) as exc:
            raise VersionConflict("document version is no longer current") from exc
        try:
            self.repository.remove_document(path)
        except Exception as exc:
            self._record_mutation(
                op="delete",
                path=path,
                principal=principal,
                before_sha256=expected_version,
                after_sha256=None,
                snapshot_sha256=snapshot_sha256,
                snapshot_failed=snapshot_failed,
                status="partial_commit",
                error_code="index_cleanup_failed",
            )
            raise PartialCommitError("file deletion committed but index cleanup failed") from exc
        self._record_mutation(
            op="delete",
            path=path,
            principal=principal,
            before_sha256=expected_version,
            after_sha256=None,
            snapshot_sha256=snapshot_sha256,
            snapshot_failed=snapshot_failed,
        )

    def restore_document(self, path: str, snapshot_sha256: str) -> WriteResult:
        if not self.trusted_local:
            raise AccessDenied("restore is only available to trusted-local services")
        if self.history_store is None or self.restore_indexer is None:
            raise VaultConfigurationError("restore requires history storage and index catch-up")
        canonical_relative_path(path)
        canonical_sha256(snapshot_sha256)
        raw_bytes = self.history_store.read_snapshot(snapshot_sha256)
        current_snapshot: FileSnapshot | None
        if self.filesystem.file_exists(path):
            current_snapshot = self.filesystem.read_file(path)
        else:
            current_snapshot = None
        preimage_sha256, preimage_failed = (
            self._capture_preimage(current_snapshot)
            if current_snapshot is not None
            else (None, False)
        )
        if current_snapshot is None:
            committed = self.filesystem.write_file_atomic(
                path,
                raw_bytes,
                create_only=True,
                create_parents=True,
            )
        else:
            committed = self.filesystem.write_file_atomic(
                path,
                raw_bytes,
                expected_sha256=current_snapshot.raw_sha256,
            )
        try:
            self.restore_indexer(path)
        except RestoreIndexError as exc:
            self._record_restore(
                path=path,
                before_sha256=None if current_snapshot is None else current_snapshot.raw_sha256,
                after_sha256=committed.raw_sha256,
                snapshot_sha256=preimage_sha256,
                restored_from_sha256=snapshot_sha256,
                snapshot_failed=preimage_failed,
                status="partial_commit",
                error_code=exc.error_code,
            )
            raise
        self._record_restore(
            path=path,
            before_sha256=None if current_snapshot is None else current_snapshot.raw_sha256,
            after_sha256=committed.raw_sha256,
            snapshot_sha256=preimage_sha256,
            restored_from_sha256=snapshot_sha256,
            snapshot_failed=preimage_failed,
            status="ok",
        )
        return WriteResult(path, committed.raw_sha256, current_snapshot is None)

    def _record_restore(
        self,
        *,
        path: str,
        before_sha256: str | None,
        after_sha256: str,
        snapshot_sha256: str | None,
        restored_from_sha256: str,
        snapshot_failed: bool,
        status: Literal["ok", "partial_commit"],
        error_code: str | None = None,
    ) -> None:
        if self.history_store is None:
            return
        self._append_history_event(
            HistoryEvent(
                ts=datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),
                source="restore",
                op="restore",
                path=path,
                principal="trusted_local",
                before_sha256=before_sha256,
                after_sha256=after_sha256,
                status=status,
                snapshot_sha256=snapshot_sha256,
                restored_from_sha256=restored_from_sha256,
                reason="pre-image snapshot persistence failed" if snapshot_failed else None,
                error_code=error_code or ("snapshot_failed" if snapshot_failed else None),
            )
        )

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Literal

from matlock_db import (
    BusyError,
    IndexRepository,
    RepositoryError,
    SubDocumentCacheMiss,
)
from matlock_fs import ConcurrentModification, FileUnavailable, UnsafePath, VaultFS
from matlock_history import HistoryError, HistoryEvent, HistoryStore
from matlock_models import (
    IndexedDocument,
    IngestFailure,
    IngestReport,
    JSONValue,
    LegacyBackfillTarget,
    LegacyDocumentBackfill,
    SubDocumentBatch,
    canonical_relative_path,
    json_object_copy,
)
from matlock_text import (
    ChunkOptions,
    Embedder,
    EmbeddingSpace,
    KeywordTokenizer,
    TextConfig,
    TextError,
    Tokenizer,
    chunk_markdown,
    parse_markdown,
    parse_markdown_ast,
)
from matlock_text import (
    processing_fingerprint as make_processing_fingerprint,
)

from .config import IngestConfig
from .errors import IngestError
from .extractors import SubDocumentExtractor
from .models import DocumentContext, MetadataHook, PathOutcome, ProgressCallback

_LOG = logging.getLogger("matlock_ingest")
_PARSER_VERSION = "matlock-text/v1"


class IngestPipeline:
    def __init__(
        self,
        repository: IndexRepository,
        filesystem: VaultFS,
        *,
        config: IngestConfig | None = None,
        text_config: TextConfig | None = None,
        chunk_options: ChunkOptions | None = None,
        tokenizer: Tokenizer | None = None,
        embedder: Embedder | None = None,
        metadata_hook: MetadataHook | None = None,
        metadata_hook_fingerprint: str | None = None,
        history_store: HistoryStore | None = None,
        extractors: Sequence[SubDocumentExtractor] = (),
    ) -> None:
        self.repository = repository
        self.filesystem = filesystem
        self.config = IngestConfig() if config is None else config
        self.text_config = TextConfig() if text_config is None else text_config
        self.chunk_options = ChunkOptions() if chunk_options is None else chunk_options
        if embedder is not None and tokenizer is not None and tokenizer is not embedder.tokenizer:
            raise ValueError("an embedder's tokenizer must also chunk the document")
        self.embedder = embedder
        self.tokenizer = (
            embedder.tokenizer
            if embedder is not None
            else (KeywordTokenizer() if tokenizer is None else tokenizer)
        )
        self.metadata_hook = metadata_hook
        self.history_store = history_store
        self.extractors = tuple(extractors)
        if any(not isinstance(item, SubDocumentExtractor) for item in self.extractors):
            raise TypeError("extractors must contain SubDocumentExtractor values")
        if self.extractors:
            self.repository.configure_sub_documents(
                tuple(item.definition for item in self.extractors)
            )
        if (metadata_hook is None) != (metadata_hook_fingerprint is None):
            raise ValueError("metadata hooks require a stable fingerprint")
        if metadata_hook_fingerprint is not None and not metadata_hook_fingerprint.strip():
            raise ValueError("metadata_hook_fingerprint must be non-empty")
        self.metadata_hook_fingerprint = metadata_hook_fingerprint
        self._fingerprint = self._make_fingerprint()

    def _embedding_space(self) -> EmbeddingSpace | None:
        if self.embedder is None:
            return None
        return EmbeddingSpace(
            model_name=self.embedder.model_name,
            model_version=self.embedder.version,
            dimensions=self.embedder.dimensions,
            tokenizer_identity=self.embedder.tokenizer.identity,
            tokenizer_version=self.embedder.tokenizer.version,
            max_input_tokens=self.embedder.max_input_tokens,
        )

    def _make_fingerprint(self) -> str:
        text_config = json.dumps(
            asdict(self.text_config),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        parser_version = hashlib.sha256(f"{_PARSER_VERSION}:{text_config}".encode()).hexdigest()
        hook_fingerprints: tuple[str, ...] = (
            () if self.metadata_hook_fingerprint is None else (self.metadata_hook_fingerprint,)
        )
        for extractor in self.extractors:
            payload = json.dumps(
                asdict(extractor.definition),
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            hook_fingerprints += (hashlib.sha256(payload).hexdigest(),)
        return make_processing_fingerprint(
            parser_version,
            self.chunk_options,
            f"{self.tokenizer.identity}@{self.tokenizer.version}",
            self._embedding_space(),
            hook_fingerprints,
        )

    def processing_fingerprint(self) -> str:
        return self._fingerprint

    @staticmethod
    def _error_code(error: Exception) -> str:
        names = {
            BusyError: "database_busy",
            ConcurrentModification: "file_changed",
            FileUnavailable: "file_unavailable",
            UnsafePath: "unsafe_path",
            TextError: "invalid_markdown",
        }
        for error_type, code in names.items():
            if isinstance(error, error_type):
                return code
        return type(error).__name__.lower()

    @classmethod
    def _raise_stage(cls, path: str | None, stage: str, error: Exception) -> None:
        retryable = isinstance(
            error, (BusyError, ConcurrentModification, FileUnavailable, SubDocumentCacheMiss)
        )
        raise IngestError(
            IngestFailure(path, stage, cls._error_code(error)),
            retryable=retryable,
        ) from error

    def _process_once(self, path: str) -> PathOutcome:
        try:
            snapshot = self.filesystem.read_file(path, self.text_config.max_file_bytes)
        except (FileUnavailable, UnsafePath) as exc:
            self._raise_stage(path, "read", exc)

        try:
            with self.repository.read_snapshot() as index:
                indexed = index.get_document(path)
        except RepositoryError as exc:
            self._raise_stage(path, "index_read", exc)
        if (
            indexed is not None
            and indexed.raw_sha256 == snapshot.raw_sha256
            and indexed.processing_fingerprint == self._fingerprint
        ):
            return PathOutcome.SKIPPED
        self._record_observation(path, snapshot.raw_bytes, snapshot.raw_sha256, indexed)

        try:
            parsed = parse_markdown(path, snapshot.raw_bytes, self.text_config)
        except (TextError, ValueError) as exc:
            self._raise_stage(path, "parse", exc)

        metadata: dict[str, JSONValue] = dict(parsed.frontmatter)
        if self.metadata_hook is not None:
            try:
                returned = self.metadata_hook(DocumentContext(path, parsed.body), metadata)
                if returned is not None:
                    raise TypeError("metadata hook must mutate metadata and return None")
                metadata = json_object_copy(metadata, max_depth=self.text_config.max_depth)
            except Exception as exc:
                self._raise_stage(path, "metadata_hook", exc)

        batches: list[SubDocumentBatch] = []
        if self.extractors:
            try:
                cached = [
                    self.repository.has_sub_document_version(
                        snapshot.raw_sha256, extractor.definition
                    )
                    for extractor in self.extractors
                ]
                ast = (
                    parse_markdown_ast(parsed.body, self.text_config)
                    if not all(cached)
                    else None
                )
                for extractor, hit in zip(self.extractors, cached, strict=True):
                    if hit:
                        batches.append(SubDocumentBatch(extractor.definition, None))
                    else:
                        assert ast is not None
                        batches.append(extractor.extract(ast))
            except Exception as exc:
                self._raise_stage(path, "sub_document", exc)

        try:
            chunks = chunk_markdown(
                path,
                parsed.body,
                self.tokenizer,
                self.chunk_options,
            )
        except Exception as exc:
            self._raise_stage(path, "chunk", exc)

        vectors: list[tuple[float, ...]] | None = None
        if self.embedder is not None and chunks:
            try:
                vectors = self.embedder.embed([chunk.text for chunk in chunks])
            except Exception as exc:
                self._raise_stage(path, "embed", exc)

        try:
            latest = self.filesystem.read_file(path, self.text_config.max_file_bytes)
            if latest.raw_sha256 != snapshot.raw_sha256:
                raise ConcurrentModification("source changed during indexing")
        except (FileUnavailable, UnsafePath, ConcurrentModification) as exc:
            self._raise_stage(path, "stability_check", exc)

        body_sha256 = hashlib.sha256(parsed.body.encode("utf-8")).hexdigest()
        document = IndexedDocument(
            path=path,
            raw_sha256=snapshot.raw_sha256,
            body=parsed.body,
            body_sha256=body_sha256,
            effective_metadata=metadata,
            processing_fingerprint=self._fingerprint,
            embedding_model=None if self.embedder is None else self.embedder.model_name,
            embedding_version=None if self.embedder is None else self.embedder.version,
        )
        try:
            self.repository.replace_document(
                document, chunks, vectors, sub_documents=batches
            )
        except (RepositoryError, ValueError) as exc:
            self._raise_stage(path, "index_write", exc)
        return PathOutcome.PROCESSED

    def _record_observation(
        self,
        path: str,
        raw_bytes: bytes,
        raw_sha256: str,
        indexed: IndexedDocument | None,
    ) -> None:
        if self.history_store is None:
            return
        snapshot_sha256: str | None = None
        status: Literal["ok", "error"] = "ok"
        reason = None
        error_code = None
        try:
            snapshot_sha256 = self.history_store.put_snapshot(raw_bytes)
        except (HistoryError, OSError):
            status = "error"
            reason = "snapshot persistence failed"
            error_code = "snapshot_failed"
            _LOG.warning("history snapshot persistence failed for %s", path)
        event = HistoryEvent(
            ts=datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),
            source="ingest",
            op="observed_write",
            path=path,
            principal="ingest",
            before_sha256=None if indexed is None else indexed.raw_sha256,
            after_sha256=raw_sha256,
            status=status,
            snapshot_sha256=snapshot_sha256,
            reason=reason,
            error_code=error_code,
        )
        try:
            self.history_store.record_event(event)
        except (HistoryError, OSError):
            _LOG.warning("history event append failed for %s", path)

    def record_observed_delete(self, path: str, before_sha256: str) -> None:
        if self.history_store is None:
            return
        event = HistoryEvent(
            ts=datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),
            source="ingest",
            op="observed_delete",
            path=path,
            principal="ingest",
            before_sha256=before_sha256,
            after_sha256=None,
            status="ok",
        )
        try:
            self.history_store.record_event(event)
        except (HistoryError, OSError):
            _LOG.warning("history deletion event append failed for %s", path)

    def process_path(self, relative_path: str) -> PathOutcome:
        path = canonical_relative_path(relative_path)
        for attempt in range(self.config.file_attempts):
            try:
                return self._process_once(path)
            except IngestError as exc:
                if not exc.retryable or attempt + 1 == self.config.file_attempts:
                    raise
                delay = min(
                    self.config.backoff_base * (2**attempt),
                    self.config.backoff_cap,
                )
                if delay:
                    time.sleep(delay)
        raise AssertionError("file attempt loop must return or raise")

    def run_once(self, on_progress: ProgressCallback | None = None) -> IngestReport:
        inventory = self.filesystem.list_markdown()
        failures = [
            IngestFailure(
                failure.path or None,
                "discovery",
                failure.error_code,
            )
            for failure in inventory.failures
        ]
        removed_records: tuple[tuple[str, str], ...] = ()
        if inventory.complete:
            try:
                removed_records = self.repository.remove_missing_documents_with_hashes(
                    set(inventory.paths),
                    inventory_complete=True,
                )
            except RepositoryError as exc:
                failures.append(IngestFailure(None, "prune", self._error_code(exc)))
        for path, before_sha256 in removed_records:
            self.record_observed_delete(path, before_sha256)
        removed = len(removed_records)

        processed = 0
        skipped = 0
        total = len(inventory.paths)
        for position, path in enumerate(inventory.paths, start=1):
            try:
                outcome = self.process_path(path)
            except IngestError as exc:
                failures.append(exc.failure)
                if on_progress is not None:
                    on_progress(position, total, path, exc.failure)
                continue
            if outcome is PathOutcome.PROCESSED:
                processed += 1
            else:
                skipped += 1
            if on_progress is not None:
                on_progress(position, total, path, outcome)

        return IngestReport(
            discovered=total,
            processed=processed,
            skipped=skipped,
            removed=removed,
            failures=tuple(failures),
            inventory_complete=inventory.complete,
        )

    def upgrade_legacy_index(self) -> None:
        try:
            targets: tuple[LegacyBackfillTarget, ...] = self.repository.legacy_backfill_targets()
        except RepositoryError as exc:
            self._raise_stage(None, "legacy_targets", exc)

        backfills: list[LegacyDocumentBackfill] = []
        for target in targets:
            try:
                snapshot = self.filesystem.read_file(target.path, self.text_config.max_file_bytes)
                if snapshot.raw_sha256 != target.expected_raw_sha256:
                    raise ConcurrentModification("legacy source hash changed")
                parsed = parse_markdown(target.path, snapshot.raw_bytes, self.text_config)
                latest = self.filesystem.read_file(target.path, self.text_config.max_file_bytes)
                if latest.raw_sha256 != target.expected_raw_sha256:
                    raise ConcurrentModification("legacy source changed during migration")
                backfills.append(
                    LegacyDocumentBackfill(
                        target.path,
                        target.expected_raw_sha256,
                        parsed.body,
                        hashlib.sha256(parsed.body.encode("utf-8")).hexdigest(),
                        target.chunk_sha256s,
                    )
                )
            except Exception as exc:
                self._raise_stage(target.path, "legacy_backfill", exc)

        try:
            self.repository.migrate_legacy_schema(backfills)
        except (RepositoryError, ValueError) as exc:
            self._raise_stage(None, "legacy_migration", exc)


def _log_failure(failure: IngestFailure) -> None:
    _LOG.error("ingest failed at stage=%s code=%s", failure.stage, failure.error_code)


def _report_progress(
    callback: ProgressCallback | None,
    path: str,
    outcome: PathOutcome | IngestFailure,
) -> None:
    if callback is not None:
        callback(1, 1, path, outcome)
    if isinstance(outcome, IngestFailure):
        _log_failure(outcome)

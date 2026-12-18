from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import sqlite3
import stat
import struct
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from typing import Protocol, TypeVar

import sqlite_vec  # type: ignore[import-untyped]
from matlock_models import (
    CandidatePage,
    Chunk,
    IndexedDocument,
    JSONObject,
    LegacyBackfillTarget,
    LegacyDocumentBackfill,
    ScanItem,
    ScanStatus,
    SearchCandidate,
    SearchChannel,
    SearchRequest,
    SubDocumentBatch,
    SubDocumentDefinition,
    json_object_copy,
)

from . import sub_documents as sub_documents_module
from .config import DatabaseConfig
from .errors import (
    BusyError,
    RepositoryError,
    SchemaError,
    SchemaMigrationRequired,
    VaultBindingError,
    VectorUnavailable,
)
from .path_pattern import PathPattern, prefix_upper_bound
from .schema import (
    LEGACY_SCHEMA_VERSIONS,
    SCHEMA_VERSION,
    SUB_DOCUMENT_SCHEMA,
    create_schema,
    schema_version,
    validate_legacy_shape,
    validate_schema,
)

_FIELD_PART = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_VECTOR_DOCUMENT_BATCH_SIZE = 500
_T = TypeVar("_T")


class IndexReadSnapshot(Protocol):
    def get_document(self, path: str) -> IndexedDocument | None: ...

    def get_chunk(self, chunk_id: str) -> Chunk | None: ...

    def get_chunks_for_document(self, path: str) -> tuple[Chunk, ...]: ...

    def get_attributes(self, domain: str, sha256: str) -> JSONObject: ...

    def document_paths(self) -> tuple[str, ...]: ...

    def search_candidates(
        self,
        request: SearchRequest,
        channel: SearchChannel,
        cursor: str | None,
        page_size: int,
    ) -> CandidatePage: ...

    def distinct_metadata_candidates(
        self, field: str, cursor: str | None, page_size: int
    ) -> CandidatePage: ...


class IndexRepository(Protocol):
    def close(self) -> None: ...

    def validate(self) -> None: ...

    def get_vault_id(self) -> str | None: ...

    def bind_vault_id(
        self,
        vault_id: str,
        *,
        explicit_legacy_confirmation: bool = False,
        explicit_clone_confirmation: bool = False,
    ) -> None: ...

    def legacy_backfill_targets(self) -> tuple[LegacyBackfillTarget, ...]: ...

    def read_snapshot(self) -> AbstractContextManager[IndexReadSnapshot]: ...

    def replace_document(
        self,
        document: IndexedDocument,
        chunks: Sequence[Chunk],
        vectors: Sequence[Sequence[float]] | None = None,
        *,
        sub_documents: Sequence[SubDocumentBatch] = (),
    ) -> None: ...

    def configure_sub_documents(self, definitions: Sequence[SubDocumentDefinition]) -> None: ...

    def has_sub_document_version(
        self, doc_sha256: str, definition: SubDocumentDefinition
    ) -> bool: ...

    def cleanup_sub_documents(self, *, min_age_days: int, limit: int, dry_run: bool) -> int: ...

    def remove_document(self, path: str) -> bool: ...

    def remove_document_with_hash(self, path: str) -> tuple[str, str] | None: ...

    def remove_missing_documents(
        self, present_paths: set[str], *, inventory_complete: bool
    ) -> int: ...

    def remove_missing_documents_with_hashes(
        self, present_paths: set[str], *, inventory_complete: bool
    ) -> tuple[tuple[str, str], ...]: ...

    def get_attributes(self, domain: str, sha256: str) -> JSONObject: ...

    def set_attributes(
        self, domain: str, sha256: str, values: Mapping[str, object]
    ) -> None: ...

    def replace_attributes(
        self,
        domain: str,
        sha256: str,
        values: Mapping[str, object],
        *,
        namespaces: Sequence[str],
    ) -> None: ...

    def unscanned_content(
        self,
        domain: str,
        scan_fingerprint: str,
        limit: int,
        *,
        after_sha256: str | None = None,
    ) -> tuple[ScanItem, ...]: ...

    def reset_scan_results(
        self, selector: Mapping[str, object], dry_run: bool = False
    ) -> int: ...

    def migrate_legacy_schema(
        self, backfills: Sequence[LegacyDocumentBackfill]
    ) -> None: ...


class SQLiteIndexRepository:
    def __init__(self, config: DatabaseConfig, *, binding_only: bool = False) -> None:
        if not isinstance(binding_only, bool):
            raise TypeError("binding_only must be a bool")
        self.config = config
        self._closed = False
        self._migration_required = False
        self._binding_only = binding_only
        self._assert_safe_database_path()
        connection = self._connect(readonly=True)
        try:
            version = schema_version(connection)
            if version == SCHEMA_VERSION:
                metadata = validate_schema(connection)
                if not binding_only:
                    self._check_binding(metadata)
                self._check_embedding_compatibility(connection, metadata)
            elif version in LEGACY_SCHEMA_VERSIONS:
                validate_legacy_shape(connection, version)
                self._migration_required = True
            else:
                raise SchemaError(
                    f"Unsupported database schema version: {version or 'missing'}"
                )
        finally:
            connection.close()

    def close(self) -> None:
        self._closed = True

    def validate(self) -> None:
        self._ensure_operational()
        connection = self._connect(readonly=True)
        try:
            metadata = validate_schema(
                connection
            )
            self._check_binding(metadata)
            self._check_embedding_compatibility(connection, metadata)
            self._migration_required = False
        finally:
            connection.close()

    def get_vault_id(self) -> str | None:
        connection = self._connect(readonly=True)
        try:
            if "database_metadata" not in _table_names(connection):
                raise SchemaError("Index metadata table is missing")
            row = connection.execute(
                "SELECT value FROM database_metadata WHERE key='vault_id'"
            ).fetchone()
            return None if row is None else str(row[0])
        finally:
            connection.close()

    def legacy_backfill_targets(self) -> tuple[LegacyBackfillTarget, ...]:
        self._ensure_open()
        connection = self._connect(readonly=True)
        try:
            connection.execute("BEGIN")
            version = schema_version(connection)
            if version not in LEGACY_SCHEMA_VERSIONS:
                raise SchemaError("Database is not using a supported legacy schema")
            validate_legacy_shape(connection, version)
            if version != "1":
                return ()
            rows = connection.execute(
                "SELECT path,sha256 FROM source_documents ORDER BY path"
            ).fetchall()
            chunk_hashes: dict[str, list[str]] = {}
            for row in connection.execute(
                "SELECT source_path,ordinal,content FROM chunks ORDER BY source_path,ordinal"
            ):
                path = str(row["source_path"])
                chunk_hashes.setdefault(path, []).append(_text_sha256(str(row["content"])))
            return tuple(
                LegacyBackfillTarget(
                    str(row["path"]),
                    str(row["sha256"]),
                    tuple(chunk_hashes.get(str(row["path"]), ())),
                )
                for row in rows
            )
        except sqlite3.Error as exc:
            raise RepositoryError("Unable to read legacy migration targets") from exc
        finally:
            if connection.in_transaction:
                connection.rollback()
            connection.close()

    def bind_vault_id(
        self,
        vault_id: str,
        *,
        explicit_legacy_confirmation: bool = False,
        explicit_clone_confirmation: bool = False,
    ) -> None:
        if not isinstance(vault_id, str) or not vault_id.strip():
            raise ValueError("vault_id must be a non-empty string")
        if not isinstance(explicit_legacy_confirmation, bool) or not isinstance(
            explicit_clone_confirmation, bool
        ):
            raise TypeError("vault binding confirmations must be bools")
        self._ensure_open()

        def bind(connection: sqlite3.Connection) -> None:
            version = schema_version(connection)
            if version != SCHEMA_VERSION:
                raise SchemaMigrationRequired("Migrate the index before binding its vault_id")
            row = connection.execute(
                "SELECT value FROM database_metadata WHERE key='vault_id'"
            ).fetchone()
            current = None if row is None else str(row[0])
            if current is None and not explicit_legacy_confirmation:
                raise VaultBindingError(
                    "Binding a legacy index requires explicit confirmation"
                )
            if current is not None and current != vault_id:
                if not explicit_clone_confirmation:
                    raise VaultBindingError(
                        "Rebinding a cloned vault requires explicit confirmation"
                    )
                connection.execute(
                    "UPDATE database_metadata SET value=? WHERE key='vault_id'",
                    (vault_id,),
                )
            if current is None:
                connection.execute(
                    "INSERT INTO database_metadata(key,value) VALUES('vault_id',?)",
                    (vault_id,),
                )

        self._write(bind, allow_unbound=True)
        self._binding_only = False
        self.validate()

    @contextmanager
    def read_snapshot(self) -> Iterator[SQLiteReadSnapshot]:
        self._ensure_operational()
        connection = self._connect(readonly=True)
        snapshot: SQLiteReadSnapshot | None = None
        try:
            connection.execute("BEGIN")
            metadata = validate_schema(connection)
            self._check_binding(metadata)
            self._check_embedding_compatibility(connection, metadata)
            snapshot = SQLiteReadSnapshot(connection, self.config)
            yield snapshot
        except sqlite3.Error as exc:
            raise RepositoryError("Unable to read a consistent index snapshot") from exc
        finally:
            if snapshot is not None:
                snapshot._clear_vector_candidates()
            if connection.in_transaction:
                connection.rollback()
            connection.close()

    def replace_document(
        self,
        document: IndexedDocument,
        chunks: Sequence[Chunk],
        vectors: Sequence[Sequence[float]] | None = None,
        *,
        sub_documents: Sequence[SubDocumentBatch] = (),
    ) -> None:
        self._ensure_operational()
        if not isinstance(document, IndexedDocument):
            raise TypeError("document must be an IndexedDocument")
        chunks = tuple(chunks)
        vectors = tuple(vectors or ())
        batches = tuple(sub_documents)
        if any(not isinstance(batch, SubDocumentBatch) for batch in batches):
            raise TypeError("sub_documents must contain SubDocumentBatch values")
        if any(not isinstance(chunk, Chunk) for chunk in chunks):
            raise TypeError("chunks must contain Chunk records")
        if any(chunk.source_path != document.path for chunk in chunks):
            raise ValueError("all chunks must belong to the document path")
        if tuple(chunk.ordinal for chunk in chunks) != tuple(range(len(chunks))):
            raise ValueError("chunk ordinals must be contiguous and start at zero")
        if len({chunk.chunk_id for chunk in chunks}) != len(chunks):
            raise ValueError("chunk IDs must be unique")
        if self.config.vector_dimensions is None:
            if vectors:
                raise VectorUnavailable("Vector storage is not configured")
        else:
            if len(vectors) != len(chunks):
                raise ValueError("each indexed chunk requires exactly one vector")
            if document.embedding_model is None or document.embedding_version is None:
                raise ValueError("vectorized documents require embedding model and version")
            for vector in vectors:
                self._validate_vector(vector, self.config.vector_dimensions)
        if vectors and len(vectors) != len(chunks):
            raise ValueError("vector and chunk counts must match")

        metadata_json = _encode_json(document.effective_metadata)
        timestamp = _now()

        def replace(connection: sqlite3.Connection) -> None:
            self._bind_embedding_identity(connection, document)
            old_rows = connection.execute(
                "SELECT id FROM chunks WHERE source_path=?", (document.path,)
            ).fetchall()
            old_ids = [int(row[0]) for row in old_rows]
            if old_ids:
                marks = ",".join("?" for _ in old_ids)
                connection.execute(
                    f"DELETE FROM chunks_fts WHERE rowid IN ({marks})", old_ids
                )
                if "vec_chunks" in _table_names(connection):
                    connection.execute(
                        f"DELETE FROM vec_chunks WHERE rowid IN ({marks})", old_ids
                    )
            connection.execute(
                """
                INSERT INTO source_documents(
                    path,sha256,processing_fingerprint,metadata_json,
                    embedding_model,embedding_version,ingested_at,body,body_sha256
                ) VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET
                    sha256=excluded.sha256,
                    processing_fingerprint=excluded.processing_fingerprint,
                    metadata_json=excluded.metadata_json,
                    embedding_model=excluded.embedding_model,
                    embedding_version=excluded.embedding_version,
                    ingested_at=excluded.ingested_at,
                    body=excluded.body,
                    body_sha256=excluded.body_sha256
                """,
                (
                    document.path,
                    document.raw_sha256,
                    document.processing_fingerprint,
                    metadata_json,
                    document.embedding_model,
                    document.embedding_version,
                    timestamp,
                    document.body,
                    document.body_sha256,
                ),
            )
            connection.execute("DELETE FROM chunks WHERE source_path=?", (document.path,))
            for position, chunk in enumerate(chunks):
                cursor = connection.execute(
                    """
                    INSERT INTO chunks(chunk_id,source_path,ordinal,content,content_sha256)
                    VALUES(?,?,?,?,?)
                    """,
                    (
                        chunk.chunk_id,
                        document.path,
                        chunk.ordinal,
                        chunk.text,
                        chunk.content_sha256,
                    ),
                )
                rowid = cursor.lastrowid
                if rowid is None:
                    raise RepositoryError("SQLite did not return a chunk row id")
                connection.execute(
                    "INSERT INTO chunks_fts(rowid,chunk_id,content) VALUES(?,?,?)",
                    (rowid, chunk.chunk_id, chunk.text),
                )
                if vectors:
                    connection.execute(
                        "INSERT INTO vec_chunks(rowid,embedding) VALUES(?,?)",
                        (rowid, sqlite_vec.serialize_float32(vectors[position])),
                    )
            self._resolve_ingest_errors(connection, document.path, document.raw_sha256, timestamp)
            sub_documents_module.merge(
                connection, document.path, document.raw_sha256, batches, timestamp
            )

        self._write(replace)

    def configure_sub_documents(self, definitions: Sequence[SubDocumentDefinition]) -> None:
        definitions = tuple(definitions)
        if any(not isinstance(item, SubDocumentDefinition) for item in definitions):
            raise TypeError("definitions must contain SubDocumentDefinition values")
        self._write(lambda connection: sub_documents_module.configure(connection, definitions))

    def has_sub_document_version(
        self, doc_sha256: str, definition: SubDocumentDefinition
    ) -> bool:
        self._ensure_operational()
        connection = self._connect(readonly=True)
        try:
            return sub_documents_module.version_exists(connection, doc_sha256, definition)
        finally:
            connection.close()

    def cleanup_sub_documents(self, *, min_age_days: int, limit: int, dry_run: bool) -> int:
        self._ensure_operational()
        if not isinstance(dry_run, bool):
            raise TypeError("dry_run must be a bool")
        if not dry_run:
            return self._write(
                lambda connection: sub_documents_module.cleanup(
                    connection, min_age_days=min_age_days, limit=limit, dry_run=False
                )
            )
        connection = self._connect(readonly=True)
        try:
            connection.execute("BEGIN")
            metadata = validate_schema(connection)
            self._check_binding(metadata)
            self._check_embedding_compatibility(connection, metadata)
            return sub_documents_module.cleanup(
                connection, min_age_days=min_age_days, limit=limit, dry_run=True
            )
        finally:
            if connection.in_transaction:
                connection.rollback()
            connection.close()

    def remove_document(self, path: str) -> bool:
        return self.remove_document_with_hash(path) is not None

    def remove_document_with_hash(self, path: str) -> tuple[str, str] | None:
        self._ensure_operational()
        from matlock_models import canonical_relative_path

        canonical_relative_path(path)

        def remove(connection: sqlite3.Connection) -> tuple[str, str] | None:
            document = connection.execute(
                "SELECT sha256 FROM source_documents WHERE path=?", (path,)
            ).fetchone()
            rows = connection.execute(
                "SELECT id FROM chunks WHERE source_path=?", (path,)
            ).fetchall()
            rowids = [int(row[0]) for row in rows]
            if rowids:
                marks = ",".join("?" for _ in rowids)
                connection.execute(
                    f"DELETE FROM chunks_fts WHERE rowid IN ({marks})", rowids
                )
                if "vec_chunks" in _table_names(connection):
                    connection.execute(
                        f"DELETE FROM vec_chunks WHERE rowid IN ({marks})", rowids
                    )
            deleted = connection.execute(
                "DELETE FROM source_documents WHERE path=?", (path,)
            ).rowcount
            connection.execute(
                """
                UPDATE ingestion_errors SET status='superseded',last_attempt_at=?
                WHERE source_path=? AND status='unresolved'
                """,
                (_now(), path),
            )
            if document is None or int(deleted or 0) == 0:
                return None
            return path, str(document[0])

        return self._write(remove)

    def remove_missing_documents(
        self, present_paths: set[str], *, inventory_complete: bool
    ) -> int:
        return len(
            self.remove_missing_documents_with_hashes(
                present_paths,
                inventory_complete=inventory_complete,
            )
        )

    def remove_missing_documents_with_hashes(
        self, present_paths: set[str], *, inventory_complete: bool
    ) -> tuple[tuple[str, str], ...]:
        self._ensure_operational()
        if inventory_complete is not True:
            raise ValueError("refusing to prune from an incomplete filesystem inventory")
        from matlock_models import canonical_relative_path

        for path in present_paths:
            canonical_relative_path(path)

        def remove_missing(connection: sqlite3.Connection) -> tuple[tuple[str, str], ...]:
            rows = connection.execute(
                "SELECT path,sha256 FROM source_documents"
            ).fetchall()
            missing = sorted(
                ((str(row[0]), str(row[1])) for row in rows if row[0] not in present_paths),
                key=lambda item: item[0],
            )
            for path, _ in missing:
                chunk_rows = connection.execute(
                    "SELECT id FROM chunks WHERE source_path=?", (path,)
                ).fetchall()
                rowids = [int(row[0]) for row in chunk_rows]
                if rowids:
                    marks = ",".join("?" for _ in rowids)
                    connection.execute(
                        f"DELETE FROM chunks_fts WHERE rowid IN ({marks})", rowids
                    )
                    if "vec_chunks" in _table_names(connection):
                        connection.execute(
                            f"DELETE FROM vec_chunks WHERE rowid IN ({marks})", rowids
                        )
                connection.execute("DELETE FROM source_documents WHERE path=?", (path,))
            return tuple(missing)

        return self._write(remove_missing)

    def get_attributes(self, domain: str, sha256: str) -> JSONObject:
        self._ensure_operational()
        _validate_attribute_key(domain, sha256)
        connection = self._connect(readonly=True)
        try:
            self._validate_current(connection)
            row = connection.execute(
                "SELECT attributes_json FROM content_attributes WHERE domain=? AND sha256=?",
                (domain, sha256),
            ).fetchone()
            return {} if row is None else _decode_json_object(str(row[0]))
        finally:
            connection.close()

    def set_attributes(
        self, domain: str, sha256: str, values: Mapping[str, object]
    ) -> None:
        self._ensure_operational()
        _validate_attribute_key(domain, sha256)
        normalized = json_object_copy(values)
        timestamp = _now()

        def set_value(connection: sqlite3.Connection) -> None:
            row = connection.execute(
                "SELECT attributes_json FROM content_attributes WHERE domain=? AND sha256=?",
                (domain, sha256),
            ).fetchone()
            current = {} if row is None else _decode_json_object(str(row[0]))
            current.update(normalized)
            connection.execute(
                """
                INSERT INTO content_attributes(domain,sha256,attributes_json,updated_at)
                VALUES(?,?,?,?)
                ON CONFLICT(domain,sha256) DO UPDATE SET
                    attributes_json=excluded.attributes_json,
                    updated_at=excluded.updated_at
                """,
                (domain, sha256, _encode_json(current), timestamp),
            )

        self._write(set_value)

    def replace_attributes(
        self,
        domain: str,
        sha256: str,
        values: Mapping[str, object],
        *,
        namespaces: Sequence[str],
    ) -> None:
        self._ensure_operational()
        _validate_attribute_key(domain, sha256)
        normalized = json_object_copy(values)
        replaced_namespaces = tuple(namespaces)
        if (
            not replaced_namespaces
            or any(
                not isinstance(namespace, str)
                or _FIELD_PART.fullmatch(namespace) is None
                for namespace in replaced_namespaces
            )
        ):
            raise ValueError("namespaces must be unique simple identifiers")
        if len(set(replaced_namespaces)) != len(replaced_namespaces):
            raise ValueError("namespaces must be unique simple identifiers")
        if not set(normalized).issubset(replaced_namespaces):
            raise ValueError("values may only write namespaces being replaced")
        timestamp = _now()

        def replace(connection: sqlite3.Connection) -> None:
            row = connection.execute(
                "SELECT attributes_json FROM content_attributes WHERE domain=? AND sha256=?",
                (domain, sha256),
            ).fetchone()
            current = {} if row is None else _decode_json_object(str(row[0]))
            for namespace in replaced_namespaces:
                current.pop(namespace, None)
            current.update(normalized)
            if not current:
                connection.execute(
                    "DELETE FROM content_attributes WHERE domain=? AND sha256=?",
                    (domain, sha256),
                )
                return
            connection.execute(
                """
                INSERT INTO content_attributes(domain,sha256,attributes_json,updated_at)
                VALUES(?,?,?,?)
                ON CONFLICT(domain,sha256) DO UPDATE SET
                    attributes_json=excluded.attributes_json,
                    updated_at=excluded.updated_at
                """,
                (domain, sha256, _encode_json(current), timestamp),
            )

        self._write(replace)

    def unscanned_content(
        self,
        domain: str,
        scan_fingerprint: str,
        limit: int,
        *,
        after_sha256: str | None = None,
    ) -> tuple[ScanItem, ...]:
        self._ensure_operational()
        _validate_domain(domain)
        _validate_sha256(scan_fingerprint)
        if after_sha256 is not None:
            _validate_sha256(after_sha256)
        _positive_limit(limit)
        connection = self._connect(readonly=True)
        try:
            self._validate_current(connection)
            if domain == "document":
                query = (
                    "SELECT DISTINCT d.body_sha256 AS sha256,d.body AS content "
                    "FROM source_documents d"
                )
                column = "d.body_sha256"
            else:
                query = (
                    "SELECT DISTINCT c.content_sha256 AS sha256,c.content AS content "
                    "FROM chunks c"
                )
                column = "c.content_sha256"
            params: tuple[str, ...] = ()
            if after_sha256 is not None:
                query += f" WHERE {column}>?"
                params = (after_sha256,)
            rows = connection.execute(query + f" ORDER BY {column}", params)
            result: list[ScanItem] = []
            for row in rows:
                digest = str(row["sha256"])
                content = str(row["content"])
                if _text_sha256(content) != digest:
                    raise SchemaError("Indexed scan content does not match its stored hash")
                attributes = self._get_attributes(connection, domain, digest)
                scan = attributes.get("secret_scan")
                if isinstance(scan, dict) and scan.get("fingerprint") == scan_fingerprint:
                    continue
                result.append(
                    ScanItem(
                        "document" if domain == "document" else "chunk",
                        digest,
                        content,
                    )
                )
                if len(result) >= limit:
                    break
            return tuple(result)
        finally:
            connection.close()

    def reset_scan_results(
        self, selector: Mapping[str, object], dry_run: bool = False
    ) -> int:
        self._ensure_operational()
        normalized = json_object_copy(selector)
        allowed = {"domain", "sha256", "fingerprint", "namespace", "status", "risk"}
        if not normalized or set(normalized) - allowed:
            raise ValueError("scan reset selector has unsupported or missing fields")
        domain = normalized.get("domain")
        digest = normalized.get("sha256")
        fingerprint = normalized.get("fingerprint")
        namespace = normalized.get("namespace", "secret_scan")
        status = normalized.get("status")
        risk = normalized.get("risk")
        if domain is not None:
            _validate_domain(str(domain))
        if digest is not None:
            _validate_sha256(str(digest))
        if fingerprint is not None:
            _validate_sha256(str(fingerprint))
        if not isinstance(namespace, str) or _FIELD_PART.fullmatch(namespace) is None:
            raise ValueError("namespace must be a simple identifier")
        if status is not None and (
            not isinstance(status, str) or status not in {item.value for item in ScanStatus}
        ):
            raise ValueError("status is not a supported scan status")
        if "risk" in normalized and (
            isinstance(risk, bool) or not isinstance(risk, int) or risk < 0
        ):
            raise ValueError("risk must be a non-negative integer")
        if not isinstance(dry_run, bool):
            raise ValueError("dry_run must be a bool")

        def reset(connection: sqlite3.Connection) -> int:
            clauses: list[str] = []
            params: list[str] = []
            if domain is not None:
                clauses.append("domain=?")
                params.append(str(domain))
            if digest is not None:
                clauses.append("sha256=?")
                params.append(str(digest))
            rows = connection.execute(
                "SELECT domain,sha256,attributes_json FROM content_attributes"
                + (" WHERE " + " AND ".join(clauses) if clauses else ""),
                params,
            ).fetchall()
            matching: list[tuple[str, str, JSONObject]] = []
            for row in rows:
                attributes = _decode_json_object(str(row["attributes_json"]))
                scan = attributes.get(namespace)
                if not isinstance(scan, dict):
                    continue
                if fingerprint is not None and scan.get("fingerprint") != fingerprint:
                    continue
                if status is not None and scan.get("status") != status:
                    continue
                if "risk" in normalized and scan.get("risk") != risk:
                    continue
                matching.append((str(row["domain"]), str(row["sha256"]), attributes))
            if not dry_run:
                for item_domain, item_hash, attributes in matching:
                    del attributes[namespace]
                    if attributes:
                        connection.execute(
                            """
                            UPDATE content_attributes SET attributes_json=?,updated_at=?
                            WHERE domain=? AND sha256=?
                            """,
                            (_encode_json(attributes), _now(), item_domain, item_hash),
                        )
                    else:
                        connection.execute(
                            "DELETE FROM content_attributes WHERE domain=? AND sha256=?",
                            (item_domain, item_hash),
                        )
            return len(matching)

        if dry_run:
            connection = self._connect(readonly=True)
            try:
                self._validate_current(connection)
                return reset(connection)
            finally:
                connection.close()
        return self._write(reset)

    def migrate_legacy_schema(
        self, backfills: Sequence[LegacyDocumentBackfill]
    ) -> None:
        self._ensure_open()
        backfills = tuple(backfills)
        if any(not isinstance(item, LegacyDocumentBackfill) for item in backfills):
            raise TypeError("backfills must contain LegacyDocumentBackfill records")

        def migrate(connection: sqlite3.Connection) -> None:
            version = schema_version(connection)
            if version not in LEGACY_SCHEMA_VERSIONS:
                raise SchemaError("Database is not using a supported legacy schema")
            validate_legacy_shape(connection, version)
            metadata = {
                str(row["key"]): str(row["value"])
                for row in connection.execute("SELECT key,value FROM database_metadata")
            }
            if version == "3" and not self._binding_only:
                self._check_binding(metadata)
            self._check_embedding_compatibility(connection, metadata)
            if version == "1":
                self._migrate_schema_one(connection, backfills)
            elif backfills:
                raise ValueError("schema 2 and 3 migrations do not accept backfill records")
            reserved = (
                "sub_document_parsers",
                "sub_document_contracts",
                "sub_document_versions",
                "sub_document_references",
            )
            placeholders = ",".join("?" for _ in reserved)
            if connection.execute(
                f"SELECT 1 FROM sqlite_master WHERE name IN ({placeholders}) LIMIT 1",
                reserved,
            ).fetchone():
                raise SchemaError("legacy index contains conflicting sub-document objects")
            for statement in SUB_DOCUMENT_SCHEMA:
                connection.execute(statement)
            connection.execute(
                "UPDATE database_metadata SET value=? WHERE key='schema_version'",
                (SCHEMA_VERSION,),
            )
            connection.execute("PRAGMA user_version=4")
            validate_schema(connection)

        self._write(migrate, allow_legacy=True)
        self._migration_required = False

    def _migrate_schema_one(
        self,
        connection: sqlite3.Connection,
        backfills: Sequence[LegacyDocumentBackfill],
    ) -> None:
        expected = {
            str(row["path"]): str(row["sha256"])
            for row in connection.execute("SELECT path,sha256 FROM source_documents")
        }
        by_path: dict[str, LegacyDocumentBackfill] = {}
        for item in backfills:
            if item.path in by_path:
                raise ValueError("legacy backfill paths must be unique")
            by_path[item.path] = item
        if set(by_path) != set(expected):
            raise ValueError("legacy backfills must cover every indexed source exactly once")

        rows_by_path: dict[str, list[sqlite3.Row]] = {}
        for row in connection.execute(
            "SELECT id,source_path,ordinal,content FROM chunks ORDER BY source_path,ordinal"
        ):
            rows_by_path.setdefault(str(row["source_path"]), []).append(row)
        for path, indexed_hash in expected.items():
            item = by_path[path]
            if item.expected_raw_sha256 != indexed_hash:
                raise ValueError(f"legacy source hash mismatch for {path}")
            chunk_rows = rows_by_path.get(path, [])
            if len(item.chunk_sha256s) != len(chunk_rows):
                raise ValueError(f"legacy chunk backfill count mismatch for {path}")
            for ordinal, (row, digest) in enumerate(
                zip(chunk_rows, item.chunk_sha256s, strict=True)
            ):
                if int(row["ordinal"]) != ordinal or _text_sha256(str(row["content"])) != digest:
                    raise ValueError(f"legacy chunk backfill hash mismatch for {path}")

        connection.execute("ALTER TABLE source_documents ADD COLUMN body TEXT")
        connection.execute("ALTER TABLE source_documents ADD COLUMN body_sha256 TEXT")
        connection.execute("ALTER TABLE chunks ADD COLUMN content_sha256 TEXT")
        connection.execute(
            """
            CREATE TABLE content_attributes (
                domain TEXT NOT NULL CHECK(domain IN ('document','chunk')),
                sha256 TEXT NOT NULL
                    CHECK(length(sha256)=64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
                attributes_json TEXT NOT NULL
                    CHECK(json_valid(attributes_json) AND json_type(attributes_json)='object'),
                updated_at TEXT NOT NULL,
                PRIMARY KEY(domain,sha256)
            )
            """
        )
        connection.execute(
            "CREATE INDEX source_documents_body_sha256_idx ON source_documents(body_sha256)"
        )
        connection.execute(
            "CREATE INDEX chunks_content_sha256_idx ON chunks(content_sha256)"
        )
        for path, item in by_path.items():
            connection.execute(
                "UPDATE source_documents SET body=?,body_sha256=? WHERE path=?",
                (item.body, item.body_sha256, path),
            )
            for row, digest in zip(rows_by_path.get(path, []), item.chunk_sha256s, strict=True):
                connection.execute(
                    "UPDATE chunks SET content_sha256=? WHERE id=?",
                    (digest, int(row["id"])),
                )
        if "ingestion_errors" not in _table_names(connection):
            connection.execute(
                """
                CREATE TABLE ingestion_errors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_path TEXT NOT NULL,
                    source_hash TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    error_code TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL DEFAULT 1,
                    first_seen_at TEXT NOT NULL,
                    last_attempt_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'unresolved'
                        CHECK(status IN ('unresolved','resolved','superseded')),
                    UNIQUE(source_path,source_hash,stage)
                )
                """
            )
            connection.execute(
                "CREATE INDEX ingestion_errors_status_idx ON ingestion_errors(status)"
            )

    def _connect(self, *, readonly: bool) -> sqlite3.Connection:
        self._ensure_open()
        if readonly:
            uri = self.config.path.as_uri() + "?mode=ro"
            connection = sqlite3.connect(
                uri,
                uri=True,
                timeout=self.config.busy_timeout_ms / 1000,
                isolation_level=None,
            )
        else:
            connection = sqlite3.connect(
                self.config.path,
                timeout=self.config.busy_timeout_ms / 1000,
                isolation_level=None,
            )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout={self.config.busy_timeout_ms}")
            connection.execute("PRAGMA foreign_keys=ON")
            if readonly:
                connection.execute("PRAGMA query_only=ON")
            _load_vector_extension(connection)
            return connection
        except Exception:
            connection.close()
            raise

    def _write(
        self,
        operation: Callable[[sqlite3.Connection], _T],
        *,
        allow_legacy: bool = False,
        allow_unbound: bool = False,
    ) -> _T:
        self._ensure_open()
        if self._migration_required and not allow_legacy:
            raise SchemaMigrationRequired("Migrate the legacy index before modifying it")
        last_error: sqlite3.Error | None = None
        for attempt in range(self.config.busy_retry_attempts):
            connection = self._connect(readonly=False)
            try:
                connection.execute("BEGIN IMMEDIATE")
                if not allow_legacy:
                    metadata = validate_schema(connection)
                    self._check_embedding_compatibility(connection, metadata)
                    if not self._binding_only and not allow_unbound:
                        self._check_binding(metadata)
                    connection.execute(
                        "INSERT OR IGNORE INTO database_metadata(key,value) VALUES('index_mode',?)",
                        (
                            "fts_only"
                            if self.config.vector_dimensions is None
                            else "neural",
                        ),
                    )
                result = operation(connection)
                connection.commit()
                return result
            except sqlite3.Error as exc:
                if connection.in_transaction:
                    connection.rollback()
                if _is_busy(exc):
                    last_error = exc
                    if attempt + 1 < self.config.busy_retry_attempts:
                        time.sleep(min(self.config.busy_timeout_ms / 1000, 0.05))
                        continue
                    raise BusyError("SQLite remained busy after configured retries") from exc
                raise RepositoryError("SQLite write operation failed") from exc
            except Exception:
                if connection.in_transaction:
                    connection.rollback()
                raise
            finally:
                connection.close()
        raise BusyError("SQLite remained busy after configured retries") from last_error

    def _ensure_open(self) -> None:
        if self._closed:
            raise RepositoryError("Repository is closed")

    def _ensure_operational(self) -> None:
        self._ensure_open()
        if self._binding_only:
            raise VaultBindingError("Bind the vault_id before using this repository")
        if self._migration_required:
            raise SchemaMigrationRequired("Migrate the legacy index before using it")

    def _validate_current(self, connection: sqlite3.Connection) -> dict[str, str]:
        self._ensure_operational()
        metadata = validate_schema(connection)
        self._check_binding(metadata)
        self._check_embedding_compatibility(connection, metadata)
        return metadata

    def _check_binding(self, metadata: Mapping[str, str]) -> None:
        if metadata.get("vault_id") != self.config.vault_id:
            raise VaultBindingError("Index vault_id is missing or does not match configuration")

    def _check_embedding_space(self, metadata: Mapping[str, str]) -> None:
        if (
            self.config.embedding_space is not None
            and metadata.get("embedding_space") != self.config.embedding_space
        ):
            raise VectorUnavailable(
                "Index embedding space is incompatible; select or initialize a separate index"
            )

    def _check_embedding_compatibility(
        self, connection: sqlite3.Connection, metadata: Mapping[str, str]
    ) -> None:
        expected_mode = "fts_only" if self.config.vector_dimensions is None else "neural"
        tables = _table_names(connection)
        has_vectors = "vec_chunks" in tables
        has_dimension = "vector_dimensions" in metadata
        has_identity = any(
            key in metadata
            for key in ("embedding_identity", "embedding_model", "embedding_version")
        )
        neural_evidence = has_vectors or has_dimension or has_identity
        inferred_mode = "neural" if neural_evidence else "fts_only"
        stored_mode = metadata.get("index_mode")
        if stored_mode not in (None, "fts_only", "neural"):
            raise SchemaError("Index search mode metadata is invalid")
        if stored_mode is not None and stored_mode != inferred_mode:
            raise SchemaError("Index search mode metadata does not match its vector storage")
        actual_mode = inferred_mode if stored_mode is None else stored_mode
        if actual_mode != expected_mode:
            raise VectorUnavailable(
                f"Index is configured for {actual_mode} search; select or initialize a "
                f"separate {expected_mode} index before writing"
            )
        if expected_mode == "neural":
            if not has_vectors or metadata.get("vector_dimensions") != str(
                self.config.vector_dimensions
            ):
                raise VectorUnavailable(
                    "Index vector dimensions are incompatible; select or initialize a "
                    "separate neural index"
                )
            self._check_embedding_space(metadata)
            self._check_legacy_embedding_identity(connection, metadata)

    def _check_legacy_embedding_identity(
        self, connection: sqlite3.Connection, metadata: Mapping[str, str]
    ) -> None:
        expected_identity = self.config.embedding_identity
        expected_model = self.config.embedding_model
        expected_version = self.config.embedding_version
        if expected_identity is not None and metadata.get("embedding_identity") not in (
            None,
            expected_identity,
        ):
            raise VectorUnavailable(
                "Index embedding identity is incompatible; select or initialize a separate "
                "neural index"
            )
        stored_model = metadata.get("embedding_model")
        stored_version = metadata.get("embedding_version")
        if (stored_model is None) != (stored_version is None):
            raise SchemaError("Index embedding identity metadata is incomplete")
        if metadata.get("embedding_identity") is not None and stored_model is None:
            raise SchemaError("Index embedding identity metadata is incomplete")
        if (
            expected_model is not None
            and stored_model is not None
            and (stored_model, stored_version) != (expected_model, expected_version)
        ):
            raise VectorUnavailable(
                "Index embedding model identity is incompatible; select or initialize a "
                "separate neural index"
            )
        if metadata.get("embedding_identity") is None:
            rows = connection.execute(
                "SELECT DISTINCT embedding_model,embedding_version FROM source_documents"
            ).fetchall()
            identities = {(row[0], row[1]) for row in rows}
            if identities and (
                len(identities) != 1
                or None in next(iter(identities))
                or (
                    stored_model is not None
                    and next(iter(identities)) != (stored_model, stored_version)
                )
                or (
                    expected_model is not None
                    and next(iter(identities)) != (expected_model, expected_version)
                )
            ):
                raise VectorUnavailable(
                    "Legacy index embedding identity is missing, mixed, or incompatible; "
                    "select or initialize a separate neural index"
                )

    def _bind_embedding_identity(
        self, connection: sqlite3.Connection, document: IndexedDocument
    ) -> None:
        if self.config.vector_dimensions is None:
            return
        if document.embedding_model is None or document.embedding_version is None:
            raise VectorUnavailable("Neural indexes require document embedding identity")
        expected_pair = (self.config.embedding_model, self.config.embedding_version)
        document_pair = (document.embedding_model, document.embedding_version)
        if self.config.embedding_model is not None and document_pair != expected_pair:
            raise VectorUnavailable(
                "Document embedding identity does not match the configured neural index"
            )
        metadata = {
            str(row[0]): str(row[1])
            for row in connection.execute("SELECT key,value FROM database_metadata")
        }
        stored_pair = (metadata.get("embedding_model"), metadata.get("embedding_version"))
        if stored_pair != (None, None) and stored_pair != document_pair:
            raise VectorUnavailable(
                "Document embedding identity does not match the existing neural index"
            )
        if (
            self.config.embedding_identity is not None
            and metadata.get("embedding_identity") not in (None, self.config.embedding_identity)
        ):
            raise VectorUnavailable(
                "Document embedding identity does not match the existing neural index"
            )
        model = self.config.embedding_model or document.embedding_model
        version = self.config.embedding_version or document.embedding_version
        connection.execute(
            "INSERT OR IGNORE INTO database_metadata(key,value) VALUES('embedding_model',?)",
            (model,),
        )
        connection.execute(
            "INSERT OR IGNORE INTO database_metadata(key,value) VALUES('embedding_version',?)",
            (version,),
        )
        if self.config.embedding_identity is not None:
            connection.execute(
                "INSERT OR IGNORE INTO database_metadata(key,value) VALUES('embedding_identity',?)",
                (self.config.embedding_identity,),
            )

    def _assert_safe_database_path(self) -> None:
        path = self.config.path
        if path.is_symlink():
            raise ValueError("database path must not be a symlink")
        if not path.exists():
            raise FileNotFoundError(path)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("database path must be a regular file")

    @staticmethod
    def _validate_vector(vector: Sequence[float], dimensions: int) -> None:
        if len(vector) != dimensions or not vector:
            raise ValueError("vector does not match configured dimensions")
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            for value in vector
        ) or not any(vector):
            raise ValueError("vector values must be finite and non-zero")
        packed = sqlite_vec.serialize_float32(vector)
        decoded = struct.unpack(f"<{dimensions}f", packed)
        if not decoded or not any(decoded) or any(not math.isfinite(value) for value in decoded):
            raise ValueError("vector values must remain finite and non-zero in float32")

    @staticmethod
    def _resolve_ingest_errors(
        connection: sqlite3.Connection, path: str, raw_sha256: str, timestamp: str
    ) -> None:
        if "ingestion_errors" not in _table_names(connection):
            return
        connection.execute(
            """
            UPDATE ingestion_errors SET status='resolved',last_attempt_at=?
            WHERE source_path=? AND source_hash=? AND status='unresolved'
            """,
            (timestamp, path, raw_sha256),
        )
        connection.execute(
            """
            UPDATE ingestion_errors SET status='superseded',last_attempt_at=?
            WHERE source_path=? AND source_hash<>? AND status='unresolved'
            """,
            (timestamp, path, raw_sha256),
        )

    @staticmethod
    def _get_attributes(
        connection: sqlite3.Connection, domain: str, sha256: str
    ) -> JSONObject:
        row = connection.execute(
            "SELECT attributes_json FROM content_attributes WHERE domain=? AND sha256=?",
            (domain, sha256),
        ).fetchone()
        return {} if row is None else _decode_json_object(str(row[0]))


class SQLiteReadSnapshot:
    def __init__(self, connection: sqlite3.Connection, config: DatabaseConfig) -> None:
        self._connection = connection
        self._config = config
        self._vector_cache: tuple[str, list[SearchCandidate]] | None = None

    def _clear_vector_candidates(self) -> None:
        self._vector_cache = None

    def get_document(self, path: str) -> IndexedDocument | None:
        from matlock_models import canonical_relative_path

        canonical_relative_path(path)
        row = self._connection.execute(
            "SELECT * FROM source_documents WHERE path=?", (path,)
        ).fetchone()
        return None if row is None else _document_from_row(row)

    def get_chunk(self, chunk_id: str) -> Chunk | None:
        row = self._connection.execute(
            "SELECT chunk_id,source_path,ordinal,content,content_sha256 "
            "FROM chunks WHERE chunk_id=?",
            (chunk_id,),
        ).fetchone()
        return None if row is None else _chunk_from_row(row)

    def get_chunks_for_document(self, path: str) -> tuple[Chunk, ...]:
        from matlock_models import canonical_relative_path

        canonical_relative_path(path)
        rows = self._connection.execute(
            "SELECT chunk_id,source_path,ordinal,content,content_sha256 "
            "FROM chunks WHERE source_path=? ORDER BY ordinal,chunk_id",
            (path,),
        ).fetchall()
        return tuple(_chunk_from_row(row) for row in rows)

    def get_attributes(self, domain: str, sha256: str) -> JSONObject:
        _validate_attribute_key(domain, sha256)
        row = self._connection.execute(
            "SELECT attributes_json FROM content_attributes WHERE domain=? AND sha256=?",
            (domain, sha256),
        ).fetchone()
        return {} if row is None else _decode_json_object(str(row[0]))

    def document_paths(self) -> tuple[str, ...]:
        rows = self._connection.execute(
            "SELECT path FROM source_documents ORDER BY path"
        ).fetchall()
        return tuple(str(row[0]) for row in rows)

    def search_candidates(
        self,
        request: SearchRequest,
        channel: SearchChannel,
        cursor: str | None,
        page_size: int,
    ) -> CandidatePage:
        if not isinstance(request, SearchRequest):
            raise TypeError("request must be a SearchRequest")
        if not isinstance(channel, SearchChannel):
            channel = SearchChannel(channel)
        _positive_limit(page_size)
        fingerprint = _request_fingerprint(request, channel, page_size)
        offset = _cursor_offset(cursor, fingerprint)
        if cursor is None:
            offset = request.offset
        if channel is not SearchChannel.VECTOR:
            self._clear_vector_candidates()
        if channel is SearchChannel.METADATA:
            candidates = self._metadata_candidates(request)
        elif channel is SearchChannel.FTS:
            candidates = self._fts_candidates(request)
        elif channel is SearchChannel.VECTOR:
            if self._vector_cache is None or self._vector_cache[0] != fingerprint:
                self._vector_cache = (fingerprint, self._vector_candidates(request))
            candidates = self._vector_cache[1]
        else:
            raise ValueError("unsupported search channel")
        page = candidates[offset : offset + page_size + 1]
        has_more = len(page) > page_size
        selected = page[:page_size]
        if channel is SearchChannel.VECTOR:
            selected = [deepcopy(candidate) for candidate in selected]
        next_cursor = (
            _encode_cursor(offset + page_size, fingerprint) if has_more else None
        )
        return CandidatePage(tuple(selected), next_cursor)

    def distinct_metadata_candidates(
        self, field: str, cursor: str | None, page_size: int
    ) -> CandidatePage:
        _positive_limit(page_size)
        path = _json_path(field)
        fingerprint = hashlib.sha256(
            f"distinct:{path}:{page_size}".encode()
        ).hexdigest()
        offset = _cursor_offset(cursor, fingerprint)
        rows = self._connection.execute(
            "SELECT * FROM source_documents ORDER BY path"
        ).fetchall()
        candidates: list[SearchCandidate] = []
        for row in rows:
            document = _document_from_row(row)
            if _extract_path(document.effective_metadata, path[2:]) is not _MISSING:
                candidates.append(
                    SearchCandidate(document, 0.0, SearchChannel.METADATA)
                )
        page = candidates[offset : offset + page_size + 1]
        has_more = len(page) > page_size
        return CandidatePage(
            tuple(page[:page_size]),
            _encode_cursor(offset + page_size, fingerprint) if has_more else None,
        )

    def _metadata_candidates(self, request: SearchRequest) -> list[SearchCandidate]:
        condition, parameters = self._path_condition(request)
        rows = self._connection.execute(
            f"SELECT d.* FROM source_documents d WHERE {condition} ORDER BY d.path",
            parameters,
        ).fetchall()
        candidates: list[SearchCandidate] = []
        for row in rows:
            metadata = _decode_json_object(str(row["metadata_json"]))
            if _matches_filters(metadata, request.metadata_filters):
                candidates.append(
                    SearchCandidate(
                        _document_from_row(row), 0.0, SearchChannel.METADATA
                    )
                )
        return candidates

    def _fts_candidates(self, request: SearchRequest) -> list[SearchCandidate]:
        if not request.query.strip():
            raise ValueError("FTS search requires a non-empty query")
        literal_query = '"' + request.query.replace('"', '""') + '"'
        condition, parameters = self._path_condition(request)
        rows = self._connection.execute(
            f"""
            SELECT d.*,c.chunk_id,c.source_path,c.ordinal,c.content,c.content_sha256,
                   bm25(chunks_fts) AS relevance
            FROM chunks_fts
            JOIN chunks c ON c.id=chunks_fts.rowid
            JOIN source_documents d ON d.path=c.source_path
            WHERE chunks_fts MATCH ? AND {condition}
            ORDER BY relevance,c.source_path,c.ordinal,c.chunk_id
            """,
            (literal_query, *parameters),
        ).fetchall()
        candidates: list[SearchCandidate] = []
        for rank, row in enumerate(rows, 1):
            document = _document_from_row(row)
            if not _matches_filters(document.effective_metadata, request.metadata_filters):
                continue
            candidates.append(
                SearchCandidate(
                    document,
                    -float(row["relevance"]),
                    SearchChannel.FTS,
                    _chunk_from_row(row),
                    rank,
                )
            )
        return candidates

    def _vector_candidates(self, request: SearchRequest) -> list[SearchCandidate]:
        if request.query_vector is None or request.embedding_space is None:
            raise ValueError("vector search requires a query vector and embedding space")
        metadata = {
            str(row[0]): str(row[1])
            for row in self._connection.execute(
                "SELECT key,value FROM database_metadata"
            )
        }
        if metadata.get("embedding_space") != request.embedding_space:
            raise VectorUnavailable("query vector uses an incompatible embedding space")
        dimensions = metadata.get("vector_dimensions")
        if dimensions is None or len(request.query_vector) != int(dimensions):
            raise VectorUnavailable("index has no compatible vector capability")
        SQLiteIndexRepository._validate_vector(
            request.query_vector, int(dimensions)
        )
        vector = sqlite_vec.serialize_float32(request.query_vector)
        condition, parameters = self._path_condition(request)
        rows = self._connection.execute(
            f"""
            SELECT c.chunk_id,c.source_path,c.ordinal,c.content,c.content_sha256,
                   vec_distance_cosine(v.embedding,?) AS distance
            FROM vec_chunks v
            JOIN chunks c ON c.id=v.rowid
            JOIN source_documents d ON d.path=c.source_path
            WHERE {condition}
            ORDER BY distance,c.source_path,c.ordinal,c.chunk_id
            """,
            (vector, *parameters),
        ).fetchall()
        paths = sorted({str(row["source_path"]) for row in rows})
        documents: dict[str, IndexedDocument] = {}
        for start in range(0, len(paths), _VECTOR_DOCUMENT_BATCH_SIZE):
            batch = paths[start : start + _VECTOR_DOCUMENT_BATCH_SIZE]
            placeholders = ",".join("?" for _ in batch)
            document_rows = self._connection.execute(
                f"SELECT * FROM source_documents WHERE path IN ({placeholders})", batch
            )
            for document_row in document_rows:
                document = _document_from_row(document_row)
                documents[document.path] = document
        candidates: list[SearchCandidate] = []
        for rank, row in enumerate(rows, 1):
            document = documents[str(row["source_path"])]
            if not _matches_filters(document.effective_metadata, request.metadata_filters):
                continue
            candidates.append(
                SearchCandidate(
                    document,
                    1.0 - float(row["distance"]),
                    SearchChannel.VECTOR,
                    _chunk_from_row(row),
                    rank,
                )
            )
        return candidates

    def _path_condition(self, request: SearchRequest) -> tuple[str, tuple[str, ...]]:
        if request.path_pattern is None:
            return "1", ()
        pattern = PathPattern.compile(request.path_pattern)
        if pattern.exact:
            return "d.path = ?", (pattern.prefix,)
        self._connection.create_function(
            "matlock_path_matches", 1, pattern.matches, deterministic=True
        )
        if not pattern.prefix:
            return "matlock_path_matches(d.path)", ()
        upper = prefix_upper_bound(pattern.prefix)
        if upper is None:
            return "d.path >= ? AND matlock_path_matches(d.path)", (pattern.prefix,)
        return (
            "d.path >= ? AND d.path < ? AND matlock_path_matches(d.path)",
            (pattern.prefix, upper),
        )


def initialize_repository(config: DatabaseConfig) -> SQLiteIndexRepository:
    path = config.path
    if path.exists():
        if path.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("database path must be a regular file")
        connection = sqlite3.connect(path)
        try:
            existing = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()
            if existing is not None:
                raise SchemaError("Refusing to initialize a non-empty database")
            connection.execute("PRAGMA journal_mode=WAL")
            _load_vector_extension(connection)
            create_schema(connection, config)
        finally:
            connection.close()
    else:
        if not path.parent.is_dir():
            raise FileNotFoundError(path.parent)
        connection = sqlite3.connect(path)
        try:
            mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise RepositoryError("Could not enable SQLite WAL mode")
            _load_vector_extension(connection)
            create_schema(connection, config)
        finally:
            connection.close()
    repository = SQLiteIndexRepository(config)
    repository.validate()
    return repository


def open_repository(config: DatabaseConfig) -> SQLiteIndexRepository:
    return SQLiteIndexRepository(config)


def open_repository_for_binding(config: DatabaseConfig) -> SQLiteIndexRepository:
    """Open an index in restricted mode for explicit legacy/clone ID binding."""
    return SQLiteIndexRepository(config, binding_only=True)


def _load_vector_extension(connection: sqlite3.Connection) -> None:
    connection.enable_load_extension(True)
    try:
        sqlite_vec.load(connection)
    finally:
        connection.enable_load_extension(False)


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
        )
    }


def _document_from_row(row: sqlite3.Row) -> IndexedDocument:
    return IndexedDocument(
        path=str(row["path"]),
        raw_sha256=str(row["sha256"]),
        body=str(row["body"]),
        body_sha256=str(row["body_sha256"]),
        effective_metadata=_decode_json_object(str(row["metadata_json"])),
        processing_fingerprint=str(row["processing_fingerprint"]),
        embedding_model=row["embedding_model"],
        embedding_version=row["embedding_version"],
        indexed_at=str(row["ingested_at"]),
    )


def _chunk_from_row(row: sqlite3.Row) -> Chunk:
    return Chunk(
        chunk_id=str(row["chunk_id"]),
        source_path=str(row["source_path"]),
        ordinal=int(row["ordinal"]),
        text=str(row["content"]),
        content_sha256=str(row["content_sha256"]),
    )


def _encode_json(value: Mapping[str, object]) -> str:
    normalized = json_object_copy(value)
    return json.dumps(
        normalized, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def _decode_json_object(raw: str) -> JSONObject:
    try:
        return json_object_copy(json.loads(raw))
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise SchemaError("Indexed JSON value is malformed") from exc


def _text_sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _validate_attribute_key(domain: str, digest: str) -> None:
    _validate_domain(domain)
    _validate_sha256(digest)


def _validate_domain(domain: str) -> None:
    if domain not in ("document", "chunk"):
        raise ValueError("domain must be 'document' or 'chunk'")


def _validate_sha256(digest: str) -> None:
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("sha256 must be 64 lowercase hexadecimal characters")


def _positive_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")


def _is_busy(error: sqlite3.Error) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if isinstance(code, int):
        return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return "locked" in str(error).lower() or "busy" in str(error).lower()


def _request_fingerprint(
    request: SearchRequest, channel: SearchChannel, page_size: int
) -> str:
    payload = {
        "query": request.query,
        "mode": request.mode,
        "metadata_filters": request.metadata_filters,
        "attribute_filters": request.attribute_filters,
        "limit": request.limit,
        "channel": channel.value,
        "page_size": page_size,
        "query_vector": (
            list(request.query_vector)
            if request.query_vector is not None
            else None
        ),
        "embedding_space": request.embedding_space,
    }
    if request.path_pattern is not None:
        payload["path_pattern"] = request.path_pattern
    return hashlib.sha256(_encode_json(payload).encode("utf-8")).hexdigest()


def _encode_cursor(offset: int, fingerprint: str) -> str:
    raw = json.dumps(
        {"offset": offset, "fingerprint": fingerprint},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _cursor_offset(cursor: str | None, fingerprint: str) -> int:
    if cursor is None:
        return 0
    if not isinstance(cursor, str) or len(cursor) > 1024:
        raise ValueError("invalid cursor")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        value: object = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid cursor") from exc
    if (
        not isinstance(value, dict)
        or value.get("fingerprint") != fingerprint
        or isinstance(value.get("offset"), bool)
        or not isinstance(value.get("offset"), int)
        or value["offset"] < 0
    ):
        raise ValueError("cursor does not match this query")
    offset = value["offset"]
    if not isinstance(offset, int):
        raise ValueError("invalid cursor offset")
    return offset


_MISSING = object()


def _json_path(field: str) -> str:
    if not isinstance(field, str) or len(field) > 128:
        raise ValueError("metadata field is invalid")
    parts = field.split(".")
    if not parts or any(_FIELD_PART.fullmatch(part) is None for part in parts):
        raise ValueError("metadata field must be dot-separated identifiers")
    return "$." + ".".join(parts)


def _extract_path(value: Mapping[str, object], path: str) -> object:
    current: object = value
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return _MISSING
        current = current[part]
    return current


def _matches_filters(
    metadata: Mapping[str, object], filters: Mapping[str, object]
) -> bool:
    for field, expected in filters.items():
        actual = _extract_path(metadata, field)
        if actual is _MISSING or actual != expected:
            return False
    return True

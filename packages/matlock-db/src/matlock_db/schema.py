from __future__ import annotations

import sqlite3

from .config import DatabaseConfig
from .errors import SchemaError

SCHEMA_VERSION = "4"
LEGACY_SCHEMA_VERSIONS = {"1", "2", "3"}

REQUIRED_COLUMNS: dict[str, set[str]] = {
    "database_metadata": {"key", "value"},
    "source_documents": {
        "path",
        "sha256",
        "processing_fingerprint",
        "metadata_json",
        "embedding_model",
        "embedding_version",
        "ingested_at",
        "body",
        "body_sha256",
    },
    "chunks": {
        "id",
        "chunk_id",
        "source_path",
        "ordinal",
        "content",
        "content_sha256",
    },
    "chunks_fts": {"chunk_id", "content"},
    "content_attributes": {
        "domain",
        "sha256",
        "attributes_json",
        "updated_at",
    },
    "sub_document_parsers": {"parser_name", "table_name"},
    "sub_document_contracts": {"parser_name", "parser_version", "fingerprint", "fields_json"},
    "sub_document_versions": {"doc_sha256", "parser_name", "parser_version", "created_at"},
    "sub_document_references": {"source_path", "doc_sha256", "parser_name", "parser_version"},
}

SUB_DOCUMENT_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE sub_document_parsers (
        parser_name TEXT PRIMARY KEY,
        table_name TEXT NOT NULL UNIQUE
    )
    """,
    """
    CREATE TABLE sub_document_contracts (
        parser_name TEXT NOT NULL REFERENCES sub_document_parsers(parser_name),
        parser_version TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        fields_json TEXT NOT NULL,
        PRIMARY KEY(parser_name, parser_version)
    )
    """,
    """
    CREATE TABLE sub_document_versions (
        doc_sha256 TEXT NOT NULL,
        parser_name TEXT NOT NULL,
        parser_version TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY(doc_sha256, parser_name, parser_version),
        FOREIGN KEY(parser_name, parser_version)
            REFERENCES sub_document_contracts(parser_name, parser_version)
    )
    """,
    """
    CREATE TABLE sub_document_references (
        source_path TEXT NOT NULL REFERENCES source_documents(path) ON DELETE CASCADE,
        doc_sha256 TEXT NOT NULL,
        parser_name TEXT NOT NULL,
        parser_version TEXT NOT NULL,
        PRIMARY KEY(source_path, parser_name),
        FOREIGN KEY(doc_sha256, parser_name, parser_version)
            REFERENCES sub_document_versions(doc_sha256, parser_name, parser_version)
    )
    """,
)

BASE_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE database_metadata (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE source_documents (
        path TEXT PRIMARY KEY,
        sha256 TEXT NOT NULL CHECK(length(sha256)=64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
        processing_fingerprint TEXT NOT NULL
            CHECK(
                length(processing_fingerprint)=64
                AND processing_fingerprint NOT GLOB '*[^0-9a-f]*'
            ),
        metadata_json TEXT NOT NULL
            CHECK(json_valid(metadata_json) AND json_type(metadata_json)='object'),
        embedding_model TEXT,
        embedding_version TEXT,
        ingested_at TEXT NOT NULL,
        body TEXT NOT NULL,
        body_sha256 TEXT NOT NULL
            CHECK(length(body_sha256)=64 AND body_sha256 NOT GLOB '*[^0-9a-f]*')
    )
    """,
    """
    CREATE TABLE chunks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chunk_id TEXT NOT NULL UNIQUE,
        source_path TEXT NOT NULL REFERENCES source_documents(path) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL CHECK(ordinal>=0),
        content TEXT NOT NULL,
        content_sha256 TEXT NOT NULL
            CHECK(length(content_sha256)=64 AND content_sha256 NOT GLOB '*[^0-9a-f]*'),
        UNIQUE(source_path, ordinal)
    )
    """,
    "CREATE INDEX chunks_source_path_idx ON chunks(source_path, ordinal)",
    """
    CREATE VIRTUAL TABLE chunks_fts USING fts5(
        chunk_id UNINDEXED,
        content
    )
    """,
    """
    CREATE TABLE content_attributes (
        domain TEXT NOT NULL CHECK(domain IN ('document', 'chunk')),
        sha256 TEXT NOT NULL
            CHECK(length(sha256)=64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
        attributes_json TEXT NOT NULL
            CHECK(json_valid(attributes_json) AND json_type(attributes_json)='object'),
        updated_at TEXT NOT NULL,
        PRIMARY KEY(domain, sha256)
    )
    """,
    """
    CREATE TABLE ingestion_errors (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_path TEXT NOT NULL,
        source_hash TEXT NOT NULL,
        stage TEXT NOT NULL,
        error_code TEXT NOT NULL,
        attempt_count INTEGER NOT NULL DEFAULT 1 CHECK(attempt_count>0),
        first_seen_at TEXT NOT NULL,
        last_attempt_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'unresolved'
            CHECK(status IN ('unresolved', 'resolved', 'superseded')),
        UNIQUE(source_path, source_hash, stage)
    )
    """,
    "CREATE INDEX ingestion_errors_status_idx ON ingestion_errors(status)",
) + SUB_DOCUMENT_SCHEMA


def create_schema(connection: sqlite3.Connection, config: DatabaseConfig) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in BASE_SCHEMA:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO database_metadata(key, value) VALUES('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
        connection.execute(
            "INSERT INTO database_metadata(key, value) VALUES('vault_id', ?)",
            (config.vault_id,),
        )
        connection.execute(
            "INSERT INTO database_metadata(key,value) VALUES('index_mode',?)",
            ("fts_only" if config.vector_dimensions is None else "neural",),
        )
        if config.embedding_identity is not None:
            for key, value in (
                ("embedding_identity", config.embedding_identity),
                ("embedding_model", config.embedding_model),
                ("embedding_version", config.embedding_version),
            ):
                if value is None:
                    raise SchemaError("Incomplete configured embedding identity")
                connection.execute(
                    "INSERT INTO database_metadata(key,value) VALUES(?,?)",
                    (key, value),
                )
        if config.embedding_space is not None:
            connection.execute(
                "INSERT INTO database_metadata(key,value) VALUES('embedding_space',?)",
                (config.embedding_space,),
            )
        if config.vector_dimensions is not None:
            import sqlite_vec  # type: ignore[import-untyped]

            connection.enable_load_extension(True)
            try:
                sqlite_vec.load(connection)
            finally:
                connection.enable_load_extension(False)
            connection.execute(
                "CREATE VIRTUAL TABLE vec_chunks USING vec0("
                f"embedding float[{config.vector_dimensions}])"
            )
            connection.execute(
                "INSERT INTO database_metadata(key,value) VALUES('vector_dimensions',?)",
                (str(config.vector_dimensions),),
            )
        connection.execute("PRAGMA user_version=4")
        connection.commit()
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise


def schema_version(connection: sqlite3.Connection) -> str | None:
    tables = _tables(connection)
    if "database_metadata" not in tables:
        return None
    try:
        row = connection.execute(
            "SELECT value FROM database_metadata WHERE key='schema_version'"
        ).fetchone()
    except sqlite3.Error as exc:
        raise SchemaError("Malformed database metadata table") from exc
    return None if row is None else str(row[0])


def validate_schema(
    connection: sqlite3.Connection,
    *,
    expected_vault_id: str | None = None,
    expected_vector_dimensions: int | None = None,
) -> dict[str, str]:
    tables = _tables(connection)
    missing = sorted(set(REQUIRED_COLUMNS) - tables)
    if missing:
        raise SchemaError(f"Missing database table(s): {', '.join(missing)}")
    for table, required in REQUIRED_COLUMNS.items():
        present = {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}
        absent = sorted(required - present)
        if absent:
            raise SchemaError(f"Table {table} is missing required columns: {', '.join(absent)}")
    if schema_version(connection) != SCHEMA_VERSION:
        raise SchemaError("Unsupported database schema version")
    try:
        metadata = {
            str(row[0]): str(row[1])
            for row in connection.execute("SELECT key,value FROM database_metadata")
        }
    except sqlite3.Error as exc:
        raise SchemaError("Malformed database metadata") from exc
    if expected_vault_id is not None and metadata.get("vault_id") != expected_vault_id:
        raise SchemaError("Index vault_id is missing or does not match configuration")
    stored_dimensions = metadata.get("vector_dimensions")
    if expected_vector_dimensions is not None:
        if stored_dimensions != str(expected_vector_dimensions) or "vec_chunks" not in tables:
            raise SchemaError("Index vector dimensions do not match configuration")
    elif stored_dimensions is not None and "vec_chunks" not in tables:
        raise SchemaError("Vector metadata exists without a vector table")
    if "vec_chunks" in tables and stored_dimensions is None:
        raise SchemaError("Vector table exists without vector dimension metadata")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise SchemaError("Index contains invalid foreign-key references")
    return metadata


def validate_legacy_shape(connection: sqlite3.Connection, version: str) -> None:
    if version not in LEGACY_SCHEMA_VERSIONS:
        raise SchemaError(f"Unsupported database schema version: {version}")
    tables = _tables(connection)
    minimum_columns = {
        "database_metadata": {"key", "value"},
        "source_documents": {
            "path",
            "sha256",
            "processing_fingerprint",
            "metadata_json",
            "embedding_model",
            "embedding_version",
            "ingested_at",
        },
        "chunks": {"id", "chunk_id", "source_path", "ordinal", "content"},
        "chunks_fts": {"chunk_id", "content"},
    }
    if version in {"2", "3"}:
        minimum_columns["source_documents"] |= {"body", "body_sha256"}
        minimum_columns["chunks"].add("content_sha256")
        minimum_columns["content_attributes"] = {
            "domain",
            "sha256",
            "attributes_json",
            "updated_at",
        }
    for table, required in minimum_columns.items():
        if table not in tables:
            raise SchemaError(f"Legacy index is missing table {table}")
        present = {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}
        if not required <= present:
            raise SchemaError(f"Legacy table {table} does not match schema {version}")


def _tables(connection: sqlite3.Connection) -> set[str]:
    try:
        return {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
            )
        }
    except sqlite3.Error as exc:
        raise SchemaError("Cannot inspect database schema") from exc

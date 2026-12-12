from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from matlock_models import (
    SubDocumentBatch,
    SubDocumentDefinition,
    SubDocumentField,
    SubDocumentType,
    canonical_sha256,
)

from .errors import RepositoryError, SchemaError

_CORE_TABLES = frozenset(
    {
        "database_metadata",
        "source_documents",
        "chunks",
        "chunks_fts",
        "vec_chunks",
        "content_attributes",
        "ingestion_errors",
        "sub_document_parsers",
        "sub_document_contracts",
        "sub_document_versions",
        "sub_document_references",
    }
)
_SQL_TYPES = {"text": "TEXT", "integer": "INTEGER", "real": "REAL", "boolean": "INTEGER"}
_KEY_COLUMNS = ("doc_sha256", "parser_name", "parser_version", "sub_document_id")


class SubDocumentCacheMiss(RepositoryError):
    """A previously cached extraction disappeared before commit."""


def _quote(name: str) -> str:
    return f'"{name}"'


def _fields_json(definition: SubDocumentDefinition) -> str:
    return json.dumps([asdict(field) for field in definition.fields], separators=(",", ":"))


def configure(
    connection: sqlite3.Connection, definitions: Sequence[SubDocumentDefinition]
) -> None:
    if len({item.parser_name for item in definitions}) != len(definitions):
        raise ValueError("sub-document parser names must be unique")
    if len({item.table.lower() for item in definitions}) != len(definitions):
        raise ValueError("sub-document table names must be unique")
    for definition in definitions:
        if definition.table.lower() in _CORE_TABLES:
            raise SchemaError("sub-document table cannot be a core index table")
        existing = connection.execute(
            "SELECT table_name FROM sub_document_parsers WHERE parser_name=?",
            (definition.parser_name,),
        ).fetchone()
        if existing is not None and existing[0] != definition.table:
            raise SchemaError("sub-document table remapping requires an explicit migration")
        other = connection.execute(
            "SELECT parser_name FROM sub_document_parsers WHERE table_name=? COLLATE NOCASE",
            (definition.table,),
        ).fetchone()
        if other is not None and other[0] != definition.parser_name:
            raise SchemaError("sub-document table is already bound to another parser")
        fields_json = _fields_json(definition)
        contract = connection.execute(
            "SELECT fingerprint,fields_json FROM sub_document_contracts "
            "WHERE parser_name=? AND parser_version=?",
            (definition.parser_name, definition.parser_version),
        ).fetchone()
        if contract is not None and tuple(contract) != (definition.fingerprint, fields_json):
            raise SchemaError("sub-document parser contract changed without a version bump")

        table = connection.execute(
            "SELECT type,name FROM sqlite_master WHERE name=? COLLATE NOCASE",
            (definition.table,),
        ).fetchone()
        if table is None:
            if not definition.auto_create:
                raise SchemaError(f"sub-document table {definition.table} does not exist")
            _create_table(connection, definition)
        elif table[0] != "table" or table[1] != definition.table:
            raise SchemaError("sub-document table name conflicts with an existing object")
        _validate_table(connection, definition)
        connection.execute(
            "INSERT OR IGNORE INTO sub_document_parsers(parser_name,table_name) VALUES(?,?)",
            (definition.parser_name, definition.table),
        )
        connection.execute(
            "INSERT OR IGNORE INTO sub_document_contracts"
            "(parser_name,parser_version,fingerprint,fields_json) VALUES(?,?,?,?)",
            (
                definition.parser_name,
                definition.parser_version,
                definition.fingerprint,
                fields_json,
            ),
        )


def _create_table(connection: sqlite3.Connection, definition: SubDocumentDefinition) -> None:
    columns = [
        '"doc_sha256" TEXT NOT NULL',
        '"parser_name" TEXT NOT NULL',
        '"parser_version" TEXT NOT NULL',
    ]
    for field in definition.fields:
        nullable = "" if field.nullable else " NOT NULL"
        columns.append(f"{_quote(field.name)} {_SQL_TYPES[field.type]}{nullable}")
    columns.append("PRIMARY KEY(doc_sha256, parser_name, parser_version, sub_document_id)")
    columns.append(
        "FOREIGN KEY(doc_sha256,parser_name,parser_version) "
        "REFERENCES sub_document_versions(doc_sha256,parser_name,parser_version) ON DELETE CASCADE"
    )
    connection.execute(f"CREATE TABLE {_quote(definition.table)} ({','.join(columns)})")


def _validate_table(connection: sqlite3.Connection, definition: SubDocumentDefinition) -> None:
    table = _quote(definition.table)
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    expected = {
        "doc_sha256": ("TEXT", True),
        "parser_name": ("TEXT", True),
        "parser_version": ("TEXT", True),
        **{
            field.name: (_SQL_TYPES[field.type], not field.nullable)
            for field in definition.fields
        },
    }
    actual = {str(row[1]): (str(row[2]).upper(), bool(row[3])) for row in rows}
    if actual != expected:
        raise SchemaError(f"sub-document table {definition.table} has incompatible columns")
    primary = tuple(str(row[1]) for row in sorted(rows, key=lambda row: row[5]) if row[5])
    if primary != _KEY_COLUMNS:
        raise SchemaError(f"sub-document table {definition.table} has an incompatible primary key")
    foreign = connection.execute(f"PRAGMA foreign_key_list({table})").fetchall()
    links = sorted(
        (int(row[1]), str(row[2]), str(row[3]), str(row[4]), str(row[6]).upper())
        for row in foreign
    )
    expected_links = [
        (0, "sub_document_versions", "doc_sha256", "doc_sha256", "CASCADE"),
        (1, "sub_document_versions", "parser_name", "parser_name", "CASCADE"),
        (2, "sub_document_versions", "parser_version", "parser_version", "CASCADE"),
    ]
    if links != expected_links:
        raise SchemaError(f"sub-document table {definition.table} has incompatible foreign keys")


def version_exists(
    connection: sqlite3.Connection, doc_sha256: str, definition: SubDocumentDefinition
) -> bool:
    canonical_sha256(doc_sha256)
    _check_contract(connection, definition)
    return connection.execute(
        "SELECT 1 FROM sub_document_versions "
        "WHERE doc_sha256=? AND parser_name=? AND parser_version=?",
        (doc_sha256, definition.parser_name, definition.parser_version),
    ).fetchone() is not None


def _check_contract(connection: sqlite3.Connection, definition: SubDocumentDefinition) -> None:
    if definition.table.lower() in _CORE_TABLES:
        raise SchemaError("sub-document table cannot be a core index table")
    found = connection.execute(
        "SELECT p.table_name,c.fingerprint,c.fields_json FROM sub_document_parsers p "
        "JOIN sub_document_contracts c ON c.parser_name=p.parser_name "
        "WHERE p.parser_name=? AND c.parser_version=?",
        (definition.parser_name, definition.parser_version),
    ).fetchone()
    if found is None or tuple(found) != (
        definition.table,
        definition.fingerprint,
        _fields_json(definition),
    ):
        raise SchemaError("sub-document parser contract is not configured")
    _validate_table(connection, definition)


def merge(
    connection: sqlite3.Connection,
    source_path: str,
    doc_sha256: str,
    batches: Sequence[SubDocumentBatch],
    timestamp: str,
) -> None:
    if len({batch.definition.parser_name for batch in batches}) != len(batches):
        raise ValueError("sub-document batches must have unique parser names")
    connection.execute("DELETE FROM sub_document_references WHERE source_path=?", (source_path,))
    for batch in batches:
        definition = batch.definition
        exists = version_exists(connection, doc_sha256, definition)
        key = (doc_sha256, definition.parser_name, definition.parser_version)
        if batch.rows is None:
            if not exists:
                raise SubDocumentCacheMiss("sub-document cache entry disappeared before commit")
        elif exists:
            fields = ",".join(_quote(field.name) for field in definition.fields)
            stored = connection.execute(
                f"SELECT {fields} FROM {_quote(definition.table)} "
                "WHERE doc_sha256=? AND parser_name=? AND parser_version=?",
                key,
            ).fetchall()
            id_index = next(
                index
                for index, field in enumerate(definition.fields)
                if field.name == "sub_document_id"
            )
            stored_rows = sorted((tuple(row) for row in stored), key=lambda row: str(row[id_index]))
            expected_rows = sorted(batch.rows, key=lambda row: str(row[id_index]))
            if stored_rows != expected_rows:
                raise RepositoryError("sub-document output changed without a parser version bump")
        else:
            connection.execute(
                "INSERT INTO sub_document_versions"
                "(doc_sha256,parser_name,parser_version,created_at) VALUES(?,?,?,?)",
                (*key, timestamp),
            )
            field_names = ",".join(_quote(field.name) for field in definition.fields)
            placeholders = ",".join("?" for _ in range(3 + len(definition.fields)))
            connection.executemany(
                f"INSERT INTO {_quote(definition.table)} "
                f"(doc_sha256,parser_name,parser_version,{field_names}) VALUES({placeholders})",
                [(*key, *row) for row in batch.rows],
            )
        connection.execute(
            "INSERT INTO sub_document_references"
            "(source_path,doc_sha256,parser_name,parser_version) VALUES(?,?,?,?)",
            (source_path, *key),
        )


def cleanup(
    connection: sqlite3.Connection, *, min_age_days: int, limit: int, dry_run: bool
) -> int:
    if type(min_age_days) is not int or not 1 <= min_age_days <= 36500:
        raise ValueError("min_age_days must be between 1 and 36500")
    if type(limit) is not int or not 1 <= limit <= 10000:
        raise ValueError("limit must be between 1 and 10000")
    if not isinstance(dry_run, bool):
        raise TypeError("dry_run must be a bool")
    cutoff = (datetime.now(UTC) - timedelta(days=min_age_days)).isoformat()
    candidates = connection.execute(
        "SELECT v.doc_sha256,v.parser_name,v.parser_version,p.table_name,"
        "c.fingerprint,c.fields_json FROM sub_document_versions v "
        "JOIN sub_document_parsers p ON p.parser_name=v.parser_name "
        "JOIN sub_document_contracts c "
        "ON c.parser_name=v.parser_name AND c.parser_version=v.parser_version "
        "WHERE v.created_at<=? AND NOT EXISTS ("
        "SELECT 1 FROM sub_document_references r "
        "WHERE r.doc_sha256=v.doc_sha256 AND r.parser_name=v.parser_name "
        "AND r.parser_version=v.parser_version) "
        "ORDER BY v.created_at,v.doc_sha256,v.parser_name,v.parser_version LIMIT ?",
        (cutoff, limit),
    ).fetchall()
    for row in candidates:
        doc_sha256, parser_name, parser_version, table, fingerprint, fields_json = tuple(row)
        try:
            raw_fields = json.loads(fields_json)
            if not isinstance(raw_fields, list):
                raise ValueError("stored fields must be a list")
            fields: list[SubDocumentField] = []
            allowed: dict[str, SubDocumentType] = {
                "text": "text",
                "integer": "integer",
                "real": "real",
                "boolean": "boolean",
            }
            for item in raw_fields:
                if (
                    not isinstance(item, dict)
                    or set(item) != {"name", "type", "nullable"}
                    or not isinstance(item["name"], str)
                    or item["type"] not in allowed
                    or not isinstance(item["nullable"], bool)
                ):
                    raise ValueError("stored field is invalid")
                fields.append(
                    SubDocumentField(item["name"], allowed[item["type"]], item["nullable"])
                )
            definition = SubDocumentDefinition(
                parser_name, parser_version, table, tuple(fields), fingerprint
            )
        except (TypeError, ValueError, KeyError) as exc:
            raise SchemaError("stored sub-document contract is invalid") from exc
        _check_contract(connection, definition)
        if not dry_run:
            connection.execute(
                "DELETE FROM sub_document_versions "
                "WHERE doc_sha256=? AND parser_name=? AND parser_version=? "
                "AND NOT EXISTS (SELECT 1 FROM sub_document_references r "
                "WHERE r.doc_sha256=? AND r.parser_name=? AND r.parser_version=?)",
                (doc_sha256, parser_name, parser_version) * 2,
            )
    return len(candidates)

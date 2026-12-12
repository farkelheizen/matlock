from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Literal

from .validation import canonical_sha256, non_empty_string

SubDocumentScalar = str | int | float | bool | None
SubDocumentType = Literal["text", "integer", "real", "boolean"]
_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,62}\Z")
_RESERVED = frozenset({"doc_sha256", "parser_name", "parser_version"})
_MAX_TEXT_BYTES = 1024 * 1024
_MAX_ID_BYTES = 512
_MAX_ROWS = 100_000


@dataclass(frozen=True, slots=True)
class SubDocumentField:
    name: str
    type: SubDocumentType
    nullable: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or _IDENTIFIER.fullmatch(self.name) is None:
            raise ValueError("sub-document field name must be a safe identifier")
        if self.name.lower() in _RESERVED:
            raise ValueError("sub-document field name is reserved")
        if self.type not in ("text", "integer", "real", "boolean"):
            raise ValueError("unsupported sub-document field type")
        if not isinstance(self.nullable, bool):
            raise TypeError("sub-document field nullable must be a bool")


@dataclass(frozen=True, slots=True)
class SubDocumentDefinition:
    parser_name: str
    parser_version: str
    table: str
    fields: tuple[SubDocumentField, ...]
    fingerprint: str
    auto_create: bool = False

    def __post_init__(self) -> None:
        for name in ("parser_name", "parser_version"):
            value = non_empty_string(getattr(self, name), name)
            if len(value.encode("utf-8")) > 255 or any(ord(char) < 32 for char in value):
                raise ValueError(f"{name} must be at most 255 bytes without control characters")
        if (
            not isinstance(self.table, str)
            or _IDENTIFIER.fullmatch(self.table) is None
            or self.table.lower().startswith(("sqlite_", "matlock_"))
        ):
            raise ValueError("sub-document table name must be a safe identifier")
        if not isinstance(self.fields, tuple) or not all(
            isinstance(item, SubDocumentField) for item in self.fields
        ):
            raise TypeError("fields must be a tuple of SubDocumentField values")
        names = [item.name.lower() for item in self.fields]
        if len(set(names)) != len(names):
            raise ValueError("sub-document field names must be unique")
        identifiers = [item for item in self.fields if item.name == "sub_document_id"]
        if len(identifiers) != 1 or identifiers[0].type != "text" or identifiers[0].nullable:
            raise ValueError("sub_document_id must be a non-nullable text field")
        canonical_sha256(self.fingerprint)
        if not isinstance(self.auto_create, bool):
            raise TypeError("auto_create must be a bool")


@dataclass(frozen=True, slots=True)
class SubDocumentBatch:
    definition: SubDocumentDefinition
    rows: tuple[tuple[SubDocumentScalar, ...], ...] | None

    def __post_init__(self) -> None:
        if not isinstance(self.definition, SubDocumentDefinition):
            raise TypeError("definition must be a SubDocumentDefinition")
        if self.rows is None:
            return
        if not isinstance(self.rows, tuple) or len(self.rows) > _MAX_ROWS:
            raise ValueError("sub-document rows must be a bounded tuple")
        ids: set[str] = set()
        for row in self.rows:
            if not isinstance(row, tuple) or len(row) != len(self.definition.fields):
                raise ValueError("sub-document row does not match the declared fields")
            for field, value in zip(self.definition.fields, row, strict=True):
                _validate_value(field, value)
                if field.name == "sub_document_id":
                    if not isinstance(value, str) or not value.strip():
                        raise ValueError("sub_document_id must be non-empty text")
                    if len(value.encode("utf-8")) > _MAX_ID_BYTES or value in ids:
                        raise ValueError("sub_document_id must be unique and at most 512 bytes")
                    ids.add(value)


def _validate_value(field: SubDocumentField, value: SubDocumentScalar) -> None:
    if value is None:
        if not field.nullable:
            raise ValueError(f"{field.name} cannot be null")
    elif field.type == "text":
        if not isinstance(value, str):
            raise ValueError(f"{field.name} must be text")
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ValueError(f"{field.name} contains invalid Unicode") from exc
        if size > _MAX_TEXT_BYTES:
            raise ValueError(f"{field.name} exceeds the text limit")
    elif field.type == "integer":
        if type(value) is not int or not -(2**63) <= value < 2**63:
            raise ValueError(f"{field.name} must be a signed 64-bit integer")
    elif field.type == "real":
        if type(value) is not float or not math.isfinite(value):
            raise ValueError(f"{field.name} must be a finite float")
    elif field.type == "boolean":
        if type(value) is not bool:
            raise ValueError(f"{field.name} must be a bool")

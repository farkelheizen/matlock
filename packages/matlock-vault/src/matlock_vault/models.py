from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from matlock_models import (
    FileSnapshot,
    JSONObject,
    JSONValue,
    Principal,
    ResourceScope,
    canonical_sha256,
    json_object_copy,
)

_ATTRIBUTE_NAMESPACE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


@dataclass(slots=True)
class FreshnessBudget:
    max_bytes: int = 64 * 1024 * 1024
    max_files: int = 10_000
    bytes_read: int = field(default=0, init=False)
    files_checked: int = field(default=0, init=False)
    snapshots: dict[str, FileSnapshot | None] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        for field_name in ("max_bytes", "max_files"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class ScanDisclosurePolicy:
    fingerprint: str
    namespace: str = "secret_scan"

    def __post_init__(self) -> None:
        canonical_sha256(self.fingerprint)
        if _ATTRIBUTE_NAMESPACE.fullmatch(self.namespace) is None:
            raise ValueError("namespace must be a simple identifier")


@dataclass(frozen=True, slots=True)
class DocumentResult:
    path: str
    metadata: JSONObject
    body: str
    version: str

    def __post_init__(self) -> None:
        from matlock_models import canonical_relative_path

        canonical_relative_path(self.path)
        object.__setattr__(self, "metadata", json_object_copy(self.metadata))
        if not isinstance(self.body, str):
            raise ValueError("body must be a string")
        canonical_sha256(self.version)


@dataclass(frozen=True, slots=True)
class WriteResult:
    path: str
    version: str
    created: bool

    def __post_init__(self) -> None:
        from matlock_models import canonical_relative_path

        canonical_relative_path(self.path)
        canonical_sha256(self.version)
        if not isinstance(self.created, bool):
            raise ValueError("created must be a bool")


@dataclass(frozen=True, slots=True)
class DistinctMetadataResult:
    field: str
    values: tuple[JSONValue, ...]
    total_count: int
    next_cursor: str | None = None
    truncated: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", tuple(self.values))
        if (
            isinstance(self.total_count, bool)
            or not isinstance(self.total_count, int)
            or self.total_count < 0
        ):
            raise ValueError("total_count must be a non-negative integer")
        if not isinstance(self.truncated, bool):
            raise ValueError("truncated must be a bool")
        if self.next_cursor is not None and not isinstance(self.next_cursor, str):
            raise ValueError("next_cursor must be a string or None")


MetadataMergeHook = Callable[
    [
        Principal | None,
        str,
        Literal["create", "update"],
        ResourceScope | None,
        JSONObject,
        JSONObject,
    ],
    Mapping[str, object] | None,
]
ReadSanitizeHook = Callable[
    [Principal | None, str, JSONObject, str],
    tuple[Mapping[str, object], str],
]

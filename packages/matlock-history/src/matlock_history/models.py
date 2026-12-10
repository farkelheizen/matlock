from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal

from matlock_models import canonical_relative_path, canonical_sha256

HistorySource = Literal["mcp", "cli", "ingest", "restore"]
HistoryOperation = Literal[
    "create",
    "update",
    "delete",
    "observed_write",
    "observed_delete",
    "restore",
]
HistoryStatus = Literal["ok", "partial_commit", "error", "skipped"]

_REQUIRED_FIELDS = frozenset(
    {
        "ts",
        "source",
        "op",
        "path",
        "principal",
        "before_sha256",
        "after_sha256",
        "status",
    }
)
_OPTIONAL_FIELDS = frozenset(
    {
        "snapshot_sha256",
        "restored_from_sha256",
        "source_event_ts",
        "reason",
        "error_code",
    }
)


def _validate_timestamp(value: str, field: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be an ISO-8601 UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO-8601 UTC timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValueError(f"{field} must use UTC")


def _optional_digest(value: str | None) -> None:
    if value is not None:
        canonical_sha256(value)


def _bounded_text(value: str | None, field: str, maximum: int) -> None:
    if value is None:
        return
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise ValueError(f"{field} must be a non-empty string of at most {maximum} characters")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"{field} must not contain control characters")


@dataclass(frozen=True, slots=True)
class HistoryEvent:
    ts: str
    source: HistorySource
    op: HistoryOperation
    path: str
    principal: str
    before_sha256: str | None
    after_sha256: str | None
    status: HistoryStatus
    snapshot_sha256: str | None = None
    restored_from_sha256: str | None = None
    source_event_ts: str | None = None
    reason: str | None = None
    error_code: str | None = None

    def __post_init__(self) -> None:
        _validate_timestamp(self.ts, "ts")
        if self.source not in ("mcp", "cli", "ingest", "restore"):
            raise ValueError("source is not supported")
        if self.op not in (
            "create",
            "update",
            "delete",
            "observed_write",
            "observed_delete",
            "restore",
        ):
            raise ValueError("op is not supported")
        if (self.source, self.op) not in (
            ("mcp", "create"),
            ("mcp", "update"),
            ("mcp", "delete"),
            ("cli", "create"),
            ("cli", "update"),
            ("ingest", "observed_write"),
            ("ingest", "observed_delete"),
            ("restore", "restore"),
        ):
            raise ValueError("source and op do not match")
        canonical_relative_path(self.path)
        if not self.path.endswith(".md"):
            raise ValueError("history path must be a Markdown path")
        _bounded_text(self.principal, "principal", 256)
        if self.status not in ("ok", "partial_commit", "error", "skipped"):
            raise ValueError("status is not supported")
        _optional_digest(self.before_sha256)
        _optional_digest(self.after_sha256)
        _optional_digest(self.snapshot_sha256)
        _optional_digest(self.restored_from_sha256)
        if self.source_event_ts is not None:
            _validate_timestamp(self.source_event_ts, "source_event_ts")
        _bounded_text(self.reason, "reason", 512)
        _bounded_text(self.error_code, "error_code", 128)

    def to_dict(self) -> dict[str, str | None]:
        value: dict[str, str | None] = {
            "ts": self.ts,
            "source": self.source,
            "op": self.op,
            "path": self.path,
            "principal": self.principal,
            "before_sha256": self.before_sha256,
            "after_sha256": self.after_sha256,
            "status": self.status,
        }
        for field in _OPTIONAL_FIELDS:
            optional_value = getattr(self, field)
            if optional_value is not None:
                value[field] = optional_value
        return value

    @classmethod
    def from_json(cls, value: str) -> HistoryEvent:
        try:
            parsed = json.loads(value, object_pairs_hook=_unique_object)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError("history record is not valid JSON") from exc
        if not isinstance(parsed, dict) or set(parsed) - _REQUIRED_FIELDS - _OPTIONAL_FIELDS:
            raise ValueError("history record has unsupported fields")
        if not _REQUIRED_FIELDS.issubset(parsed):
            raise ValueError("history record is missing required fields")
        if any(
            not isinstance(parsed[field], str)
            for field in ("ts", "source", "op", "path", "principal", "status")
        ):
            raise ValueError("history record has an invalid string field")
        for field in (
            "before_sha256",
            "after_sha256",
            "snapshot_sha256",
            "restored_from_sha256",
            "source_event_ts",
            "reason",
            "error_code",
        ):
            if field in parsed and parsed[field] is not None and not isinstance(parsed[field], str):
                raise ValueError(f"history record field {field} must be a string or null")
        return cls(**parsed)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("history record contains duplicate fields")
        result[key] = value
    return result


@dataclass(frozen=True, slots=True)
class HistoryQuery:
    path: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    source: HistorySource | None = None
    op: HistoryOperation | None = None

    def __post_init__(self) -> None:
        if self.path is not None:
            canonical_relative_path(self.path)
        if self.start_date is not None and not isinstance(self.start_date, date):
            raise ValueError("start_date must be a date")
        if self.end_date is not None and not isinstance(self.end_date, date):
            raise ValueError("end_date must be a date")
        if (
            self.start_date is not None
            and self.end_date is not None
            and self.start_date > self.end_date
        ):
            raise ValueError("start_date must not be after end_date")
        if self.source is not None and self.source not in ("mcp", "cli", "ingest", "restore"):
            raise ValueError("source is not supported")
        if self.op is not None and self.op not in (
            "create",
            "update",
            "delete",
            "observed_write",
            "observed_delete",
            "restore",
        ):
            raise ValueError("op is not supported")

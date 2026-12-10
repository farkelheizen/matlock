from __future__ import annotations

from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from enum import StrEnum

from matlock_models import IngestFailure, IngestReport, JSONValue


@dataclass(frozen=True, slots=True)
class DocumentContext:
    path: str
    body: str


class PathOutcome(StrEnum):
    PROCESSED = "processed"
    SKIPPED = "skipped"
    REMOVED = "removed"


MetadataHook = Callable[[DocumentContext, MutableMapping[str, JSONValue]], None]
ProgressCallback = Callable[[int, int, str, PathOutcome | IngestFailure], None]
ReportCallback = Callable[[IngestReport], None]

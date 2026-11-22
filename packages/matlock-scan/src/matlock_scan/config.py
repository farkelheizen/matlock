from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ScannerConfig:
    scanner_identity: str = "matlock-secret-scan"
    scanner_version: str = "1"
    max_content_bytes: int = 1_048_576
    batch_size: int = 100

    def __post_init__(self) -> None:
        for field_name in ("scanner_identity", "scanner_version"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")
        for field_name in ("max_content_bytes", "batch_size"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{field_name} must be a positive integer")

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True, slots=True)
class DatabaseConfig:
    path: Path
    vault_id: str
    busy_timeout_ms: int = 5000
    busy_retry_attempts: int = 3
    vector_dimensions: int | None = None
    embedding_space: str | None = None
    embedding_identity: str | None = None
    embedding_model: str | None = None
    embedding_version: str | None = None

    def __post_init__(self) -> None:
        path = Path(self.path).expanduser()
        if not path.is_absolute():
            raise ValueError("database path must be absolute")
        object.__setattr__(self, "path", path)
        if not isinstance(self.vault_id, str) or not self.vault_id.strip():
            raise ValueError("vault_id must be a non-empty string")
        if (
            isinstance(self.busy_timeout_ms, bool)
            or not isinstance(self.busy_timeout_ms, int)
            or not 1 <= self.busy_timeout_ms <= 60000
        ):
            raise ValueError("busy_timeout_ms must be between 1 and 60000")
        if (
            isinstance(self.busy_retry_attempts, bool)
            or not isinstance(self.busy_retry_attempts, int)
            or not 1 <= self.busy_retry_attempts <= 3
        ):
            raise ValueError("busy_retry_attempts must be between 1 and 3")
        if self.vector_dimensions is not None and (
            isinstance(self.vector_dimensions, bool)
            or not isinstance(self.vector_dimensions, int)
            or self.vector_dimensions < 1
        ):
            raise ValueError("vector_dimensions must be a positive integer or None")
        if self.embedding_space is not None and (
            not isinstance(self.embedding_space, str) or not self.embedding_space.strip()
        ):
            raise ValueError("embedding_space must be a non-empty string or None")
        if self.embedding_identity is not None and (
            not isinstance(self.embedding_identity, str)
            or _SHA256.fullmatch(self.embedding_identity) is None
        ):
            raise ValueError("embedding_identity must be a lowercase SHA-256 digest or None")
        for field_name in ("embedding_model", "embedding_version"):
            value = getattr(self, field_name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"{field_name} must be a non-empty string or None")
        if (self.embedding_model is None) != (self.embedding_version is None):
            raise ValueError("embedding_model and embedding_version must be configured together")
        if self.embedding_identity is not None and self.embedding_model is None:
            raise ValueError("embedding identity requires model and version")
        if self.vector_dimensions is None and any(
            value is not None
            for value in (self.embedding_identity, self.embedding_model, self.embedding_version)
        ):
            raise ValueError("embedding identity requires vector storage")

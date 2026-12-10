from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class DatabaseConfig:
    path: Path
    vault_id: str
    busy_timeout_ms: int = 5000
    busy_retry_attempts: int = 3
    vector_dimensions: int | None = None
    embedding_space: str | None = None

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

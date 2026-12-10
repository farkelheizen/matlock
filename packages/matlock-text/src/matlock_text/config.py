from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TextConfig:
    max_file_bytes: int = 5 * 1024 * 1024 // 4
    max_frontmatter_bytes: int = 256 * 1024
    max_metadata_bytes: int = 64 * 1024
    max_body_bytes: int = 1024 * 1024
    max_depth: int = 16

    def __post_init__(self) -> None:
        for field_name in (
            "max_file_bytes",
            "max_frontmatter_bytes",
            "max_metadata_bytes",
            "max_body_bytes",
            "max_depth",
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{field_name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class ChunkOptions:
    target_tokens: int = 400
    max_tokens: int = 512
    overlap_tokens: int = 50

    def __post_init__(self) -> None:
        for field_name in ("target_tokens", "max_tokens", "overlap_tokens"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{field_name} must be an integer")
        if self.target_tokens < 1 or self.max_tokens < self.target_tokens:
            raise ValueError("token limits must satisfy 1 <= target_tokens <= max_tokens")
        if self.overlap_tokens < 0 or self.overlap_tokens >= self.target_tokens:
            raise ValueError("overlap_tokens must be nonnegative and less than target_tokens")

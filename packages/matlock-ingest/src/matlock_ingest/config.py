from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class IngestConfig:
    reconciliation_interval: float = 300.0
    file_attempts: int = 3
    backoff_base: float = 1.0
    backoff_cap: float = 30.0
    coalesce_window: float = 0.2
    queue_poll_interval: float = 0.5

    def __post_init__(self) -> None:
        for field_name in (
            "reconciliation_interval",
            "backoff_base",
            "backoff_cap",
            "coalesce_window",
            "queue_poll_interval",
        ):
            value = getattr(self, field_name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError(f"{field_name} must be a finite non-negative number")
        if self.reconciliation_interval < 1:
            raise ValueError("reconciliation_interval must be at least one second")
        if isinstance(self.file_attempts, bool) or not isinstance(self.file_attempts, int):
            raise ValueError("file_attempts must be an integer")
        if self.file_attempts < 1:
            raise ValueError("file_attempts must be positive")
        if self.backoff_cap < self.backoff_base:
            raise ValueError("backoff_cap must be at least backoff_base")
        if self.queue_poll_interval == 0:
            raise ValueError("queue_poll_interval must be positive")

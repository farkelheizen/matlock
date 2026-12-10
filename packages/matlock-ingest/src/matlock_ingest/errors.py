from __future__ import annotations

from matlock_models import IngestFailure


class IngestError(RuntimeError):
    """A path operation failed and has a safe stage/error code for reporting."""

    def __init__(self, failure: IngestFailure, *, retryable: bool = False) -> None:
        super().__init__(f"{failure.stage} failed ({failure.error_code})")
        self.failure = failure
        self.retryable = retryable

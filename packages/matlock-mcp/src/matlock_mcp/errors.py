from __future__ import annotations

_ERROR_CATEGORIES = frozenset(
    {
        "unauthenticated",
        "rate_limited",
        "resource_exhausted",
        "invalid_argument",
        "too_large",
        "unavailable",
        "internal_error",
    }
)


class HookDenied(Exception):
    """A trusted pre-call hook denied the request."""


class MCPCallRejected(Exception):
    def __init__(self, category: str, retry_after: int | None = None) -> None:
        if category not in _ERROR_CATEGORIES:
            raise ValueError("unsupported MCP error category")
        if retry_after is not None and (
            isinstance(retry_after, bool) or not isinstance(retry_after, int) or retry_after < 1
        ):
            raise ValueError("retry_after must be a positive integer or None")
        self.category = category
        self.retry_after = retry_after
        super().__init__(category)

from __future__ import annotations

import re
from typing import Protocol, runtime_checkable

from .errors import TokenLimitError

_KEYWORD_TOKEN = re.compile(r"\w+|[^\w\s]", flags=re.UNICODE)


@runtime_checkable
class Tokenizer(Protocol):
    identity: str
    version: str
    max_input_tokens: int | None

    def count(self, text: str) -> int: ...


class KeywordTokenizer:
    identity = "matlock-keyword-regex/v1"
    version = "1"
    max_input_tokens: int | None = None

    def count(self, text: str) -> int:
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        return len(_KEYWORD_TOKEN.findall(text))


def token_count(tokenizer: Tokenizer, text: str) -> int:
    try:
        count = tokenizer.count(text)
    except (TypeError, ValueError, RuntimeError) as exc:
        raise TokenLimitError("tokenizer failed to count text") from exc
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise TokenLimitError("tokenizer returned an invalid token count")
    return count

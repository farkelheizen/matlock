class TextError(ValueError):
    """A text operation could not satisfy its input contract."""


class InvalidMarkdown(TextError):
    """Markdown frontmatter is invalid or ambiguous."""


class TextTooLarge(TextError):
    """Text exceeds a configured byte limit."""


class TokenLimitError(TextError):
    """Text cannot fit within the configured token budget."""


class EmbeddingError(TextError):
    """The configured embedding implementation failed its contract."""


class EmbeddingUnavailable(EmbeddingError):
    """The optional embedding implementation is not installed or available."""

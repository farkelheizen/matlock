class HistoryError(RuntimeError):
    """A history operation could not safely complete."""


class HistoryConfigurationError(HistoryError):
    """The configured history directory is invalid or unsafe."""


class HistoryIntegrityError(HistoryError):
    """A snapshot blob failed its content-address verification."""


class HistoryLogCorrupt(HistoryError):
    """A history log contains an invalid or incomplete event."""

from matlock_models import ModelValidationError


class VaultError(RuntimeError):
    """A vault operation could not safely complete."""


class InvalidInput(ModelValidationError):
    """A vault operation received invalid caller input."""


class AccessDenied(VaultError):
    """The principal is not authorized for the requested operation."""


class DocumentNotFound(VaultError):
    """The document or chunk is unavailable."""


class VersionConflict(VaultError):
    """The caller's expected document version is no longer current."""


class ResourceExhausted(VaultError):
    """The request exceeded its configured freshness budget."""


class InvalidCursor(VaultError):
    """A cursor is invalid or does not belong to this request."""


class HookError(VaultError):
    """A configured trusted hook failed or returned invalid data."""


class PartialCommitError(VaultError):
    """A file deletion committed but its derived index cleanup failed."""


class RestoreIndexError(VaultError):
    """A restored file was committed but its index catch-up failed."""

    def __init__(self, error_code: str) -> None:
        self.error_code = error_code
        super().__init__("restore file was committed but index catch-up failed")


class VaultConfigurationError(VaultError):
    """The vault service configuration is incomplete or inconsistent."""

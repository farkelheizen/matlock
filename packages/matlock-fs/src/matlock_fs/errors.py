class FileSystemError(RuntimeError):
    """A filesystem operation could not safely complete."""


class FileTooLarge(FileSystemError):
    """A file exceeded the operation's byte limit."""


class FileUnavailable(FileSystemError):
    """A file could not be read or changed safely."""


class UnsafePath(FileSystemError):
    """A path escaped the vault or traversed an unsafe filesystem entry."""


class ConcurrentModification(FileSystemError):
    """A file changed or already existed during a guarded operation."""


class IncompleteDiscovery(FileSystemError):
    """A filesystem inventory could not safely enumerate an entry."""

    def __init__(self, path: str, error_code: str) -> None:
        self.path = path
        self.error_code = error_code
        super().__init__(f"Cannot enumerate {path or '.'}: {error_code}")

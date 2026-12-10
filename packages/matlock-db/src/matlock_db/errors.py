class RepositoryError(RuntimeError):
    """A repository operation could not safely complete."""


class SchemaError(RepositoryError):
    """The database schema is missing, malformed, or unsupported."""


class SchemaMigrationRequired(SchemaError):
    """A supported legacy schema requires an explicit migration."""


class VaultBindingError(RepositoryError):
    """The index is not bound to the configured vault identity."""


class BusyError(RepositoryError):
    """SQLite exhausted the configured busy/locked retries."""


class VectorUnavailable(RepositoryError):
    """The index has no compatible vector capability."""

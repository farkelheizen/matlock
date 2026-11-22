class AuthError(RuntimeError):
    """Authentication or authorization could not safely complete."""


class InvalidToken(AuthError):
    """A bearer token is malformed, untrusted, or invalid."""


class OIDCUnavailable(AuthError):
    """Trusted OIDC metadata or signing keys could not be retrieved."""


class PolicyValidationError(ValueError):
    """An ACL rule or policy snapshot is invalid."""

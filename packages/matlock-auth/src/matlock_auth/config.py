from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from urllib.parse import urlsplit


def _validate_url(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} must be a non-empty URL")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise ValueError(f"{field_name} contains a control character")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"https", "http"}
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"{field_name} must be an HTTPS URL")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field_name} has an invalid port") from exc
    if port == 0:
        raise ValueError(f"{field_name} must not use port zero")
    if parsed.scheme == "http":
        try:
            is_loopback = parsed.hostname == "localhost" or ipaddress.ip_address(
                parsed.hostname
            ).is_loopback
        except ValueError:
            is_loopback = False
        if not is_loopback:
            raise ValueError(f"{field_name} must be HTTPS outside loopback tests")
    return value


@dataclass(frozen=True, slots=True)
class OIDCConfig:
    issuer: str
    audience: str
    discovery_url: str | None = None
    jwks_uri: str | None = None
    jwks_ttl_seconds: int = 3600
    identity_ttl_seconds: int = 60
    request_timeout_seconds: float = 5.0
    max_response_bytes: int = 1024 * 1024
    max_token_bytes: int = 16 * 1024
    identity_cache_capacity: int = 10_000

    def __post_init__(self) -> None:
        _validate_url(self.issuer, "issuer")
        if not isinstance(self.audience, str) or not self.audience.strip():
            raise ValueError("audience must be a non-empty string")
        if self.discovery_url is not None and self.jwks_uri is not None:
            raise ValueError("configure either discovery_url or jwks_uri, not both")
        if self.discovery_url is not None:
            _validate_url(self.discovery_url, "discovery_url")
        if self.jwks_uri is not None:
            _validate_url(self.jwks_uri, "jwks_uri")
        if (
            isinstance(self.jwks_ttl_seconds, bool)
            or not isinstance(self.jwks_ttl_seconds, int)
            or not 3600 <= self.jwks_ttl_seconds <= 6 * 3600
        ):
            raise ValueError("jwks_ttl_seconds must be between 1 and 6 hours")
        if (
            isinstance(self.identity_ttl_seconds, bool)
            or not isinstance(self.identity_ttl_seconds, int)
            or not 60 <= self.identity_ttl_seconds <= 5 * 60
        ):
            raise ValueError("identity_ttl_seconds must be between 1 and 5 minutes")
        if (
            isinstance(self.request_timeout_seconds, bool)
            or not isinstance(self.request_timeout_seconds, (int, float))
            or not 0 < self.request_timeout_seconds <= 30
        ):
            raise ValueError("request_timeout_seconds must be greater than 0 and at most 30")
        for field_name in (
            "max_response_bytes",
            "max_token_bytes",
            "identity_cache_capacity",
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{field_name} must be a positive integer")
        if self.max_response_bytes > 16 * 1024 * 1024:
            raise ValueError("max_response_bytes must not exceed 16 MiB")
        if self.max_token_bytes > 1024 * 1024:
            raise ValueError("max_token_bytes must not exceed 1 MiB")

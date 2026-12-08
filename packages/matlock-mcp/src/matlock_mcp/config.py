from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

ALL_TOOLS = frozenset(
    {
        "metadata_search",
        "full_text_search",
        "vector_search",
        "semantic_search",
        "hybrid_knowledge_search",
        "get_distinct_metadata",
        "get_distinct_metadata_strings",
        "get_chunk",
        "get_document",
        "put_document",
        "put_document_metadata",
        "put_document_body",
        "delete_document",
    }
)
DEFAULT_TOOLS = frozenset(
    {
        "metadata_search",
        "full_text_search",
        "get_distinct_metadata",
        "get_distinct_metadata_strings",
        "get_chunk",
        "get_document",
        "put_document",
        "put_document_metadata",
        "put_document_body",
        "delete_document",
    }
)
VECTOR_TOOLS = frozenset({"vector_search", "semantic_search", "hybrid_knowledge_search"})
_LOCAL_REDIRECT = re.compile(r"http://(localhost|127\.0\.0\.1):\*(/[^?#]*)?\Z")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+\Z")


@dataclass(frozen=True, slots=True)
class ToolSelection:
    enabled_tools: frozenset[str]


@dataclass(frozen=True, slots=True)
class MCPTransportConfig:
    host: str = "127.0.0.1"
    port: int = 8081
    path: str = "/mcp"
    max_request_bytes: int = 8 * 1024 * 1024

    def __post_init__(self) -> None:
        try:
            host_address = ipaddress.ip_address(self.host)
        except (TypeError, ValueError) as exc:
            raise ValueError("host must be a loopback IP address") from exc
        if not host_address.is_loopback:
            raise ValueError("host must be a loopback IP address")
        if (
            isinstance(self.port, bool)
            or not isinstance(self.port, int)
            or not 1 <= self.port <= 65535
        ):
            raise ValueError("port must be an integer from 1 to 65535")
        if (
            not isinstance(self.path, str)
            or not self.path.startswith("/")
            or self.path.startswith("//")
            or "?" in self.path
            or "#" in self.path
            or any(ord(char) < 0x20 for char in self.path)
        ):
            raise ValueError("path must be an absolute URL path")
        if (
            isinstance(self.max_request_bytes, bool)
            or not isinstance(self.max_request_bytes, int)
            or self.max_request_bytes < 1
            or self.max_request_bytes > 64 * 1024 * 1024
        ):
            raise ValueError("max_request_bytes must be from 1 byte to 64 MiB")


@dataclass(frozen=True, slots=True)
class MCPLocalOAuthConfig:
    base_url: str
    credential_file: Path
    state_dir: Path
    allowed_redirect_uris: tuple[str, ...]
    transport: MCPTransportConfig = field(
        default_factory=lambda: MCPTransportConfig(port=8082)
    )
    registration_only_redirect_uris: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.transport, MCPTransportConfig):
            raise ValueError("local transport must be an MCPTransportConfig")
        try:
            parsed = urlsplit(self.base_url)
            port = parsed.port
        except (TypeError, ValueError) as exc:
            raise ValueError("local base_url must be the loopback listener origin") from exc
        if (
            parsed.scheme != "http"
            or parsed.hostname != self.transport.host
            or port != self.transport.port
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("local base_url must be the loopback listener origin")
        for field_name in ("credential_file", "state_dir"):
            path = getattr(self, field_name)
            if not isinstance(path, Path) or not path.is_absolute():
                raise ValueError(f"{field_name} must be an absolute path")
        _validate_redirect_uris(self.allowed_redirect_uris)
        _validate_registration_only_redirect_uris(self.registration_only_redirect_uris)


def _validate_registration_only_redirect_uris(uris: tuple[str, ...]) -> None:
    if not isinstance(uris, tuple):
        raise ValueError("registration_only_redirect_uris must be a tuple")
    if uris:
        _validate_redirect_uris(uris)
        if any("*" in uri for uri in uris):
            raise ValueError("registration-only redirect URI wildcard is not allowed")


def _validate_redirect_uris(uris: tuple[str, ...]) -> None:
    if not isinstance(uris, tuple) or not uris:
        raise ValueError("allowed_redirect_uris must be a non-empty tuple")
    if any(not isinstance(uri, str) or not uri for uri in uris):
        raise ValueError("allowed_redirect_uris must contain non-empty strings")
    if len(set(uris)) != len(uris):
        raise ValueError("allowed_redirect_uris must be unique")
    for uri in uris:
        if _LOCAL_REDIRECT.fullmatch(uri):
            continue
        if "*" in uri:
            raise ValueError("redirect URI wildcard is not allowed")
        parsed_uri = urlsplit(uri)
        try:
            _ = parsed_uri.port
        except ValueError as exc:
            raise ValueError("redirect URI has an invalid port") from exc
        if (
            parsed_uri.scheme not in {"https", "http"}
            or parsed_uri.hostname is None
            or parsed_uri.username is not None
            or parsed_uri.password is not None
            or parsed_uri.fragment
        ):
            raise ValueError("redirect URI must be an absolute HTTP(S) URL")


@dataclass(frozen=True, slots=True)
class MCPServerConfig:
    base_url: str
    google_client_id: str
    google_client_secret: str = field(repr=False)
    signing_key: str = field(repr=False)
    allowed_emails: frozenset[str]
    allowed_redirect_uris: tuple[str, ...]
    state_dir: Path
    transport: MCPTransportConfig = field(default_factory=MCPTransportConfig)
    enabled_tools: frozenset[str] = DEFAULT_TOOLS
    embedding_space: str | None = None
    query_embedding_available: bool = False
    name: str = "Matlock 3"
    max_argument_bytes: int = 8 * 1024 * 1024
    rate_limit_per_minute: int = 60
    google_enabled: bool = True
    local_oauth: MCPLocalOAuthConfig | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.google_enabled, bool):
            raise ValueError("google_enabled must be a bool")
        if self.local_oauth is not None and not isinstance(self.local_oauth, MCPLocalOAuthConfig):
            raise ValueError("local_oauth must be an MCPLocalOAuthConfig")
        if not self.google_enabled and self.local_oauth is None:
            raise ValueError("at least one MCP listener must be enabled")
        if self.google_enabled:
            if not isinstance(self.base_url, str) or not self.base_url:
                raise ValueError("base_url must be a non-empty HTTPS origin")
            parsed = urlsplit(self.base_url)
            try:
                _ = parsed.port
            except ValueError as exc:
                raise ValueError("base_url has an invalid port") from exc
            if (
                parsed.scheme != "https"
                or parsed.hostname is None
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("base_url must be an HTTPS origin")
            for field_name in ("google_client_id", "google_client_secret", "signing_key"):
                value = getattr(self, field_name)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{field_name} must be a non-empty string")
            if len(self.signing_key) < 32:
                raise ValueError("signing_key must be at least 32 characters")
            if not isinstance(self.state_dir, Path) or not self.state_dir.is_absolute():
                raise ValueError("state_dir must be an absolute path")
        for field_name in ("name",):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")
        if not isinstance(self.transport, MCPTransportConfig):
            raise ValueError("transport must be an MCPTransportConfig")
        if self.local_oauth is not None:
            if self.google_enabled and (
                self.transport.host == self.local_oauth.transport.host
                and self.transport.port == self.local_oauth.transport.port
            ):
                raise ValueError("Google and local listeners must use different ports")
        for field_name in ("max_argument_bytes", "rate_limit_per_minute"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{field_name} must be a positive integer")
        if self.google_enabled and self.max_argument_bytes > self.transport.max_request_bytes:
            raise ValueError("max_argument_bytes must not exceed the request byte limit")
        if (
            self.local_oauth is not None
            and self.max_argument_bytes > self.local_oauth.transport.max_request_bytes
        ):
            raise ValueError("max_argument_bytes must not exceed the local request byte limit")
        if self.embedding_space is not None and (
            not isinstance(self.embedding_space, str) or not self.embedding_space.strip()
        ):
            raise ValueError("embedding_space must be a non-empty string or None")
        if not isinstance(self.query_embedding_available, bool):
            raise ValueError("query_embedding_available must be a bool")
        if not isinstance(self.enabled_tools, frozenset):
            raise ValueError("enabled_tools must be a frozenset")
        if any(not isinstance(name, str) or not name for name in self.enabled_tools):
            raise ValueError("enabled_tools must contain non-empty tool names")
        unknown = self.enabled_tools - ALL_TOOLS
        if unknown:
            raise ValueError(f"unknown tools: {', '.join(sorted(unknown))}")
        if not self.google_enabled:
            return
        if not isinstance(self.allowed_emails, frozenset) or not self.allowed_emails:
            raise ValueError("allowed_emails must be a non-empty frozenset")
        if any(not isinstance(email, str) for email in self.allowed_emails):
            raise ValueError("allowed_emails must contain strings")
        normalized_emails = frozenset(email.strip().casefold() for email in self.allowed_emails)
        if len(normalized_emails) != len(self.allowed_emails) or any(
            _EMAIL.fullmatch(email) is None for email in normalized_emails
        ):
            raise ValueError("allowed_emails must contain valid email addresses")
        object.__setattr__(self, "allowed_emails", normalized_emails)
        _validate_redirect_uris(self.allowed_redirect_uris)


def tool_selection(config: MCPServerConfig) -> ToolSelection:
    if not isinstance(config, MCPServerConfig):
        raise TypeError("config must be an MCPServerConfig")
    selected = config.enabled_tools
    if selected & VECTOR_TOOLS and config.embedding_space is None:
        raise ValueError("vector and semantic tools require an embedding_space")
    if (
        selected & {"semantic_search", "hybrid_knowledge_search"}
        and not config.query_embedding_available
    ):
        raise ValueError("semantic and hybrid tools require a query embedding provider")
    return ToolSelection(selected)

from __future__ import annotations

import hashlib
import ipaddress
import re
import ssl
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
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_BEARER_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*\Z")


def bearer_token_digest(value: object) -> bytes:
    if not isinstance(value, str):
        raise ValueError("MCP bearer token is missing or invalid")
    try:
        encoded = value.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError("MCP bearer token must use valid bearer-token syntax") from exc
    if (
        len(encoded) < 32
        or len(encoded) > 4096
        or _BEARER_TOKEN.fullmatch(value) is None
    ):
        raise ValueError(
            "MCP bearer token must use valid syntax and be between 32 and 4096 bytes"
        )
    return hashlib.sha256(encoded).digest()


@dataclass(frozen=True, slots=True)
class ToolSelection:
    enabled_tools: frozenset[str]


@dataclass(frozen=True, slots=True)
class MCPTransportConfig:
    host: str = "127.0.0.1"
    port: int = 8081
    path: str = "/mcp"
    max_request_bytes: int = 8 * 1024 * 1024
    tls_certfile: Path | None = None
    tls_keyfile: Path | None = None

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
        if (self.tls_certfile is None) != (self.tls_keyfile is None):
            raise ValueError("TLS requires both tls_certfile and tls_keyfile")
        for field_name in ("tls_certfile", "tls_keyfile"):
            path = getattr(self, field_name)
            if path is not None and (not isinstance(path, Path) or not path.is_absolute()):
                raise ValueError(f"{field_name} must be an absolute path")


@dataclass(frozen=True, slots=True)
class MCPServerConfig:
    base_url: str
    google_client_id: str | None = None
    google_client_secret: str | None = field(default=None, repr=False)
    signing_key: str | None = field(default=None, repr=False)
    allowed_emails: frozenset[str] = frozenset()
    allowed_redirect_uris: tuple[str, ...] = ()
    state_dir: Path | None = None
    transport: MCPTransportConfig = field(default_factory=MCPTransportConfig)
    enabled_tools: frozenset[str] = DEFAULT_TOOLS
    embedding_space: str | None = None
    query_embedding_available: bool = False
    name: str = "Matlock 3"
    max_argument_bytes: int = 8 * 1024 * 1024
    rate_limit_per_minute: int = 60
    google_enabled: bool = True
    bearer_enabled: bool = False
    bearer_username: str | None = None
    bearer_token_env: str = "MATLOCK_MCP_BEARER_TOKEN"
    bearer_token_digest: bytes | None = field(
        default=None,
        repr=False,
        compare=False,
        metadata={"sensitive": True},
    )
    allow_bearer_http: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.base_url, str) or not self.base_url:
            raise ValueError("base_url must be a non-empty HTTP(S) origin")
        if not isinstance(self.google_enabled, bool) or not isinstance(self.bearer_enabled, bool):
            raise ValueError("authentication enable flags must be bools")
        if not isinstance(self.allow_bearer_http, bool):
            raise ValueError("allow_bearer_http must be a bool")
        if not self.google_enabled and not self.bearer_enabled:
            raise ValueError("at least one MCP authentication method must be enabled")
        if not isinstance(self.transport, MCPTransportConfig):
            raise ValueError("transport must be an MCPTransportConfig")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("name must be a non-empty string")
        parsed = urlsplit(self.base_url)
        try:
            _ = parsed.port
        except ValueError as exc:
            raise ValueError("base_url has an invalid port") from exc
        if (
            parsed.scheme not in {"https", "http"}
            or parsed.hostname is None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("base_url must be an HTTP(S) origin")
        try:
            origin_loopback = parsed.hostname == "localhost" or ipaddress.ip_address(
                parsed.hostname
            ).is_loopback
        except ValueError:
            origin_loopback = False
        if self.google_enabled:
            if parsed.scheme != "https":
                raise ValueError("Google authentication requires an HTTPS base_url")
            for field_name in ("google_client_id", "google_client_secret"):
                value = getattr(self, field_name)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{field_name} must be a non-empty string")
            if not isinstance(self.signing_key, str) or not self.signing_key.strip():
                raise ValueError("signing_key must be a non-empty string")
            if len(self.signing_key) < 32:
                raise ValueError("signing_key must be at least 32 characters")
            if not isinstance(self.state_dir, Path) or not self.state_dir.is_absolute():
                raise ValueError("state_dir must be an absolute path")
            if not isinstance(self.allowed_emails, frozenset) or not self.allowed_emails:
                raise ValueError("allowed_emails must be a non-empty frozenset")
            if any(not isinstance(email, str) for email in self.allowed_emails):
                raise ValueError("allowed_emails must contain strings")
            normalized_emails = frozenset(
                email.strip().casefold() for email in self.allowed_emails
            )
            if len(normalized_emails) != len(self.allowed_emails) or any(
                _EMAIL.fullmatch(email) is None for email in normalized_emails
            ):
                raise ValueError("allowed_emails must contain valid email addresses")
            object.__setattr__(self, "allowed_emails", normalized_emails)
            if (
                not isinstance(self.allowed_redirect_uris, tuple)
                or not self.allowed_redirect_uris
            ):
                raise ValueError("allowed_redirect_uris must be a non-empty tuple")
            if len(set(self.allowed_redirect_uris)) != len(self.allowed_redirect_uris):
                raise ValueError("allowed_redirect_uris must be unique")
            for uri in self.allowed_redirect_uris:
                if not isinstance(uri, str) or not uri:
                    raise ValueError("allowed_redirect_uris must contain non-empty strings")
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
        if not isinstance(self.bearer_token_env, str) or _ENV_NAME.fullmatch(
            self.bearer_token_env
        ) is None:
            raise ValueError("bearer_token_env must be a valid environment variable name")
        if self.bearer_enabled:
            if not isinstance(self.bearer_username, str) or not self.bearer_username.strip():
                raise ValueError("bearer_username must be a non-empty mapped user")
            normalized_username = self.bearer_username.strip().lower()
            if len(normalized_username) > 320 or any(
                ord(character) < 0x20 for character in normalized_username
            ):
                raise ValueError("bearer_username must be a valid user name")
            object.__setattr__(self, "bearer_username", normalized_username)
            if (
                not isinstance(self.bearer_token_digest, bytes)
                or len(self.bearer_token_digest) != hashlib.sha256().digest_size
            ):
                raise ValueError("bearer token must be configured through its environment variable")
        elif self.bearer_token_digest is not None:
            raise ValueError("bearer_token_digest requires bearer_enabled=true")
        if self.allow_bearer_http and not self.bearer_enabled:
            raise ValueError("allow_bearer_http requires bearer_enabled=true")
        if parsed.scheme == "http" and (
            self.google_enabled
            or not self.bearer_enabled
            or not self.allow_bearer_http
            or not origin_loopback
        ):
            raise ValueError("HTTP base_url requires bearer-only loopback HTTP opt-in")
        if self.transport.tls_certfile is not None:
            if parsed.scheme != "https":
                raise ValueError("native TLS requires an HTTPS base_url")
            try:
                tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                tls_context.load_cert_chain(
                    self.transport.tls_certfile,
                    self.transport.tls_keyfile,
                )
            except (OSError, ssl.SSLError):
                raise ValueError(
                    "TLS certificate and key must be readable, valid, and matching"
                ) from None
        if self.bearer_enabled and (
            self.transport.tls_certfile is None and not self.allow_bearer_http
        ):
            raise ValueError("bearer authentication requires native TLS or explicit HTTP opt-in")
        for field_name in ("max_argument_bytes", "rate_limit_per_minute"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{field_name} must be a positive integer")
        if self.max_argument_bytes > self.transport.max_request_bytes:
            raise ValueError("max_argument_bytes must not exceed the request byte limit")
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
